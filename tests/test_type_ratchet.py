"""The type-error ratchet is the gate on pyright's measured error count.

The fixtures are JSON documents shaped like pyright's ``--outputjson``
output; nothing here runs the real checker. The suite drives the module
in-process; subprocess tests pin the ``__main__`` entry point mapping the
verdict to the process exit status.
"""
import contextlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import type_ratchet

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'type_ratchet.py'


def document(errors=0, warnings=0, informations=0):
    """Return a pyright --outputjson-shaped document with fake findings."""
    diagnostics = []
    for severity, count in (('error', errors), ('warning', warnings),
                            ('information', informations)):
        diagnostics.extend({
            'file': f'/repo/file{index}.py',
            'severity': severity,
            'message': f'{severity} {index}',
            'rule': 'reportFakeFinding',
        } for index in range(count))
    return {'generalDiagnostics': diagnostics,
            'summary': {'filesAnalyzed': 1, 'errorCount': errors,
                        'warningCount': warnings,
                        'informationCount': informations}}


def baseline(path, count):
    path.write_text(json.dumps({'error_count': count}), encoding='utf-8')


def invoke(*arguments, report=None, stdin_text=None):
    """Call the ratchet's main() in-process; return (exit code, stdout)."""
    argv = [str(argument) for argument in arguments]
    if report is not None:
        stdin_text = json.dumps(report)
    stdout = io.StringIO()
    original_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin_text if stdin_text is not None else '')
    try:
        with contextlib.redirect_stdout(stdout):
            code = type_ratchet.main(argv)
    finally:
        sys.stdin = original_stdin
    return code, stdout.getvalue()


def test_document_at_baseline_passes_and_names_both_counts(tmp_path):
    baseline(tmp_path / 'baseline.json', 3)
    code, out = invoke('--baseline', tmp_path / 'baseline.json', report=document(errors=3))
    assert code == 0
    assert out == 'type errors: 3 measured, 3 recorded: within baseline\n'


def test_zero_errors_pass_against_the_working_directory_baseline(tmp_path, monkeypatch):
    baseline(tmp_path / 'pyright-baseline.json', 3)
    monkeypatch.chdir(tmp_path)
    code, out = invoke(report=document(errors=0))
    assert code == 0
    assert '3 recorded' in out


def test_error_count_over_baseline_fails(tmp_path):
    baseline(tmp_path / 'baseline.json', 3)
    code, out = invoke('--baseline', tmp_path / 'baseline.json', report=document(errors=4))
    assert code == 1
    assert out == 'type errors: 4 measured, 3 recorded: over baseline\n'


def test_counts_fall_freely_below_the_baseline(tmp_path):
    baseline(tmp_path / 'baseline.json', 3)
    code, out = invoke('--baseline', tmp_path / 'baseline.json', report=document(errors=1))
    assert code == 0
    assert '1 measured' in out


def test_missing_general_diagnostics_key_counts_zero_errors(tmp_path):
    baseline(tmp_path / 'baseline.json', 0)
    code, out = invoke('--baseline', tmp_path / 'baseline.json',
                       report={'summary': {'filesAnalyzed': 1}})
    assert code == 0
    assert '0 measured' in out


def test_warnings_and_information_are_not_counted(tmp_path):
    baseline(tmp_path / 'baseline.json', 1)
    code, out = invoke('--baseline', tmp_path / 'baseline.json',
                       report=document(errors=1, warnings=2, informations=3))
    assert code == 0
    assert '1 measured' in out


def test_broken_reports_fail_with_the_reason_and_no_verdict(tmp_path):
    baseline(tmp_path / 'baseline.json', 2)
    for text, reason in (('', 'Expecting value'), ('{not json', 'Expecting property name'),
                         ('[1, 2, 3]', 'the report is not a JSON object'),
                         ('{"generalDiagnostics": "everything"}',
                          '"generalDiagnostics" is not a list'),
                         ('{"generalDiagnostics": ["entry"]}',
                          '"generalDiagnostics" carries a non-object entry')):
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code, out = invoke('--baseline', tmp_path / 'baseline.json', stdin_text=text)
        assert code == 2, text
        assert out == '', 'a broken gate must not print a verdict'
        assert error.getvalue().startswith('type_ratchet: ') and reason in error.getvalue()


