"""A default-branch push commits its own lowered baseline, against a local bare remote."""
from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys

import pytest

import push_records
from tests.test_action import ACTION, POSIX, document, git, write_report, run_action
# consumer is a fixture pytest resolves by parameter name, so no code reads the import.
from tests.test_action import consumer  # pylint: disable=unused-import

pytestmark = POSIX
KEY = '-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAtestkey\n-----END OPENSSH PRIVATE KEY-----\n'
BOT = 'github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>'
BASELINE = 'pyright-baseline.json'
LOWERED = b'{\n  "error_count": 1\n}\n'
# Logs each call, then serves git@github.com:owner/consumer.git from the bare
# origin. FAKE_SSH_REFUSE_READ refuses reads always or after the first push;
# FAKE_SSH_MOVE_ON_PUSH moves main first, as a racing push would; git then judges the refspec.
FAKE_SSH = '''#!{python} -I
import json, os, shlex, stat, subprocess, sys
args = sys.argv[1:]
options = [args[at + 1] for at, arg in enumerate(args) if arg == '-o']
identity = args[args.index('-i') + 1]
hosts = next(option.split('=', 1)[1] for option in options
             if option.startswith('UserKnownHostsFile='))
verb, path = shlex.split(args[-1])
log_path, repo = os.environ['FAKE_SSH_LOG'], os.environ['FAKE_SSH_REPO']
pushed = os.path.exists(log_path) and 'git-receive-pack' in open(log_path).read()
with open(log_path, 'a') as log:
    log.write(json.dumps({{
        'verb': verb, 'host': args[-2], 'path': path, 'options': options,
        'mode': stat.S_IMODE(os.stat(identity).st_mode), 'key': open(identity).read(),
        'hosts': open(hosts).read(), 'key_in_env': 'TYPE_RATCHET_PUSH_KEY' in os.environ}}) + '\\n')
refuse = os.environ.get('FAKE_SSH_REFUSE_READ')
if verb == 'git-upload-pack' and (refuse == 'always' or (refuse == 'after-push' and pushed)):
    print('fatal: injected read failure', file=sys.stderr)
    sys.exit(255)
if verb == 'git-receive-pack' and os.environ.get('FAKE_SSH_MOVE_ON_PUSH'):
    def run(*command):
        return subprocess.run(['git', '-C', repo, '-c', 'user.name=racer', '-c', 'user.email=racer@example.com',
                               *command], check=True, capture_output=True, text=True).stdout.strip()
    moved = run('commit-tree', run('rev-parse', 'main^{{tree}}'), '-p', 'main', '-m', 'a newer push')
    run('update-ref', 'refs/heads/main', moved)
sys.exit(subprocess.call(['git', verb.removeprefix('git-'), repo]))
'''
# Records whether each git call's environment carries the key, then runs git, or fails
# the one call FAKE_GIT_FAIL names (its first two words) as git does. A
# network call whose ssh program is not the fake never runs, so no test reaches a real host.
FAKE_GIT = '''#!{python} -I
import json, os, shlex, sys
command = os.environ.get('GIT_SSH_COMMAND', '')
with open(os.environ['FAKE_GIT_LOG'], 'a') as log:
    log.write(json.dumps({{'args': sys.argv[1:], 'ssh': command,
                          'key_in_env': 'TYPE_RATCHET_PUSH_KEY' in os.environ}}) + '\\n')
if {{'fetch', 'push', 'ls-remote', 'clone'}} & set(sys.argv[1:4]) and 'github.com' in ' '.join(sys.argv):
    if not command or shlex.split(command)[0] != {ssh!r}:
        print('fake git: refusing a network call whose ssh is not the fake: ' + command, file=sys.stderr)
        sys.exit(97)
if sys.argv[3:5] == json.loads(os.environ.get('FAKE_GIT_FAIL', 'null')):
    print('fatal: injected git failure', file=sys.stderr)
    sys.exit(128)
os.execv({git!r}, ['git', *sys.argv[1:]])
'''


