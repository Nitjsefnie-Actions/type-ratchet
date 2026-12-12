#!/usr/bin/env python3
"""Gate pyright's error count against pyright-baseline.json: exit 1 over, 2 invalid input; --tighten exits 0 lowered, 3 unchanged."""
import argparse
import json
import sys
import tempfile
from pathlib import Path

# Relative, so it names the consumer's checkout root, never this script's directory.
BASELINE = Path('pyright-baseline.json')


def count_errors(document):
    if not isinstance(document, dict):
        raise ValueError('the report is not a JSON object')
    diagnostics = document.get('generalDiagnostics', [])
    if not isinstance(diagnostics, list):
        raise ValueError('"generalDiagnostics" is not a list')
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, dict):
            raise ValueError(
                '"generalDiagnostics" carries a non-object entry')
    return sum(1 for diagnostic in diagnostics
               if diagnostic.get('severity') == 'error')


def load_baseline(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as error:
        raise ValueError(f'{path} is not valid JSON: {error}') from None
    if not isinstance(data, dict) or 'error_count' not in data:
        raise ValueError(f'{path} must be a JSON object with "error_count"')
    count = data['error_count']
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(
            f'{path}: "error_count" must be a non-negative integer')
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Gate the pyright type-error count against the '
                    'committed baseline.')
    parser.add_argument(
        'report', nargs='?', type=Path, default=None,
        help='pyright --outputjson document (default: stdin)')
    parser.add_argument(
        '--baseline', type=Path, default=BASELINE,
        help='baseline JSON holding {"error_count": N} '
             '(default: pyright-baseline.json in the working directory)')
    parser.add_argument('--tighten', action='store_true',
                        help='lower the baseline only when strictly fewer errors are measured')
    arguments = parser.parse_args(argv)
    try:
        text = (arguments.report.read_text(encoding='utf-8')
                if arguments.report is not None else sys.stdin.read())
        document = json.loads(text)
        measured = count_errors(document)
        recorded = load_baseline(arguments.baseline)
        if arguments.tighten:
            diagnostics = document.get('generalDiagnostics')
            summary = document.get('summary')
            if not isinstance(diagnostics, list) or not isinstance(summary, dict):
                raise ValueError('tightening requires diagnostics and a summary')
            reported = summary.get('errorCount')
            if type(reported) is not int or reported != measured:
                raise ValueError('summary errorCount must match the measured error count')
            if any(item.get('severity') not in ('error', 'warning', 'information')
                   for item in diagnostics):
                raise ValueError('tightening requires a valid severity on every diagnostic')
            if measured >= recorded:
                return 3
            # Replace only after the full record is written, so an interrupted write leaves the baseline intact.
            with tempfile.TemporaryDirectory(dir=arguments.baseline.parent,
                                             prefix='.type-ratchet-') as directory:
                staged = Path(directory) / arguments.baseline.name
                staged.write_text(json.dumps({'error_count': measured}, indent=2) + '\n',
                                  encoding='utf-8', newline='\n')
                staged.chmod(arguments.baseline.stat().st_mode)
                staged.replace(arguments.baseline)
            return 0
    except (OSError, ValueError) as error:
        print(f'type_ratchet: {error}', file=sys.stderr)
        return 2
    verdict = ('over baseline' if measured > recorded
               else 'within baseline')
    print(f'type errors: {measured} measured, {recorded} recorded: '
          f'{verdict}')
    return int(measured > recorded)


if __name__ == '__main__':
    raise SystemExit(main())