def test_baseline_count_must_be_a_non_negative_integer(tmp_path):
    path = tmp_path / 'baseline.json'
    for bad in ('"three"', '-1', 'null', 'true', 'false', '1.5'):
        path.write_text(json.dumps({'error_count': json.loads(bad)}), encoding='utf-8')
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code, out = invoke('--baseline', path, report=document(errors=0))
        assert code == 2, f'error_count={bad} must be refused'
        assert out == ''
        assert f'{path}: "error_count" must be a non-negative integer' in error.getvalue()


def test_malformed_baselines_name_the_file(tmp_path):
    path = tmp_path / 'baseline.json'
    for content, reason in (('{bad', f'{path} is not valid JSON: '),
                            ('[]', f'{path} must be a JSON object with "error_count"'),
                            ('["error_count"]', f'{path} must be a JSON object with "error_count"'),
                            ('"error_count"', f'{path} must be a JSON object with "error_count"'),
                            ('{"other": 1}', f'{path} must be a JSON object with "error_count"')):
        path.write_text(content, encoding='utf-8')
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code, out = invoke('--baseline', path, report=document())
        assert code == 2 and out == ''
        assert reason in error.getvalue()
    with contextlib.redirect_stderr(io.StringIO()) as error:
        code, out = invoke('--baseline', tmp_path / 'absent.json', report=document())
    assert code == 2 and out == ''
    assert 'absent.json' in error.getvalue()