@pytest.fixture
def remote(consumer):
    repo, origin, sha = consumer
    ssh = repo.parent / 'bin' / 'ssh'
    ssh.write_text(FAKE_SSH.format(python=sys.executable), encoding='utf-8')
    ssh.chmod(0o755)
    fake = repo.parent / 'bin' / 'git'
    fake.write_text(FAKE_GIT.format(python=sys.executable, git=shutil.which('git'), ssh=str(ssh)),
                    encoding='utf-8')
    fake.chmod(0o755)
    return repo, origin, sha


def push_run(repo, sha, key=KEY, inputs=None, **overrides):
    """The action on a main push whose pyright reports 1 error against the recorded 3."""
    tmp = repo.parent
    return run_action(repo, sha, inputs={**(inputs or {}), 'push-key': key}, FAKE_SSH_LOG=str(tmp / 'ssh.log'),
                      FAKE_SSH_REPO=str(tmp / 'origin.git'), FAKE_GIT_LOG=str(tmp / 'git.log'), **overrides)


def ssh_calls(repo, verb=None):
    log = repo.parent / 'ssh.log'
    found = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [call for call in found if verb in (None, call['verb'])]


def git_verbs(repo):
    log = repo.parent / 'git.log'
    found = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [call['args'][2] for call in found if call['args'][:1] == ['-C']]


def move(origin, tmp, edit, message='moved after the measured commit'):
    """Land a commit on origin's main made by edit(worktree); return its sha."""
    work = tmp / 'mover'
    if not work.exists():
        subprocess.run(['git', 'clone', '-q', str(origin), str(work)], check=True)
        git(work, 'config', 'user.name', 'mover')
        git(work, 'config', 'user.email', 'mover@example.com')
        git(work, 'config', 'commit.gpgsign', 'false')
    git(work, 'pull', '-q', '--ff-only')
    edit(work)
    git(work, 'add', '-A')
    git(work, 'commit', '-q', '-m', message)
    git(work, 'push', '-q', 'origin', 'HEAD:main')
    return git(work, 'rev-parse', 'HEAD')


def tip(origin):
    return git(origin, 'rev-parse', 'refs/heads/main')


def show(origin, revision):
    return subprocess.run(['git', '-C', str(origin), 'show', revision], check=True, capture_output=True).stdout


def steps(results):
    return {name: result for name, result in results}


def test_the_key_reaches_only_the_gated_push_step():
    measuring = next(step for step in ACTION['runs']['steps'] if step.get('id') == 'ratchet')
    pushing = [step for step in ACTION['runs']['steps'] if 'inputs.push-key }}' in str(step.get('env'))]
    assert [step['if'] for step in pushing] == ["steps.ratchet.outputs.changed == 'true'"]
    assert ACTION['runs']['steps'].index(measuring) < ACTION['runs']['steps'].index(pushing[0])
    assert measuring['env']['TYPE_RATCHET_PUSH_KEY_SET'] == "${{ inputs.push-key != '' }}"
    leaked = [step for step in ACTION['runs']['steps'] if step not in pushing and 'inputs.push-key }}' in str(step)]
    assert not leaked


def test_every_network_git_call_names_the_fake_ssh_by_absolute_path(remote):
    repo, _, sha = remote
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    calls = [json.loads(line) for line in (repo.parent / 'git.log').read_text().splitlines()]
    network = [call for call in calls if call['args'][2:3] in (['fetch'], ['push'])]
    assert [call['args'][2] for call in network] == ['fetch', 'push']
    fake = str(repo.parent / 'bin' / 'ssh')
    assert {shlex.split(call['ssh'])[0] for call in network} == {fake}


