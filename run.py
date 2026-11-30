#!/usr/bin/env python3
"""Validate the inputs, install the consumer's toolchain, measure and dispatch."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import type_ratchet

REQUIREMENTS = ('requirements-lint.txt', 'requirements-test.txt')
PIP = ('python', '-m', 'pip', 'install', '--require-hashes', '--only-binary=:all:',
       '--retries', '8', '--timeout', '60', '-r')


def project_input(value: str, root: Path) -> str:
    # Padding is refused outright: Windows resolves a trailing space to the unpadded path.
    if value and (value != value.strip() or value.startswith('-')
                  or not (root / value).resolve().is_relative_to(root) or not (root / value).exists()):
        raise ValueError(f'input project must name a path inside the checkout, got {value!r}')
    return value


def main() -> int:
    try:
        root = Path(os.environ.get('GITHUB_WORKSPACE') or os.getcwd()).resolve()
        project = project_input(os.environ.get('TYPE_RATCHET_PROJECT', ''), root)
        key_set = os.environ.get('TYPE_RATCHET_PUSH_KEY_SET', 'false')
        if key_set not in ('true', 'false'):
            raise ValueError(f'input push-key: its presence must read true or false, got {key_set!r}')
        event = os.environ.get('GITHUB_EVENT_NAME', '')
        ref = os.environ.get('GITHUB_REF', '')
        default = os.environ.get('TYPE_RATCHET_DEFAULT_BRANCH', '')
        pushed = event == 'push' and bool(default) and ref == f'refs/heads/{default}'
        if event not in ('pull_request', 'workflow_dispatch') and not pushed:
            raise ValueError(f'event {event!r} on ref {ref!r} is not a pull_request, a '
                             f'workflow_dispatch or a push to the default branch {default!r}')
        for name in REQUIREMENTS:
            if not (root / name).is_file():
                raise ValueError(f'{name} is missing from the checkout root')
        for name in REQUIREMENTS:
            subprocess.run([*PIP, name], cwd=root, check=True)
        pyright = shutil.which('pyright')
        if pyright is None:
            raise ValueError('pyright is not on PATH after the installs; pin it in requirements-lint.txt')
        # pyright exits 1 while a backlog stands: the report, not its status, is the gate.
        measured = subprocess.run([pyright, '--outputjson', *(['--project', project] if project else [])],
                                  cwd=root, stdout=subprocess.PIPE, check=False)
        baseline = str(root / 'pyright-baseline.json')
        with tempfile.TemporaryDirectory(dir=os.environ.get('RUNNER_TEMP')) as scratch:
            report = Path(scratch) / 'pyright-report.json'
            report.write_bytes(measured.stdout)
            status = type_ratchet.main([str(report), '--baseline', baseline])
            if status or not pushed:
                return status
            status = type_ratchet.main([str(report), '--baseline', baseline, '--tighten'])
        if status:
            return 0 if status == 3 else status
        if key_set == 'false':
            raise ValueError('the error count fell, but input push-key is empty, so the lowered '
                             'pyright-baseline.json cannot be committed: set push-key to the '
                             f'MASTER_PUSH_DEPLOY_KEY secret of the {default}-push environment')
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            output.write('changed=true\n')
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'type-ratchet failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
