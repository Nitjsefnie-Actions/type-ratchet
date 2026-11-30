#!/usr/bin/env python3
"""Commit the lowered baseline onto the default branch's tip and push it."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# GitHub's SSH host keys from GET https://api.github.com/meta, never ssh-keyscan.
HOST_KEYS = (
    'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl',
    'ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=',  # noqa: E501
    'ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=',  # noqa: E501
)
BASELINE = 'pyright-baseline.json'
# The records files a moved tip may carry without dropping the run.
RECORDS = frozenset((BASELINE, '.github/ci-thresholds.json', '.github/test-times.json',
                     '.github/comment-share.json', '.github/size-baseline.json'))
KEY_SHAPE = re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----\n.+\n-----END [A-Z0-9 ]*PRIVATE KEY-----', re.S)
MESSAGE = 'ci: tighten type-ratchet records'
BOT = {f'GIT_{role}_{field}': value for role in ('AUTHOR', 'COMMITTER')
       for field, value in (('NAME', 'github-actions[bot]'),
                            ('EMAIL', '41898282+github-actions[bot]@users.noreply.github.com'))}


class Drop(Exception):
    """A tip that moved under the measurement, left to the next push's run."""


def git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True,
        data: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True,
                          check=check, timeout=120, env=env)


def text(repo: Path, *args: str, **kwargs) -> str:
    return git(repo, *args, **kwargs).stdout.decode().strip()


def open_probe(root: Path, probe: Path, sha: str) -> None:
    """A scratch repository that borrows the workspace's objects, so a fetch adds none to it."""
    def path(name: str) -> Path:
        return Path(text(root, 'rev-parse', '--path-format=absolute', '--git-path', name))
    probe.mkdir()
    git(probe, 'init', '-q', '--bare')
    (probe / 'objects' / 'info' / 'alternates').write_text(f'{path("objects")}\n', newline='\n')
    if path('shallow').is_file():
        shutil.copyfile(path('shallow'), probe / 'shallow')
    # A ref at sha lets the fetch negotiate from it rather than take the tip's whole
    # history; it changes only the transfer, so no test fails without it.
    git(probe, 'update-ref', 'refs/heads/github-sha', sha)


def read_tip(probe: Path, remote: str, branch: str, sha: str, env: dict[str, str]) -> tuple[str, bool]:
    """The branch's tip and whether it contains sha."""
    git(probe, 'fetch', '-q', remote, f'refs/heads/{branch}', env=env)
    tip = text(probe, 'rev-parse', 'FETCH_HEAD')
    ancestry = git(probe, 'merge-base', '--is-ancestor', sha, tip, check=False)
    if ancestry.returncode > 1:
        raise subprocess.CalledProcessError(ancestry.returncode, ancestry.args, stderr=ancestry.stderr)
    return tip, ancestry.returncode == 0


def merge_onto_tip(probe: Path, sha: str, tip: str, contained: bool, branch: str,
                   lowered: bytes) -> tuple[bytes, bytes]:
    """The tip's baseline and the lowered one three-way merged onto it, or Drop."""
    if not contained:
        raise Drop(f'{branch} at {tip} does not contain {sha}, so the baseline at the measured '
                   'commit could not be read for a three-way merge.')
    changed = text(probe, 'diff', '-z', '--name-only', sha, tip).split('\0')
    if set(filter(None, changed)) - RECORDS:
        raise Drop(f'Non-records changes landed on {branch} between the measured commit and its tip.')
    current = git(probe, 'show', f'{tip}:{BASELINE}', check=False)
    if current.returncode:
        raise Drop(f'{BASELINE} is missing at the tip, a conflict with the lowered count.')
    with tempfile.TemporaryDirectory() as directory:
        sides = [Path(directory) / name for name in ('current', 'base', 'other')]
        for side, content in zip(sides, (current.stdout, git(probe, 'show', f'{sha}:{BASELINE}').stdout,
                                         lowered)):
            side.write_bytes(content)
        merged = git(probe, 'merge-file', '-p', *map(str, sides), check=False)
    if merged.returncode:
        raise Drop(f'{BASELINE} edits made between the measured commit and the tip conflict '
                   'with the lowered count.')
    try:
        json.loads(merged.stdout)
    except ValueError:
        raise Drop(f'The merged {BASELINE} is not valid JSON.') from None
    return current.stdout, merged.stdout