# A key pasted with CRLF reaches ssh with LF, the form OpenSSH reads.
@pytest.mark.parametrize('key', [KEY, KEY.replace('\n', '\r\n')], ids=['lf', 'crlf'])
def test_a_default_branch_push_commits_the_lowered_baseline_alone(remote, key):
    repo, origin, sha = remote
    # A dirty working tree must not reach the records commit.
    (repo / 'x.py').write_text('edited\n', encoding='utf-8')
    results = steps(push_run(repo, sha, key=key))
    pushed = results['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    new = tip(origin)
    assert git(origin, 'rev-parse', f'{new}^') == sha
    assert git(origin, 'diff', '--name-only', sha, new) == BASELINE
    assert show(origin, f'{new}:{BASELINE}') == LOWERED
    assert git(origin, 'log', '-1', '--format=%an <%ae>|%cn <%ce>|%B', new).strip() == (
        f'{BOT}|{BOT}|ci: tighten type-ratchet records')
    # The key file never outlives the push step.
    assert not list((repo.parent / 'runner').iterdir())
    [read, push] = ssh_calls(repo)
    assert (read['verb'], push['verb']) == ('git-upload-pack', 'git-receive-pack')
    for call in (read, push):
        assert call['host'] == 'git@github.com' and call['path'] == 'owner/consumer.git'
        assert call['key'] == KEY and call['mode'] == 0o600 and not call['key_in_env']
        assert call['hosts'] == ''.join(f'github.com {host}\n' for host in push_records.HOST_KEYS)
        assert {'IdentitiesOnly=yes', 'StrictHostKeyChecking=yes'} <= set(call['options'])
    # The records commit's own push run measures the same count and commits nothing.
    git(repo, 'fetch', '-q', str(origin), 'main')
    git(repo, 'checkout', '-q', '-f', new)
    again = push_run(repo, new)
    assert [name for name, _ in again] == ['Measure and apply the ratchet']
    assert again[0][1].returncode == 0, again[0][1].stderr
    assert tip(origin) == new


def test_an_unreadable_tip_fails_before_any_commit_or_push(remote):
    repo, origin, sha = remote
    pushed = steps(push_run(repo, sha, FAKE_SSH_REFUSE_READ='always'))['Push the lowered baseline']
    assert pushed.returncode == 1
    assert 'reading main failed: ' in pushed.stderr and 'injected read failure' in pushed.stderr
    assert [call['verb'] for call in ssh_calls(repo)] == ['git-upload-pack']
    assert not {'commit-tree', 'push'} & set(git_verbs(repo))
    assert tip(origin) == sha
    assert not list((repo.parent / 'runner').iterdir())


@pytest.mark.parametrize('key', ['not a key', '   ', KEY.split('\n')[0] + '\nAAAA\n',
                                 KEY.replace('PRIVATE', 'PUBLIC')])
def test_a_push_key_that_is_no_private_key_names_the_input(remote, key):
    repo, origin, sha = remote
    pushed = steps(push_run(repo, sha, key=key))['Push the lowered baseline']
    assert pushed.returncode == 1
    assert 'input push-key' in pushed.stderr
    assert 'AAAA' not in pushed.stderr and 'not a key' not in pushed.stderr
    assert git_verbs(repo) == [] and ssh_calls(repo) == []
    assert tip(origin) == sha


def records_only(work):
    (work / '.github').mkdir(exist_ok=True)
    (work / '.github' / 'ci-thresholds.json').write_text('{"coverage": 93}\n', encoding='utf-8')
    (work / '.github' / 'comment-share.json').write_text('{}\n', encoding='utf-8')


def test_records_only_movement_lands_with_the_in_between_edit_preserved(remote):
    repo, origin, sha = remote
    moved = move(origin, repo.parent, records_only)
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    new = tip(origin)
    assert git(origin, 'rev-parse', f'{new}^') == moved
    assert git(origin, 'diff', '--name-only', moved, new) == BASELINE
    assert show(origin, f'{new}:{BASELINE}') == LOWERED
    assert show(origin, f'{new}:.github/ci-thresholds.json') == b'{"coverage": 93}\n'
    assert len(ssh_calls(repo, 'git-receive-pack')) == 1
    assert git(origin, 'log', '-1', '--format=%an <%ae>|%B', new).strip() == f'{BOT}|ci: tighten type-ratchet records'


def test_a_split_baseline_edit_on_a_moved_tip_merges_clean(remote):
    repo, origin, sha = remote
    moved = move(origin, repo.parent, lambda work: (work / BASELINE).write_bytes(
        b'\n' + (work / BASELINE).read_bytes()))
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    new = tip(origin)
    assert git(origin, 'rev-parse', f'{new}^') == moved
    assert show(origin, f'{new}:{BASELINE}') == b'\n' + LOWERED


def test_a_merge_keeps_the_tip_s_file_mode(remote):
    repo, origin, sha = remote

    def executable(work):
        (work / BASELINE).chmod(0o755)
        records_only(work)
    move(origin, repo.parent, executable)
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert git(origin, 'ls-tree', 'main', BASELINE).split()[0] == '100755'
    assert show(origin, f'main:{BASELINE}') == LOWERED


def test_a_shallow_checkout_merges_onto_a_moved_tip(remote):
    repo, origin, sha = remote
    shallow = repo.parent / 'shallow'
    subprocess.run(['git', 'clone', '-q', '--depth', '1', f'file://{origin}', str(shallow)], check=True)
    assert git(shallow, 'rev-parse', '--is-shallow-repository') == 'true'
    moved = move(origin, repo.parent, records_only)
    pushed = steps(push_run(shallow, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert git(origin, 'rev-parse', 'main^') == moved
    assert show(origin, f'main:{BASELINE}') == LOWERED


def unrelated(origin, tmp):
    other = tmp / 'unrelated'
    other.mkdir()
    git(other, 'init', '-q', '-b', 'main')
    git(other, 'config', 'user.name', 'other')
    git(other, 'config', 'user.email', 'other@example.com')
    (other / BASELINE).write_text('{\n  "error_count": 3\n}\n', encoding='utf-8')
    git(other, 'add', BASELINE)
    git(other, '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'unrelated history')
    git(other, 'push', '-q', '--force', str(origin), 'main')


DROPS = {
    'not-contained': (None, 'could not be read for a three-way merge'),
    'non-records': (lambda work: (work / 'note.txt').write_text('not a record\n'), 'non-records changes'),
    'conflict': (lambda work: (work / BASELINE).write_text('{\n  "error_count": 2\n}\n'), 'conflict'),
    'missing': (lambda work: (work / BASELINE).unlink(), 'missing at the tip'),
    'invalid-json': (lambda work: (work / BASELINE).write_bytes((work / BASELINE).read_bytes() + b'x\n'),
                     'not valid json'),
}


@pytest.mark.parametrize('case', list(DROPS))
def test_each_drop_passes_with_no_commit_and_no_push(remote, case):
    repo, origin, sha = remote
    edit, reason = DROPS[case]
    if edit is None:
        unrelated(origin, repo.parent)
    else:
        move(origin, repo.parent, edit)
    before = tip(origin)
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert '::notice::main moved under the measurement; the next main push measures again' in pushed.stdout
    summary = (repo.parent / 'summary.md').read_text()
    assert '### Dropped: main moved while this run measured' in summary
    assert reason in summary.lower()
    assert not {'commit-tree', 'push'} & set(git_verbs(repo))
    assert ssh_calls(repo, 'git-receive-pack') == []
    assert tip(origin) == before


def test_a_failed_ancestry_read_fails_instead_of_dropping(remote):
    repo, origin, sha = remote
    moved = move(origin, repo.parent, records_only)
    pushed = steps(push_run(repo, sha, FAKE_GIT_FAIL=json.dumps(['merge-base', '--is-ancestor'])))[
        'Push the lowered baseline']
    assert pushed.returncode == 1
    assert 'reading main failed: fatal: injected git failure' in pushed.stderr
    assert '::notice::' not in pushed.stdout
    assert not {'commit-tree', 'push'} & set(git_verbs(repo))
    assert tip(origin) == moved


def test_a_merge_equal_to_the_tip_s_baseline_commits_nothing(remote):
    repo, origin, sha = remote
    moved = move(origin, repo.parent, lambda work: (work / BASELINE).write_bytes(LOWERED))
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert 'nothing to commit' in pushed.stdout
    assert '::notice::' not in pushed.stdout
    assert not {'commit-tree', 'push'} & set(git_verbs(repo))
    assert tip(origin) == moved


@pytest.mark.parametrize('merged', [False, True], ids=['at-github-sha', 'onto-a-moved-tip'])
def test_a_refusal_after_the_branch_moved_passes_without_a_retry(remote, merged):
    repo, origin, sha = remote
    parent = move(origin, repo.parent, records_only) if merged else sha
    pushed = steps(push_run(repo, sha, FAKE_SSH_MOVE_ON_PUSH='1'))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert f"::notice::main moved past {parent} while this run pushed; nothing pushed, the newer push's run" \
        in pushed.stdout
    assert len(ssh_calls(repo, 'git-receive-pack')) == 1
    assert git(origin, 'rev-parse', 'main^') == parent
    assert git(origin, 'log', '-1', '--format=%s', 'main') == 'a newer push'


@pytest.mark.parametrize('merged', [False, True], ids=['at-github-sha', 'at-a-merged-onto-tip'])
def test_a_refusal_while_the_branch_stood_still_fails_naming_it(remote, merged):
    repo, origin, sha = remote
    parent = move(origin, repo.parent, records_only) if merged else sha
    hook = origin / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\necho denied by the ruleset >&2\nexit 1\n', encoding='utf-8')
    hook.chmod(0o755)
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 1
    assert f'refused while main stood at {parent}' in pushed.stderr
    assert 'denied by the ruleset' in pushed.stderr
    assert len(ssh_calls(repo, 'git-receive-pack')) == 1
    assert tip(origin) == parent
    assert not list((repo.parent / 'runner').iterdir())


def test_an_unreadable_branch_after_a_refusal_fails_naming_both(remote):
    repo, origin, sha = remote
    hook = origin / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\necho denied by the ruleset >&2\nexit 1\n', encoding='utf-8')
    hook.chmod(0o755)
    pushed = steps(push_run(repo, sha, FAKE_SSH_REFUSE_READ='after-push'))['Push the lowered baseline']
    assert pushed.returncode == 1
    assert pushed.stderr.startswith('type-ratchet push refused: ')
    assert 'denied by the ruleset' in pushed.stderr
    assert 'reading main failed: ' in pushed.stderr and 'injected read failure' in pushed.stderr
    assert '::notice::' not in pushed.stdout
    assert tip(origin) == sha


@pytest.mark.parametrize('case', ['pushed', 'merged', 'refused', 'dropped'])
def test_no_git_call_receives_the_key(remote, case):
    repo, origin, sha = remote
    if case == 'merged':
        move(origin, repo.parent, records_only)
    if case == 'dropped':
        move(origin, repo.parent, lambda work: (work / 'note.txt').write_text('x\n'))
    if case == 'refused':
        hook = origin / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
        hook.chmod(0o755)
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == int(case == 'refused'), pushed.stderr
    calls = [json.loads(line) for line in (repo.parent / 'git.log').read_text().splitlines()]
    assert 'fetch' in git_verbs(repo)
    assert [call['args'] for call in calls if call['key_in_env']] == []
    assert not any(call['key_in_env'] for call in ssh_calls(repo))


def test_an_ambient_ssh_command_cannot_replace_the_pinned_one(remote):
    repo, origin, sha = remote
    pushed = steps(push_run(repo, sha, GIT_SSH_COMMAND='false'))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert len(ssh_calls(repo)) == 2
    assert tip(origin) != sha


def test_a_pull_request_never_pushes(remote):
    repo, origin, sha = remote
    results = push_run(repo, sha, GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/1/merge')
    assert [name for name, _ in results] == ['Measure and apply the ratchet']
    assert results[0][1].returncode == 0
    assert ssh_calls(repo) == [] and tip(origin) == sha


def test_the_reported_count_drives_the_records_commit(remote):
    repo, origin, sha = remote
    write_report(repo.parent, document(0))
    pushed = steps(push_run(repo, sha))['Push the lowered baseline']
    assert pushed.returncode == 0, pushed.stderr
    assert show(origin, f'main:{BASELINE}') == b'{\n  "error_count": 0\n}\n'
