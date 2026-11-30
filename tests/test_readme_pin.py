"""actionlint.yml's README pin step, run as shipped under bash against a stand-in gh."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STEP = 'Check the README install pin is the newest release or the one before'
RELEASES = ('repos/o/r/releases?per_page=10 --jq '
            '[.[] | select((.draft or .prerelease) | not)][:2][].tag_name')
NEWEST, PREVIOUS, OLDER = 'a' * 40, 'b' * 40, 'c' * 40
PLACEHOLDER = '      - uses: Nitjsefnie-Actions/type-ratchet@<sha> # vX.Y.Z\n'
# Answers the step's two reads from STAND_IN_GH and fails on any call it does not model.
STAND_IN_GH = '''#!{python} -I
import json, os, sys
spec = json.loads(os.environ['STAND_IN_GH'])
call = ' '.join(sys.argv[1:])
if spec['fail']:
    sys.exit('gh: HTTP 502')
if call == {releases!r}:
    print(''.join(tag + '\\n' for tag in spec['tags']), end='')
    sys.exit(0)
for tag, sha in spec['shas'].items():
    if call == f'api repos/o/r/commits/{{tag}} --jq .sha':
        print(sha)
        sys.exit(0)
sys.exit('stand-in gh: unmodelled call: ' + call)
'''
pytestmark = pytest.mark.skipif(sys.platform == 'win32',
                                reason='the step is bash and the stand-in gh an executable script')


def shipped_step():
    workflow = yaml.safe_load((ROOT / '.github/workflows/actionlint.yml').read_text(encoding='utf-8'))
    [step] = [step for step in workflow['jobs']['actionlint']['steps'] if step.get('name') == STEP]
    return step['run']


def run_step(tmp_path, readme, tags=(), fail=False):
    (tmp_path / 'bin').mkdir()
    gh = tmp_path / 'bin' / 'gh'
    gh.write_text(STAND_IN_GH.format(python=sys.executable, releases='api ' + RELEASES), encoding='utf-8')
    gh.chmod(0o755)
    (tmp_path / 'README.md').write_text(readme, encoding='utf-8')
    shas = {'v1.1.0': NEWEST, 'v1.0.0': PREVIOUS, 'v0.9.0': OLDER}
    env = {'PATH': f'{tmp_path / "bin"}:/usr/bin:/bin', 'GITHUB_REPOSITORY': 'o/r', 'GH_TOKEN': 'token',
           'STAND_IN_GH': json.dumps({'tags': list(tags), 'shas': shas, 'fail': fail})}
    return subprocess.run([shutil.which('bash') or 'bash', '-e', '-c', shipped_step()], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60, check=False)


def pin(sha, tag):
    return f'      - uses: Nitjsefnie-Actions/type-ratchet@{sha} # {tag}\n'


@pytest.mark.parametrize('readme', [PLACEHOLDER, PLACEHOLDER.lstrip(' -')], ids=['step', 'bare'])
def test_with_no_release_only_the_placeholder_passes(tmp_path, readme):
    result = run_step(tmp_path, f'text\n{readme}')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'No release is published; README.md carries the placeholder pin.' in result.stdout


@pytest.mark.parametrize('readme', [pin(NEWEST, 'v1.1.0'), PLACEHOLDER.replace('vX.Y.Z', 'v1.0.0'),
                                    PLACEHOLDER.rstrip('\n') + ' extra\n'], ids=['real', 'near-miss', 'trailing'])
def test_with_no_release_anything_else_fails(tmp_path, readme):
    result = run_step(tmp_path, readme)
    assert result.returncode == 1
    assert 'No release is published, so README.md must pin' in result.stdout


@pytest.mark.parametrize('sha, tag, tags', [(NEWEST, 'v1.1.0', ('v1.1.0', 'v1.0.0')),
                                            (PREVIOUS, 'v1.0.0', ('v1.1.0', 'v1.0.0')),
                                            (NEWEST, 'v1.1.0', ('v1.1.0',))],
                         ids=['newest', 'previous', 'only'])
def test_the_newest_two_releases_pass(tmp_path, sha, tag, tags):
    result = run_step(tmp_path, pin(sha, tag), tags)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == f'README.md pins {tag}.'


@pytest.mark.parametrize('readme, message', [
    (pin(OLDER, 'v0.9.0'), f'README.md pins {OLDER}, which is neither of the newest two releases'),
    (pin(NEWEST, 'v1.0.0'), "README.md pins v1.1.0 but its comment reads 'v1.0.0'."),
    (PLACEHOLDER, 'README.md pins <sha>, which is neither of the newest two releases'),
], ids=['older', 'wrong-comment', 'placeholder-after-release'])
def test_once_a_release_exists_anything_else_fails(tmp_path, readme, message):
    result = run_step(tmp_path, readme, ('v1.1.0', 'v1.0.0'))
    assert result.returncode == 1
    assert message in result.stdout


@pytest.mark.parametrize('readme', [PLACEHOLDER * 2, 'no pin here\n'], ids=['two', 'none'])
def test_exactly_one_pin_line_is_required(tmp_path, readme):
    result = run_step(tmp_path, readme)
    assert result.returncode == 1
    assert "Expected exactly one 'uses: Nitjsefnie-Actions/type-ratchet@' line in README.md." in result.stdout


def test_a_failed_release_read_fails_the_step(tmp_path):
    result = run_step(tmp_path, PLACEHOLDER, fail=True)
    assert result.returncode != 0
    assert 'gh: HTTP 502' in result.stderr and 'placeholder' not in result.stdout
