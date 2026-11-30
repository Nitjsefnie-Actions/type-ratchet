"""The measuring step: inputs, toolchain, pyright and event dispatch."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = yaml.load((ROOT / 'action.yml').read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
POSIX = pytest.mark.skipif(sys.platform == 'win32',
                           reason='the stand-in tools are POSIX scripts and the steps run in bash')
INSTALL = ['-m', 'pip', 'install', '--require-hashes', '--only-binary=:all:',
           '--retries', '8', '--timeout', '60', '-r']
# Each logs its argv and working directory. The python stand-in plays pip: it
# installs the pyright stand-in when it installs requirements-lint.txt.
STAND_IN_PYTHON = '''#!{python} -I
import json, os, shutil, sys
with open(os.environ['STAND_IN_LOG'], 'a') as log:
    log.write(json.dumps({{'tool': 'python', 'argv': sys.argv[1:], 'cwd': os.getcwd()}}) + '\\n')
if sys.argv[-1] == 'requirements-lint.txt' and os.environ.get('STAND_IN_INSTALLS_PYRIGHT') != 'false':
    shutil.copy2(os.environ['STAND_IN_PYRIGHT'], os.path.join(os.path.dirname(__file__), 'pyright'))
sys.exit(int(os.environ.get('STAND_IN_PIP_STATUS', '0')))
'''
STAND_IN_PYRIGHT = '''#!{python} -I
import json, os, sys
with open(os.environ['STAND_IN_LOG'], 'a') as log:
    log.write(json.dumps({{'tool': 'pyright', 'argv': sys.argv[1:], 'cwd': os.getcwd()}}) + '\\n')
with open(os.environ['STAND_IN_REPORT'], 'rb') as report:
    sys.stdout.buffer.write(report.read())
sys.exit(int(os.environ.get('STAND_IN_PYRIGHT_STATUS', '1')))
'''


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def document(errors):
    diagnostics = [{'file': f'/repo/f{index}.py', 'severity': 'error', 'message': 'm'}
                   for index in range(errors)]
    return {'generalDiagnostics': diagnostics, 'summary': {'errorCount': errors}}


def write_report(tmp, report):
    path = tmp / 'report.json'
    path.write_text(report if isinstance(report, str) else json.dumps(report), encoding='utf-8')


def commit(repo, message):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def consumer(tmp_path):
    """A detached checkout of main recording 3 errors, a bare origin, and the stand-in tools.

    The stand-in pyright reports 1 error until a test writes another report."""
    origin = tmp_path / 'origin.git'
    subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], check=True)
    repo = tmp_path / 'checkout'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'config', 'user.name', 'fixture')
    git(repo, 'config', 'user.email', 'fixture@example.com')
    git(repo, 'config', 'commit.gpgsign', 'false')
    for name in ('requirements-lint.txt', 'requirements-test.txt'):
        (repo / name).write_text(f'# {name}\n', encoding='utf-8')
    (repo / 'pyright-baseline.json').write_text('{\n  "error_count": 3\n}\n', encoding='utf-8')
    (repo / 'x.py').write_text('x = 1\n', encoding='utf-8')
    sha = commit(repo, 'default branch tip')
    git(repo, 'push', '-q', str(origin), 'main')
    git(repo, 'checkout', '-q', '--detach', sha)
    for name in ('bin', 'tools', 'runner'):
        (tmp_path / name).mkdir()
    for path, text in ((tmp_path / 'bin' / 'python', STAND_IN_PYTHON),
                       (tmp_path / 'tools' / 'pyright', STAND_IN_PYRIGHT)):
        path.write_text(text.format(python=sys.executable), encoding='utf-8')
        path.chmod(0o755)
    if sys.platform != 'win32':
        (tmp_path / 'bin' / 'python3').symlink_to(sys.executable)
    write_report(tmp_path, document(1))
    return repo, origin, sha


def calls(repo, tool=None):
    log = repo.parent / 'tools.log'
    found = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [call for call in found if tool in (None, call['tool'])]


def base_env(repo, sha, **overrides):
    tmp = repo.parent
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(('TYPE_RATCHET_', 'GITHUB_'))}
    env.update(GITHUB_WORKSPACE=str(repo), GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/main',
               GITHUB_SHA=sha, GITHUB_REPOSITORY='owner/consumer', GITHUB_ACTION_PATH=str(ROOT),
               GITHUB_STEP_SUMMARY=str(tmp / 'summary.md'), RUNNER_TEMP=str(tmp / 'runner'),
               PATH=f'{tmp / "bin"}{os.pathsep}{os.environ["PATH"]}',
               STAND_IN_LOG=str(tmp / 'tools.log'), STAND_IN_REPORT=str(tmp / 'report.json'),
               STAND_IN_PYRIGHT=str(tmp / 'tools' / 'pyright'))
    env.update(overrides)
    return {name: value for name, value in env.items() if value is not None}


def resolve(expression, inputs, github):
    """The expressions action.yml's env blocks use: an input, an input's presence, a context."""
    inner = expression.removeprefix('${{').removesuffix('}}').strip()
    name, presence = inner.removesuffix(" != ''"), inner.endswith(" != ''")
    if name.startswith('inputs.'):
        value = inputs.get(name[7:], ACTION['inputs'][name[7:]]['default'])
        return str(value != '').lower() if presence else value
    return github[name]


def run_action(repo, sha, inputs=None, default='main', **overrides):
    """Run action.yml's run steps in order as the runner would; return each step's result."""
    env = base_env(repo, sha, **overrides)
    github = {'github.event.repository.default_branch': default}
    outputs, results = {}, []
    for index, step in enumerate(ACTION['runs']['steps']):
        if 'run' not in step:
            continue
        if 'if' in step:
            found = re.fullmatch(r"steps\.(\w+)\.outputs\.(\w+) == '(\w+)'", step['if'])
            assert found, step['if']
            if outputs.get(found[1], {}).get(found[2]) != found[3]:
                continue
        output = repo.parent / f'output-{index}'
        output.write_text('', encoding='utf-8')
        step_env = {**env, 'GITHUB_OUTPUT': str(output),
                    **{name: resolve(value, inputs or {}, github) for name, value in step['env'].items()}}
        result = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', step['run']],
                                cwd=repo, env=step_env, capture_output=True, text=True, timeout=120, check=False)
        results.append((step['name'], result))
        outputs[step.get('id')] = dict(line.split('=', 1) for line in output.read_text().splitlines())
        if result.returncode:
            break
    return results


def measure(repo, sha='0' * 40, **overrides):
    """run.py alone, with the measuring step's env as overrides give it."""
    env = base_env(repo, sha, **{'GITHUB_OUTPUT': str(repo.parent / 'output'), 'TYPE_RATCHET_PROJECT': '',
                                 'TYPE_RATCHET_PUSH_KEY_SET': 'false', 'TYPE_RATCHET_DEFAULT_BRANCH': 'main',
                                 **overrides})
    (repo.parent / 'output').write_text('', encoding='utf-8')
    return subprocess.run([sys.executable, '-I', str(ROOT / 'run.py')], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=120, check=False)


