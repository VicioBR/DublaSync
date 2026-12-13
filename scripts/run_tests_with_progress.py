"""Monitor unittest in a separate process, keeping the complete report and live progress."""
from __future__ import annotations

import argparse
import faulthandler
import json
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import unittest


class ProgressState:
    """Publish complete snapshots; a partial last line is ignored by the monitor."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = dict(phase='Descobrindo testes', total=None, done=0, passed=0,
                         failed=0, errors=0, skipped=0, other=0, fixture_issues=0,
                         current='', since=time.monotonic())
        self.publish()

    def publish(self, **changes):
        self.data.update(changes)
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(self.data, ensure_ascii=True) + '\n')


class ProgressResult(unittest.TextTestResult):
    """Count completed test methods once, including methods with failed subtests."""

    def __init__(self, stream, descriptions, verbosity, state):
        super().__init__(stream, descriptions, verbosity)
        self.state = state
        self.active = None
        self.outcome = 'passed'
        self.reported_success = False

    def startTest(self, test):
        super().startTest(test)
        self.active, self.outcome = test, 'passed'
        self.reported_success = False
        self.state.publish(phase='Executando', current=test.id(), since=time.monotonic())

    def _mark(self, outcome):
        # Errors outrank failures, which outrank skips/expected failures.
        rank = {'passed': 0, 'other': 1, 'skipped': 2, 'failed': 3, 'errors': 4}
        if self.active is None:
            self.state.publish(fixture_issues=self.state.data['fixture_issues'] + 1)
        elif rank[outcome] > rank[self.outcome]:
            self.outcome = outcome

    def addError(self, test, err):
        super().addError(test, err)
        self._mark('errors')

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._mark('failed')

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._mark('skipped')

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._mark('other')

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._mark('failed')

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._mark('failed' if issubclass(err[0], test.failureException) else 'errors')

    def stopTest(self, test):
        super().stopTest(test)
        # unittest calls stopTest even on KeyboardInterrupt; an interrupted
        # test must not be counted as a pass unless it reported success.
        outcome = self.outcome
        if outcome == 'passed' and not self.reported_success:
            self.state.publish(phase='Teste interrompido', current=test.id())
            self.active = None
            return
        self.state.publish(done=self.state.data['done'] + 1,
                           **{outcome: self.state.data[outcome] + 1},
                           phase='Entre testes / finalizacao', current='', since=time.monotonic())
        self.active = None
        self.reported_success = False

    def addSuccess(self, test):
        super().addSuccess(test)
        self.reported_success = True


def diagnostic_watch(state, stopped, *, warning_after=60):
    """Dump Python stacks for long operations without replacing app watchdogs."""
    last_dump = None
    diagnostic_stream = sys.__stderr__
    while not stopped.wait(1):
        snapshot = state.data.copy()
        since = snapshot['since']
        if time.monotonic() - since >= warning_after and last_dump != since:
            last_dump = since
            print(f"\n[DIAGNOSTICO] Operacao acima de {warning_after}s: "
                  f"{snapshot['current'] or snapshot['phase']} (nao comprova travamento)",
                  file=diagnostic_stream, flush=True)
            faulthandler.dump_traceback(file=diagnostic_stream, all_threads=True)


def run_child(status, pattern):
    state = ProgressState(status)
    stopped = threading.Event()
    watcher = threading.Thread(target=diagnostic_watch, args=(state, stopped), daemon=True)
    watcher.start()
    try:
        sys.path.insert(0, str(Path.cwd()))
        suite = unittest.defaultTestLoader.discover('tests', pattern=pattern)
        total = suite.countTestCases()
        state.publish(total=total, phase='Preparando suite', since=time.monotonic())
        runner = unittest.TextTestRunner(verbosity=2, resultclass=lambda *args: ProgressResult(*args, state))
        result = runner.run(suite)
        state.publish(phase='Suite encerrada', current='', since=time.monotonic())
        if not total:
            print('ERRO: nenhum teste descoberto.', file=sys.stderr)
            return 2
        return int(not result.wasSuccessful())
    except KeyboardInterrupt:
        print('\n[INTERROMPIDO] Validacao cancelada pelo usuario.', file=sys.stderr, flush=True)
        return 130
    finally:
        stopped.set()
        watcher.join(timeout=1)


def read_status(path, previous):
    try:
        with Path(path).open(encoding='utf-8') as stream:
            lines = stream.readlines()
        for line in reversed(lines):
            if line.endswith('\n'):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
    except (OSError, UnicodeError):
        pass
    return previous


def duration(seconds):
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}'


def format_progress(state, elapsed, width=79):
    """One compact line; percent represents completed tests, not elapsed time."""
    total, done = state.get('total'), state.get('done', 0)
    percent = min(100, max(0, 100 * done / total)) if total else None
    eta = duration(elapsed / done * max(0, total - done)) if total and done else '--:--:--'
    timing = f'Tempo: {duration(elapsed)} | Falta (est.): {eta}'
    if width < 52:
        timing = f'{duration(elapsed)} / ~{eta}'
    bar_width = max(8, min(30, width - len(timing) - 3))
    filled = int(bar_width * percent / 100) if percent is not None else 0
    bar = '#' * filled + '-' * (bar_width - filled)
    label = f' {percent:.2f}% ' if percent is not None else ' --% '
    offset = (bar_width - len(label)) // 2
    bar = bar[:offset] + label + bar[offset + len(label):]
    return f'[{bar}] {timing}'


class ProgressLine:
    """Overwrite a single console row; redirected output gets only the final row."""

    def __init__(self, stream=None):
        self.stream = sys.stdout if stream is None else stream
        self.live = self.stream.isatty()
        self.previous_width = 0

    def render(self, state, elapsed, *, final=False):
        if not self.live and not final:
            return
        width = max(20, shutil.get_terminal_size((80, 24)).columns - 1)
        line = format_progress(state, elapsed, width)
        # Leave the final terminal column unused to prevent automatic wrapping.
        if len(line) > width:
            line = line[:width]
        if self.live:
            self.stream.write('\r' + line.ljust(min(width, max(len(line), self.previous_width))))
            self.previous_width = len(line)
            if final:
                self.stream.write('\n')
        else:
            self.stream.write(line + '\n')
        self.stream.flush()


def monitor_suite(root, python, report, *, pattern='test*.py', timeout=None, interval=1, on_progress=None):
    """Keep monitoring even if the test process cannot run Python callbacks."""
    root, report = Path(root), Path(report).resolve()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='dublasync-tests-') as folder:
        status = Path(folder) / 'progress.jsonl'
        command = [str(python), '-X', 'utf8', '-X', 'faulthandler', '-u',
                   str(Path(__file__).resolve()), '--child', str(status), '--pattern', pattern]
        with report.open('ab', buffering=0) as log:
            try:
                child = subprocess.Popen(command, cwd=root, stdout=log, stderr=subprocess.STDOUT)
            except OSError as error:
                message = f'ERRO AO INICIAR TESTES: {error}'
                log.write((message + '\n').encode('utf-8'))
                if on_progress is None:
                    print(message, flush=True)
                return 2
            state = dict(phase='Iniciando processo', since=started)
            display = ProgressLine() if on_progress is None else None

            def update(*, final=False):
                if display is not None:
                    display.render(state, time.monotonic() - started, final=final)
                else:
                    on_progress(state)

            def finish(code, message):
                update(final=True)
                details = (f'\n[MONITOR] {message} Codigo: {code}. '
                           f'Ultima operacao: {state.get("current") or state.get("phase")}. '
                           f'Concluidos: {state.get("done", 0)}/{state.get("total")}; '
                           f'OK {state.get("passed", 0)} | Falhas {state.get("failed", 0)} | '
                           f'Erros {state.get("errors", 0)} | Skips {state.get("skipped", 0)} | '
                           f'Outros {state.get("other", 0)} | Fixtures {state.get("fixture_issues", 0)}.\n')
                log.write(details.encode('utf-8'))
                if state.get('total') is not None and state.get('done', 0) < state['total']:
                    log.write(b'ATENCAO: nem todos os testes descobertos foram executados.\n')
                return code

            try:
                while True:
                    state = read_status(status, state)
                    now = time.monotonic()
                    code = child.poll()
                    if code is not None:
                        state = read_status(status, state)
                        if code & 0xffffffff == 0xc000013a or code == -2:
                            code = 130
                        return finish(code, 'Processo encerrado.')
                    if timeout is not None and now-started >= timeout:
                        child.kill()
                        child.wait()
                        state = read_status(status, state)
                        return finish(124, f'TIMEOUT ({timeout}s). Relatorio parcial preservado.')
                    update()
                    time.sleep(interval)
            except KeyboardInterrupt:
                # Both processes may receive Ctrl+C on Windows. Preserve the log.
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                state = read_status(status, state)
                return finish(130, '[INTERROMPIDO] Monitor cancelado pelo usuario.')
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--child', type=Path)
    parser.add_argument('--pattern', default='test*.py')
    args = parser.parse_args()
    if sys.prefix == sys.base_prefix:
        parser.error('execute com o Python do venv do projeto')
    if args.child:
        return run_child(args.child, args.pattern)
    if not args.report:
        parser.error('--report obrigatorio')
    return monitor_suite(Path(__file__).resolve().parents[1], sys.executable,
                         args.report, pattern=args.pattern)


if __name__ == '__main__':
    sys.exit(main())
