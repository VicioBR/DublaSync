"""Run each unittest module in a fresh process; preserve every failure/crash."""

from pathlib import Path
import argparse
import subprocess
import sys
import time

if __package__:
    from .run_tests_with_progress import ProgressLine, monitor_suite
else:
    from run_tests_with_progress import ProgressLine, monitor_suite

ROOT = Path(__file__).resolve().parents[1]


def run_modules(root, python, *, timeout=900, report=None):
    def emit(message):
        if report is None:
            print(message, flush=True)
        if report is not None:
            with Path(report).open('a', encoding='utf-8') as stream:
                stream.write(message + '\n')

    modules = sorted((root / 'tests').glob('test_*.py'))
    if not modules:
        emit('ERRO: nenhum modulo de teste encontrado.')
        if report is not None:
            print("ERRO: nenhum modulo de teste encontrado.", flush=True)
        return 2
    display = ProgressLine() if report is not None else None
    started = time.monotonic()
    outcomes = []

    def refresh(_state=None, *, final=False):
        if display is not None:
            display.render(dict(total=len(modules), done=len(outcomes)),
                           time.monotonic() - started, final=final)

    for index, module in enumerate(modules, 1):
        emit(f'\n=== MODULO {index}/{len(modules)}: {module.name} ===')
        command = [str(python), '-X', 'utf8', '-X', 'faulthandler', '-u', '-m',
                   'unittest', 'discover', '-s', 'tests', '-p', module.name, '-v']
        try:
            if report is None:
                result = subprocess.run(command, cwd=root, timeout=timeout, check=False)
                code = result.returncode
            else:
                code = monitor_suite(root, python, report, pattern=module.name, timeout=timeout,
                                     on_progress=refresh)
                if code == 130:
                    refresh(final=True)
                    emit('Validacao isolada interrompida pelo usuario.')
                    return 130
            status = (f'TIMEOUT ({timeout}s)' if report is not None and code == 124
                      else f'{code} (0x{code & 0xffffffff:08X})' if code else '0')
        except subprocess.TimeoutExpired:
            code, status = 1, f'TIMEOUT ({timeout}s)'
        except OSError as error:
            code, status = 1, f'ERRO AO INICIAR: {error}'
        outcomes.append((module.name, code, status))
        emit(f'FIM MODULO: {module.name}: {status}')
        emit(f'Modulos concluidos: {index}/{len(modules)} ({100*index/len(modules):.2f}%); faltam {len(modules)-index}.')
    refresh(final=True)
    emit('\n=== RESUMO DOS MODULOS ISOLADOS ===')
    for name, code, status in outcomes:
        emit(f'{name}: {"OK" if code == 0 else "FALHA/INCOMPLETO"} [{status}]')
    failed = sum(code != 0 for _, code, _ in outcomes)
    emit(f'Modulos: {len(outcomes)}; aprovados: {len(outcomes)-failed}; falhas/incompletos: {failed}')
    emit('Consulte os resumos unittest de cada modulo para contagens e skips.')
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--timeout', type=int, default=900, help='limite por modulo em segundos')
    parser.add_argument('--report', type=Path, help='relatorio completo com progresso na tela')
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('--timeout deve ser positivo')
    if sys.prefix == sys.base_prefix:
        print('ERRO: execute com o Python do venv do projeto.', flush=True)
        return 2
    return run_modules(ROOT, sys.executable, timeout=args.timeout, report=args.report)


if __name__ == '__main__':
    sys.exit(main())