def test_inputs_reach_the_steps_only_through_env():
    for step in ACTION['runs']['steps']:
        assert '${{' not in step.get('run', '')
    measuring = next(step for step in ACTION['runs']['steps'] if step.get('id') == 'ratchet')
    assert measuring['env']['TYPE_RATCHET_PROJECT'] == '${{ inputs.project }}'
    assert ACTION['inputs']['project']['default'] == ''
    assert ACTION['inputs']['push-key']['default'] == ''


@pytest.mark.parametrize('value', ['-p', '--version', '../outside.json', '/etc', 'missing.json', ' ', 'sub ', ' sub'])
def test_an_invalid_project_names_the_input(consumer, value):
    repo, _, _ = consumer
    # A dash path that exists would still read as an option; a padded one, even where it exists.
    (repo / '-p').mkdir()
    for padded in ('sub ', ' sub'):
        (repo / padded).mkdir(exist_ok=True)
    (repo / '--version').write_text('{}\n', encoding='utf-8')
    (repo.parent / 'outside.json').write_text('{}\n', encoding='utf-8')
    result = measure(repo, TYPE_RATCHET_PROJECT=value, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 1
    assert 'input project' in result.stderr
    assert calls(repo) == []


@pytest.mark.skipif(sys.platform == 'win32', reason='a symlink needs privileges on Windows')
def test_a_project_symlink_out_of_the_checkout_names_the_input(consumer):
    repo, _, _ = consumer
    (repo.parent / 'outside.json').write_text('{}\n', encoding='utf-8')
    (repo / 'linked.json').symlink_to(repo.parent / 'outside.json')
    result = measure(repo, TYPE_RATCHET_PROJECT='linked.json', GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 1 and 'input project' in result.stderr


@pytest.mark.parametrize('value', ['yes', '', 'True', 'false '])
def test_an_invalid_push_key_presence_names_the_input(consumer, value):
    repo, _, _ = consumer
    result = measure(repo, TYPE_RATCHET_PUSH_KEY_SET=value, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 1
    assert 'input push-key' in result.stderr
    assert calls(repo) == []


@POSIX
@pytest.mark.parametrize('project', ['', 'pyrightconfig.json', 'sub dir'])
def test_installs_lint_then_test_requirements_then_runs_pyright(consumer, project):
    repo, _, _ = consumer
    (repo / 'pyrightconfig.json').write_text('{}\n', encoding='utf-8')
    (repo / 'sub dir').mkdir()
    result = measure(repo, TYPE_RATCHET_PROJECT=project, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith('type errors: 1 measured, 3 recorded: within baseline\n')
    assert [call['argv'] for call in calls(repo)] == [
        INSTALL + ['requirements-lint.txt'], INSTALL + ['requirements-test.txt'],
        ['--outputjson', *(['--project', project] if project else [])]]
    assert {call['cwd'] for call in calls(repo)} == {str(repo.resolve())}


@POSIX
@pytest.mark.parametrize('missing', ['requirements-lint.txt', 'requirements-test.txt'])
def test_a_missing_requirements_file_fails_naming_it(consumer, missing):
    repo, _, _ = consumer
    (repo / missing).unlink()
    result = measure(repo, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 1
    assert f'{missing} is missing' in result.stderr
    assert calls(repo) == []


@POSIX
def test_a_failed_install_fails_the_run(consumer):
    repo, _, _ = consumer
    result = measure(repo, GITHUB_EVENT_NAME='pull_request', STAND_IN_PIP_STATUS='1')
    assert result.returncode == 1
    assert 'type-ratchet failed:' in result.stderr
    assert len(calls(repo)) == 1 and calls(repo, 'pyright') == []


@POSIX
def test_no_pyright_after_the_installs_names_requirements_lint(consumer):
    repo, _, _ = consumer
    result = measure(repo, GITHUB_EVENT_NAME='pull_request', STAND_IN_INSTALLS_PYRIGHT='false',
                     PATH=f'{repo.parent / "bin"}{os.pathsep}/usr/bin{os.pathsep}/bin')
    assert result.returncode == 1
    assert 'pyright is not on PATH' in result.stderr and 'requirements-lint.txt' in result.stderr
    assert len(calls(repo, 'python')) == 2


@POSIX
@pytest.mark.parametrize('status', [0, 1, 2])
def test_pyright_s_exit_status_alone_never_fails_the_run(consumer, status):
    repo, _, _ = consumer
    result = measure(repo, GITHUB_EVENT_NAME='pull_request', STAND_IN_PYRIGHT_STATUS=str(status))
    assert result.returncode == 0, result.stderr
    assert 'type errors: 1 measured, 3 recorded: within baseline' in result.stdout


@POSIX
@pytest.mark.parametrize('report,reason', [
    ('', 'Expecting value'), ('pyright crashed\n', 'Expecting value'),
    ('[]', 'the report is not a JSON object'),
    ('{"generalDiagnostics": {}}', '"generalDiagnostics" is not a list'),
    ('{"generalDiagnostics": [1]}', '"generalDiagnostics" carries a non-object entry')])
def test_an_unparseable_report_fails_without_a_verdict(consumer, report, reason):
    repo, _, _ = consumer
    write_report(repo.parent, report)
    result = measure(repo, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 2
    assert 'type errors:' not in result.stdout
    assert 'type_ratchet: ' in result.stderr and reason in result.stderr


@POSIX
@pytest.mark.parametrize('content,reason', [
    (None, 'pyright-baseline.json'), ('{bad', 'pyright-baseline.json is not valid JSON: '),
    ('[3]', 'pyright-baseline.json must be a JSON object with "error_count"'),
    ('{"count": 3}', 'pyright-baseline.json must be a JSON object with "error_count"'),
    ('{"error_count": false}', 'pyright-baseline.json: "error_count" must be a non-negative integer'),
    ('{"error_count": -1}', 'pyright-baseline.json: "error_count" must be a non-negative integer')])
def test_a_malformed_baseline_fails_naming_the_file(consumer, content, reason):
    repo, _, _ = consumer
    baseline = repo / 'pyright-baseline.json'
    if content is None:
        baseline.unlink()
    else:
        baseline.write_text(content, encoding='utf-8')
    result = measure(repo, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 2
    assert 'type errors:' not in result.stdout
    assert reason in result.stderr


@POSIX
def test_an_over_baseline_count_fails_and_a_raised_baseline_admits_it(consumer):
    repo, _, _ = consumer
    write_report(repo.parent, document(4))
    result = measure(repo, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 1
    assert result.stdout.endswith('type errors: 4 measured, 3 recorded: over baseline\n')
    # A pull request's own tree may raise the recorded count, as in the copies.
    (repo / 'pyright-baseline.json').write_text('{"error_count": 4}\n', encoding='utf-8')
    result = measure(repo, GITHUB_EVENT_NAME='pull_request')
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith('type errors: 4 measured, 4 recorded: within baseline\n')


@POSIX
@pytest.mark.parametrize('event,ref,default,outcome', [
    ('pull_request', 'refs/pull/1/merge', 'main', 'check'),
    ('workflow_dispatch', 'refs/heads/topic', 'main', 'check'),
    ('workflow_dispatch', 'refs/heads/main', 'main', 'check'),
    ('push', 'refs/heads/main', 'main', 'tighten'), ('push', 'refs/heads/master', 'master', 'tighten'),
    ('push', 'refs/heads/topic', 'main', 'refused'), ('push', 'refs/heads/master', 'main', 'refused'),
    ('push', 'refs/tags/main', 'main', 'refused'), ('push', 'refs/heads/', '', 'refused'),
    ('schedule', 'refs/heads/main', 'main', 'refused'),
    ('pull_request_target', 'refs/heads/main', 'main', 'refused'), ('', 'refs/heads/main', 'main', 'refused')])
def test_event_dispatch(consumer, event, ref, default, outcome):
    repo, _, _ = consumer
    baseline = repo / 'pyright-baseline.json'
    before = baseline.read_bytes()
    result = measure(repo, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, TYPE_RATCHET_DEFAULT_BRANCH=default,
                     TYPE_RATCHET_PUSH_KEY_SET='true')
    output = (repo.parent / 'output').read_text()
    if outcome == 'refused':
        assert result.returncode == 1
        assert f'event {event!r} on ref {ref!r}' in result.stderr
        assert calls(repo) == []
    else:
        assert result.returncode == 0, result.stderr
        assert 'type errors: 1 measured, 3 recorded: within baseline' in result.stdout
    if outcome == 'tighten':
        assert baseline.read_bytes() == b'{\n  "error_count": 1\n}\n'
        assert output == 'changed=true\n'
    else:
        assert baseline.read_bytes() == before
        assert output == ''


@POSIX
def test_tightening_refuses_an_incomplete_report_without_writing(consumer):
    repo, _, _ = consumer
    before = (repo / 'pyright-baseline.json').read_bytes()
    write_report(repo.parent, {'generalDiagnostics': []})
    result = measure(repo, TYPE_RATCHET_PUSH_KEY_SET='true')
    assert result.returncode == 2
    assert 'tightening requires diagnostics and a summary' in result.stderr
    assert (repo / 'pyright-baseline.json').read_bytes() == before
    assert (repo.parent / 'output').read_text() == ''


@POSIX
@pytest.mark.parametrize('errors', [3, 4])
def test_an_equal_or_higher_push_count_writes_nothing(consumer, errors):
    repo, _, sha = consumer
    write_report(repo.parent, document(errors))
    before = (repo / 'pyright-baseline.json').read_bytes()
    results = run_action(repo, sha, inputs={'push-key': 'unused'})
    assert [name for name, _ in results] == ['Measure and apply the ratchet']
    assert results[0][1].returncode == int(errors > 3), results[0][1].stderr
    assert (repo / 'pyright-baseline.json').read_bytes() == before


@POSIX
@pytest.mark.parametrize('default', ['main', 'trunk'])
def test_an_empty_push_key_fails_only_when_the_count_fell(consumer, default):
    repo, origin, sha = consumer
    # Any git call would land in the log.
    fake_git = repo.parent / 'bin' / 'git'
    fake_git.write_text('#!/bin/sh\necho "$@" >> "$STAND_IN_GIT_LOG"\nexit 1\n', encoding='utf-8')
    fake_git.chmod(0o755)
    git_log = repo.parent / 'git.log'
    results = run_action(repo, sha, default=default, GITHUB_REF=f'refs/heads/{default}',
                         STAND_IN_GIT_LOG=str(git_log))
    [(_, result)] = results
    assert result.returncode == 1
    assert 'input push-key is empty' in result.stderr
    assert f'MASTER_PUSH_DEPLOY_KEY secret of the {default}-push environment' in result.stderr
    assert not git_log.exists()
    write_report(repo.parent, document(3))
    git(repo, 'checkout', '-q', '-f', sha)
    [(_, result)] = run_action(repo, sha, default=default, GITHUB_REF=f'refs/heads/{default}',
                               STAND_IN_GIT_LOG=str(git_log))
    assert result.returncode == 0, result.stderr
    assert not git_log.exists()
    assert git(origin, 'rev-parse', 'main') == sha


@POSIX
def test_the_steps_resolve_input_defaults_from_metadata(consumer):
    repo, _, sha = consumer
    [(_, result)] = run_action(repo, sha, GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/1/merge')
    assert result.returncode == 0, result.stderr
    assert calls(repo, 'pyright')[0]['argv'] == ['--outputjson']


@POSIX
def test_input_text_never_executes(consumer):
    repo, _, sha = consumer
    [(_, result)] = run_action(repo, sha, inputs={'project': '$(touch owned)'},
                               GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/1/merge')
    assert result.returncode == 1 and 'input project' in result.stderr
    assert not (repo / 'owned').exists()


@POSIX
def test_consumer_modules_are_not_imported(consumer):
    repo, _, _ = consumer
    marker = repo / 'executed'
    for name in ('type_ratchet.py', 'sitecustomize.py', 'usercustomize.py', 'json.py'):
        (repo / name).write_text(f'open({str(marker)!r}, "w").close()\n', encoding='utf-8')
    result = measure(repo, GITHUB_EVENT_NAME='pull_request', PYTHONPATH=str(repo))
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