def records_commit(probe: Path, parent: str, content: bytes) -> str:
    """A commit on parent that changes the baseline alone, keeping its mode, built without hooks."""
    blob = text(probe, 'hash-object', '-w', '--no-filters', '--stdin', data=content)
    mode = '100755' if text(probe, 'ls-tree', parent, '--', BASELINE).split()[:1] == ['100755'] else '100644'
    with tempfile.TemporaryDirectory() as directory:
        index = {**os.environ, 'GIT_INDEX_FILE': str(Path(directory) / 'index')}
        git(probe, 'read-tree', parent, env=index)
        git(probe, 'update-index', '--add', '--cacheinfo', f'{mode},{blob},{BASELINE}', env=index)
        tree = text(probe, 'write-tree', env=index)
    return text(probe, 'commit-tree', tree, '-p', parent, '-m', MESSAGE, env={**os.environ, **BOT})


def drop(branch: str, reason: str) -> int:
    print(f'::notice::{branch} moved under the measurement; the next {branch} push measures again')
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
        summary.write(f'### Dropped: {branch} moved while this run measured\n\n{reason}\n\n'
                      f'This run commits nothing; the next {branch} push measures again.\n')
    return 0


def failure(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
        return error.stderr.decode(errors='replace').strip()
    return str(error)


def main() -> int:
    root = Path(os.environ.get('GITHUB_WORKSPACE') or os.getcwd()).resolve()
    names = ('TYPE_RATCHET_PUSH_KEY', 'TYPE_RATCHET_DEFAULT_BRANCH', 'GITHUB_SHA',
             'GITHUB_REPOSITORY', 'GITHUB_STEP_SUMMARY')
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        print(f'type-ratchet push failed: {", ".join(missing)} unset', file=sys.stderr)
        return 1
    key, branch, sha, repository, _ = (os.environ[name] for name in names)
    key = key.replace('\r\n', '\n').strip()
    # No git call, push included, inherits the key; only ssh reads it, from a file.
    del os.environ['TYPE_RATCHET_PUSH_KEY']
    if not KEY_SHAPE.fullmatch(key):
        print('type-ratchet push failed: input push-key is not an SSH private key', file=sys.stderr)
        return 1
    remote = f'git@github.com:{repository}.git'
    scratch = Path(tempfile.mkdtemp(dir=os.environ.get('RUNNER_TEMP')))
    try:
        identity, hosts, probe = scratch / 'key', scratch / 'known_hosts', scratch / 'probe'
        with os.fdopen(os.open(identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', newline='\n') as handle:
            handle.write(key + '\n')
        hosts.write_text(''.join(f'github.com {host}\n' for host in HOST_KEYS), newline='\n')
        # GIT_SSH_COMMAND outranks any ambient ssh setting; ssh never sees the key text.
        # The absolute path fixes the ssh this process's PATH finds, whatever a git child's PATH holds.
        ssh = {**os.environ, 'GIT_SSH_COMMAND': shlex.join([
            shutil.which('ssh') or 'ssh', '-i', str(identity), '-o', 'IdentitiesOnly=yes',
            '-o', f'UserKnownHostsFile={hosts}', '-o', 'StrictHostKeyChecking=yes'])}
        try:
            open_probe(root, probe, sha)
            tip, contained = read_tip(probe, remote, branch, sha, ssh)
        except (OSError, subprocess.SubprocessError) as error:
            print(f'type-ratchet push failed: reading {branch} failed: {failure(error)}', file=sys.stderr)
            return 1
        try:
            parent, content = sha, (root / BASELINE).read_bytes()
            if tip != sha:
                current, content = merge_onto_tip(probe, sha, tip, contained, branch, content)
                if content == current:
                    print(f'{branch} already holds the merged {BASELINE}: nothing to commit.')
                    return 0
                parent = tip
            commit = records_commit(probe, parent, content)
            pushed = git(probe, 'push', remote, f'{commit}:refs/heads/{branch}', env=ssh, check=False)
        except Drop as reason:
            return drop(branch, str(reason))
        except (OSError, subprocess.SubprocessError) as error:
            print(f'type-ratchet push failed: {failure(error)}', file=sys.stderr)
            return 1
        if pushed.returncode == 0:
            print(f'pushed {commit}, the lowered {BASELINE}, to {branch}')
            return 0
        refusal = pushed.stderr.decode(errors='replace').strip()
        try:
            now, _ = read_tip(probe, remote, branch, sha, ssh)
        except (OSError, subprocess.SubprocessError) as error:
            print(f'type-ratchet push refused: {refusal}; reading {branch} failed: {failure(error)}',
                  file=sys.stderr)
            return 1
    finally:
        shutil.rmtree(scratch)
    if now != parent:
        # No retry: the newer push's own run measures its own tree.
        print(f'::notice::{branch} moved past {parent} while this run pushed; nothing pushed, '
              "the newer push's run measures again")
        return 0
    print(f'type-ratchet push refused while {branch} stood at {parent}: {refusal}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
