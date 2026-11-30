"""The README install block, asserted and run as written."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

# consumer and remote are fixtures pytest resolves by parameter name, so no code reads them.
from tests.test_action import ACTION, consumer  # pylint: disable=unused-import
from tests.test_push_records import BASELINE, KEY, LOWERED, POSIX, push_run, show, ssh_calls, steps, tip
from tests.test_push_records import remote  # pylint: disable=unused-import

ROOT = Path(__file__).resolve().parents[1]
GATE = ("github.event_name == 'pull_request' || github.event_name == 'workflow_dispatch' || "
        "(github.event_name == 'push' && github.ref_type == 'branch' && "
        "github.ref_name == github.event.repository.default_branch)")


def install_block():
    text = (ROOT / 'README.md').read_text(encoding='utf-8')
    fence = re.search(r'```yaml\n(.*?)```', text, re.S)
    assert fence, 'the README install block is the first yaml fence'
    return fence.group(1), yaml.load(fence.group(1), Loader=yaml.BaseLoader)


def evaluate(expression, context):
    """The GitHub expression subset the block uses: ==, !=, &&, ||, (), format()."""
    tokens = re.findall(r"'[^']*'|[=!]=|&&|\|\||[(),]|[\w.-]+",
                        expression.strip().removeprefix('${{').removesuffix('}}'))
    position = 0

    def take():
        nonlocal position
        position += 1
        return tokens[position - 1]

    def primary():
        token = take()
        if token == '(':
            value = either()
            assert take() == ')'
            return value
        if token.startswith("'"):
            return token[1:-1]
        if tokens[position:position + 1] == ['(']:
            take()
            args = [either()]
            while take() == ',':
                args.append(either())
            assert token == 'format'
            return args[0].format(*args[1:])
        return context.get(token, '')

    def compare():
        value = primary()
        while tokens[position:position + 1] in (['=='], ['!=']):
            equal = take() == '=='
            # GitHub compares strings ignoring case.
            value = (str(value).casefold() == str(primary()).casefold()) is equal
        return value

    def both():
        value = compare()
        while tokens[position:position + 1] == ['&&']:
            take()
            right = compare()
            value = right if value else value
        return value

    def either():
        value = both()
        while tokens[position:position + 1] == ['||']:
            take()
            right = both()
            value = value if value else right
        return value

    result = either()
    assert position == len(tokens), expression
    return result


def context(event, ref_type='branch', ref_name='main', default='main', sha='a1'):
    return {'github.event_name': event, 'github.ref_type': ref_type, 'github.ref_name': ref_name,
            'github.ref': f'refs/heads/{ref_name}' if event != 'pull_request' else f'refs/pull/{ref_name}',
            'github.event.repository.default_branch': default, 'github.sha': sha}


def test_install_block_shape():
    raw, block = install_block()
    assert block['name'] == 'types'
    assert block['on'] == {'pull_request': '', 'push': {'branches': ['main', 'master']}, 'workflow_dispatch': ''}
    assert block['permissions'] == {'contents': 'read'}
    assert list(block['jobs']) == ['types']
    job = block['jobs']['types']
    assert job['runs-on'] == 'ubuntu-latest' and job['timeout-minutes'] == '10'
    assert block['concurrency'] == {
        'group': "types-${{ github.event_name == 'push' && github.sha || github.ref }}", 'cancel-in-progress': 'true'}
    checkout, action_step = job['steps']
    assert checkout['if'] == action_step['if'] == GATE
    # Security invariant: no token stays in the checkout; the default ref is the measured one.
    assert checkout['with'] == {'persist-credentials': 'false'}
    assert action_step['uses'].startswith('Nitjsefnie-Actions/type-ratchet@')
    # Consistency with action.yml: every input shown at its default, and the key from the secret.
    assert action_step['with'] == {**{name: item['default'] for name, item in ACTION['inputs'].items()},
                                   'push-key': '${{ secrets.MASTER_PUSH_DEPLOY_KEY }}'}
    # The YAML parser strips pin comments: match the raw fence, and only the pins' shape.
    pins = re.findall(r'uses: ([\w./-]+)@(\S+) # (\S+)\n', raw)
    assert [name for name, _, _ in pins] == ['actions/checkout', 'Nitjsefnie-Actions/type-ratchet']
    for name, ref, version in pins:
        placeholder = name == 'Nitjsefnie-Actions/type-ratchet' and (ref, version) == ('<sha>', 'vX.Y.Z')
        assert placeholder or (re.fullmatch(r'[0-9a-f]{40}', ref) and re.fullmatch(r'v\d+\.\d+\.\d+', version))


@pytest.mark.parametrize('github,environment,runs', [
    (context('pull_request', ref_name='1/merge'), '', True), (context('workflow_dispatch'), '', True),
    (context('workflow_dispatch', ref_name='topic'), '', True),
    (context('push'), 'main-push', True), (context('push', ref_name='master', default='master'), 'master-push', True),
    (context('push', ref_name='master'), '', False), (context('push', ref_name='main', default='master'), '', False),
    (context('push', ref_type='tag'), '', False)],
    ids=['pull-request', 'dispatch', 'dispatch-topic', 'main-push', 'master-push', 'non-default-master',
         'non-default-main', 'tag'])
def test_environment_binds_only_on_a_default_branch_push(github, environment, runs):
    _, block = install_block()
    job = block['jobs']['types']
    assert evaluate(job['environment'], github) == environment
    assert all(bool(evaluate(step['if'], github)) is runs for step in job['steps'])


def test_a_records_commit_s_push_run_cancels_no_earlier_commit_s_run():
    _, block = install_block()

    def group(github):
        return re.sub(r'\$\{\{(.*?)\}\}', lambda found: str(evaluate(found[1], github)), block['concurrency']['group'])
    assert group(context('push', sha='a1')) == 'types-a1'
    assert group(context('push', sha='b2')) == 'types-b2'
    assert group(context('pull_request', ref_name='1/merge', sha='a1')) == \
        group(context('pull_request', ref_name='1/merge', sha='b2')) == 'types-refs/pull/1/merge'


@POSIX
@pytest.mark.parametrize('github,runs', [
    (context('pull_request', ref_name='1/merge'), True), (context('workflow_dispatch'), True),
    (context('push'), True), (context('push', ref_name='master'), False)],
    ids=['pull-request', 'dispatch', 'main-push', 'non-default-push'])
def test_the_block_runs_as_written_against_a_consumer(remote, github, runs):
    repo, origin, sha = remote
    _, block = install_block()
    job = block['jobs']['types']
    if not runs:
        # The job completes green without measuring.
        assert not any(evaluate(step['if'], github) for step in job['steps'])
        return
    action_step = job['steps'][1]
    assert evaluate(action_step['if'], github)
    # The secret reads empty unless the job bound the default branch's environment.
    secrets = {'${{ secrets.MASTER_PUSH_DEPLOY_KEY }}': KEY if evaluate(job['environment'], github) else ''}
    inputs = {name: secrets[value] if value in secrets else value for name, value in action_step['with'].items()}
    results = steps(push_run(repo, sha, key=inputs.pop('push-key'), inputs=inputs,
                             GITHUB_EVENT_NAME=github['github.event_name'], GITHUB_REF=github['github.ref']))
    measured = results['Measure and apply the ratchet']
    assert measured.returncode == 0, measured.stderr
    assert 'type errors: 1 measured, 3 recorded: within baseline' in measured.stdout
    if github['github.event_name'] == 'push':
        assert results['Push the lowered baseline'].returncode == 0
        assert show(origin, f'main:{BASELINE}') == LOWERED
    else:
        assert list(results) == ['Measure and apply the ratchet']
        assert ssh_calls(repo) == [] and tip(origin) == sha