def test_main_entry_point_maps_the_verdict_to_exit_status(tmp_path):
    baseline(tmp_path / 'baseline.json', 1)
    report = tmp_path / 'report.json'
    for errors, status in ((0, 0), (2, 1)):
        report.write_text(json.dumps(document(errors=errors)), encoding='utf-8')
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(report), '--baseline', str(tmp_path / 'baseline.json')],
            capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == status, (result.stdout, result.stderr)
        assert f'{errors} measured' in result.stdout
    report.write_text('{bad', encoding='utf-8')
    result = subprocess.run([sys.executable, str(SCRIPT), str(report), '--baseline',
                             str(tmp_path / 'baseline.json')],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 2 and result.stdout == ''


def test_local_use_reads_the_working_directory_baseline_not_the_script_s(tmp_path):
    # A decoy baseline beside the script would fail the report; the working
    # directory's passes it.
    shipped = tmp_path / 'action'
    shipped.mkdir()
    shutil.copyfile(SCRIPT, shipped / 'type_ratchet.py')
    baseline(shipped / 'pyright-baseline.json', 0)
    consumer = tmp_path / 'consumer'
    consumer.mkdir()
    baseline(consumer / 'pyright-baseline.json', 5)
    result = subprocess.run([sys.executable, str(shipped / 'type_ratchet.py')],
                            input=json.dumps(document(errors=3)), cwd=consumer,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout == 'type errors: 3 measured, 5 recorded: within baseline\n'
    result = subprocess.run([sys.executable, str(shipped / 'type_ratchet.py'), '--tighten'],
                            input=json.dumps(document(errors=3)), cwd=consumer,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads((consumer / 'pyright-baseline.json').read_text()) == {'error_count': 3}
    assert json.loads((shipped / 'pyright-baseline.json').read_text()) == {'error_count': 0}


def test_tighten_cli_writes_strictly_lower_count(tmp_path):
    path = tmp_path / 'baseline.json'
    baseline(path, 3)
    if sys.platform != 'win32':
        path.chmod(0o640)
    report = tmp_path / 'report.json'
    report.write_text(json.dumps(document(errors=1)), encoding='utf-8')
    result = subprocess.run([sys.executable, str(SCRIPT), '--tighten',
                             '--baseline', str(path), str(report)],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert path.read_bytes() == b'{\n  "error_count": 1\n}\n'
    if sys.platform != 'win32':
        assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(item.name for item in tmp_path.iterdir()) == ['baseline.json', 'report.json']


def test_tighten_writes_lf_where_text_mode_writes_crlf(tmp_path, monkeypatch):
    # Windows text mode turns each '\n' into '\r\n'; force that translation here.
    real = Path.open

    def windows_open(self, mode='r', buffering=-1, encoding=None, errors=None, newline=None):
        text_default = 'b' not in mode and newline is None
        return real(self, mode, buffering, encoding, errors, '\r\n' if text_default else newline)
    monkeypatch.setattr(Path, 'open', windows_open)
    path = tmp_path / 'baseline.json'
    baseline(path, 3)
    code, _ = invoke('--tighten', '--baseline', path, report=document(errors=1))
    assert code == 0
    assert path.read_bytes() == b'{\n  "error_count": 1\n}\n'


def test_an_interrupted_tighten_leaves_the_baseline_intact(tmp_path, monkeypatch):
    path = tmp_path / 'baseline.json'
    baseline(path, 3)
    before = path.read_bytes()

    def interrupted(self, target):
        raise OSError('interrupted before the replace')
    monkeypatch.setattr(Path, 'replace', interrupted)
    with contextlib.redirect_stderr(io.StringIO()) as error:
        code, _ = invoke('--tighten', '--baseline', path, report=document(errors=1))
    assert code == 2 and 'interrupted' in error.getvalue()
    assert path.read_bytes() == before
    assert [item.name for item in tmp_path.iterdir()] == ['baseline.json']


def test_tighten_equal_higher_and_zero_preserve_the_successful_write(tmp_path):
    path = tmp_path / 'baseline.json'
    baseline(path, 4)
    code, _ = invoke('--tighten', '--baseline', path, report=document(errors=2))
    assert code == 0
    assert json.loads(path.read_text()) == {'error_count': 2}
    before = path.read_bytes()
    for count in (2, 3, 5):
        code, _ = invoke('--tighten', '--baseline', path, report=document(errors=count))
        assert code == 3, count
        assert path.read_bytes() == before
    code, _ = invoke('--tighten', '--baseline', path,
                     report=document(warnings=2, informations=1))
    assert code == 0
    assert json.loads(path.read_text()) == {'error_count': 0}
    before = path.read_bytes()
    code, _ = invoke('--tighten', '--baseline', path, report=document())
    assert code == 3 and path.read_bytes() == before


def test_tighten_refuses_malformed_or_incomplete_reports_without_writes(tmp_path):
    path = tmp_path / 'baseline.json'
    baseline(path, 4)
    code, _ = invoke('--tighten', '--baseline', path, report=document(errors=2))
    assert code == 0
    before = path.read_bytes()
    incomplete = 'tightening requires diagnostics and a summary'
    mismatched = 'summary errorCount must match the measured error count'
    severity = 'tightening requires a valid severity on every diagnostic'
    cases = [([], 'the report is not a JSON object'), ({}, incomplete),
             ({'summary': {'errorCount': 0}}, incomplete),
             ({'generalDiagnostics': []}, incomplete),
             ({'generalDiagnostics': [], 'summary': []}, incomplete),
             ({'generalDiagnostics': ['entry'], 'summary': {'errorCount': 0}},
              '"generalDiagnostics" carries a non-object entry'),
             ({'generalDiagnostics': 'bad', 'summary': {'errorCount': 0}},
              '"generalDiagnostics" is not a list')]
    for bad_count in (True, -1, '0', None, 1):
        cases.append(({'generalDiagnostics': [], 'summary': {'errorCount': bad_count}}, mismatched))
    # Equal to one measured error, yet not an integer.
    for bad_count in (True, 1.0):
        cases.append(({'generalDiagnostics': [{'severity': 'error'}], 'summary': {'errorCount': bad_count}},
                      mismatched))
    for value in (None, 'fatal'):
        cases.append(({'generalDiagnostics': [{'severity': value}],
                       'summary': {'errorCount': 0}}, severity))
    for report, reason in cases:
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code, _ = invoke('--tighten', '--baseline', path, report=report)
        assert code == 2 and reason in error.getvalue(), report
        assert path.read_bytes() == before
    with contextlib.redirect_stderr(io.StringIO()) as error:
        code, _ = invoke('--tighten', '--baseline', path, stdin_text='{bad')
    assert code == 2 and error.getvalue()
    assert path.read_bytes() == before


def test_tighten_refuses_malformed_baseline_without_writing(tmp_path):
    path = tmp_path / 'baseline.json'
    for content in ('{bad', '[]', '{}', '{"other":1}', '{"error_count":true}',
                    '{"error_count":-1}', '{"error_count":"2"}', '{"error_count":null}',
                    '{"error_count":1.5}'):
        path.write_text(content, encoding='utf-8')
        before = path.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code, _ = invoke('--tighten', '--baseline', path, report=document())
        assert code == 2 and str(path) in error.getvalue()
        assert path.read_bytes() == before
    absent = tmp_path / 'absent.json'
    with contextlib.redirect_stderr(io.StringIO()) as error:
        code, _ = invoke('--tighten', '--baseline', absent, report=document())
    assert code == 2 and 'absent.json' in error.getvalue() and not absent.exists()
