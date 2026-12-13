"""Storage configuration widget; disk maintenance runs outside the GUI thread."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields

from PySide6.QtCore import QTimer, QSignalBlocker, Qt
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QFormLayout, QLabel, QSpinBox,
                              QCheckBox, QPushButton, QMessageBox, QGroupBox, QHBoxLayout, QGridLayout,
                              QSizePolicy)

from utils.storage_manager import (StoragePolicy, load_policy, save_policy,
                                   prune_waveforms, prune_diagnostics, waveform_usage, MIB,
                                   CleanupResult)
from utils.translations import get_idioma

_TEXT = {
    'pt': ['Armazenamento e cache', 'Retenção dos logs (dias)', 'Limite dos logs (MiB)',
           'Waveforms sem uso (dias)', 'Limite das waveforms (MiB)', 'Retenção dos dumps (dias)',
           'Limite dos dumps (MiB)', 'Temporários órfãos (horas)', 'Verificar cache ao iniciar',
           '0 = sem limite para logs e cache. Apenas o dump mais recente é mantido após a consolidação.',
           'Limpar cache de waveforms', 'Limpar dumps', 'Limpar tudo', 'Restaurar padrões de armazenamento',
           'Cache de waveforms: {size:.2f} MiB', 'Limpar os dados selecionados? Áudios, projetos e configurações serão preservados. Arquivos em uso podem permanecer.',
           'Manutenção em andamento…', 'Removidos: {count} arquivos; liberados: {size:.2f} MiB; ignorados/em uso: {skipped}.',
           'Não foi possível concluir: {error}', 'Atualizar espaço ocupado', 'Limpar logs', 'Logs', 'Cache de waveforms', 'Diagnóstico de falhas', 'Manutenção', 'Fechar', 'Máximo: 1 dump concluído.'],
    'en': ['Storage and cache', 'Log retention (days)', 'Log limit (MiB)', 'Unused waveforms (days)',
           'Waveform limit (MiB)', 'Dump retention (days)', 'Dump limit (MiB)', 'Orphan temporary files (hours)',
           'Check cache on startup', '0 = unlimited for logs and cache. Only the latest dump is kept after consolidation.',
           'Clear waveform cache', 'Clear dumps', 'Clear everything', 'Restore storage defaults',
           'Waveform cache: {size:.2f} MiB', 'Clear selected data? Audio, projects and settings are preserved. Files in use may remain.',
           'Maintenance in progress…', 'Removed: {count} files; freed: {size:.2f} MiB; skipped/in use: {skipped}.',
           'Could not complete: {error}', 'Refresh disk usage', 'Clear logs', 'Logs', 'Waveform cache', 'Crash diagnostics', 'Maintenance', 'Close', 'Maximum: 1 completed dump.'],
    'es': ['Almacenamiento y caché', 'Retención de registros (días)', 'Límite de registros (MiB)',
           'Ondas sin uso (días)', 'Límite de ondas (MiB)', 'Retención de volcados (días)',
           'Límite de volcados (MiB)', 'Temporales huérfanos (horas)', 'Verificar caché al iniciar',
           '0 = sin límite para registros y caché. Solo se conserva el último volcado después de la consolidación.',
           'Limpiar caché de ondas', 'Limpiar volcados', 'Limpiar todo', 'Restaurar valores de almacenamiento',
           'Caché de ondas: {size:.2f} MiB', '¿Limpiar los datos seleccionados? Se conservan audios, proyectos y ajustes. Los archivos en uso pueden permanecer.',
           'Mantenimiento en curso…', 'Eliminados: {count} archivos; liberados: {size:.2f} MiB; omitidos/en uso: {skipped}.',
           'No se pudo completar: {error}', 'Actualizar espacio ocupado', 'Limpiar registros', 'Registros', 'Caché de ondas', 'Diagnóstico de fallos', 'Mantenimiento', 'Cerrar', 'Máximo: 1 volcado completado.'],
}


def storage_text(index):
    return _TEXT.get(get_idioma(), _TEXT['pt'])[index]


class StorageSettings(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.controller = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='storage')
        self.future = None
        self.usage_bytes = None
        self.manual = False
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._poll)
        self.periodic = QTimer(self)
        self.periodic.setInterval(60 * 60 * 1000)
        self.periodic.timeout.connect(lambda: self.run('auto'))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        groups_grid = QGridLayout()
        groups_grid.setContentsMargins(0, 0, 0, 0)
        groups_grid.setHorizontalSpacing(8)
        groups_grid.setVerticalSpacing(8)
        self.groups = []
        group_layouts = []
        forms = []
        for slot, index in enumerate(range(21, 25)):
            group = QGroupBox(self)
            group.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(8, 8, 8, 8)
            group_layout.setSpacing(4)
            form = QFormLayout()
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
            form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            form.setFormAlignment(Qt.AlignmentFlag.AlignTop)
            form.setHorizontalSpacing(8)
            form.setVerticalSpacing(4)
            group_layout.addLayout(form)
            groups_grid.addWidget(group, slot // 2, slot % 2)
            self.groups.append((group, index))
            group_layouts.append(group_layout)
            forms.append(form)
        layout.addLayout(groups_grid)
        self.controls = {}
        self.labels = []
        for i, field in enumerate(fields(StoragePolicy)):
            form = forms[min(i // 2, 3)]
            if field.name in ('dump_days', 'dump_mib'):
                # Campos antigos permanecem no schema QSettings para compatibilidade.
                continue
            if field.name == 'startup':
                self.startup = QCheckBox()
                self.controls[field.name] = self.startup
                form.addRow(self.startup)
                self.startup.toggled.connect(self._save)
            else:
                label = QLabel()
                label.setWordWrap(False)
                control = QSpinBox()
                control.setRange(0, 1048576 if field.name.endswith("_mib") else 36500)
                control.setKeyboardTracking(False)
                control.setMaximumWidth(110)
                control.setMinimumHeight(28)
                label.setBuddy(control)
                self.controls[field.name] = control
                self.labels.append((label, i + 1))
                form.addRow(label, control)
                control.valueChanged.connect(self._save)
        self.dump_limit = QLabel(); self.dump_limit.setWordWrap(True)
        group_layouts[2].addWidget(self.dump_limit)
        self.hint = QLabel(); self.hint.setWordWrap(True)
        self.hint.setContentsMargins(2, 0, 2, 0)
        layout.addWidget(self.hint)
        self.usage = QLabel(); self.usage.setWordWrap(True)
        group_layouts[1].addWidget(self.usage)
        self.buttons = {}
        footer = QHBoxLayout()
        for mode, index in [('waveforms', 10), ('dumps', 11), ('logs', 20), ('all', 12), ('usage', 19), ('reset', 13)]:
            button = QPushButton()
            button.setMinimumHeight(28)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda checked=False, m=mode: self.request(m))
            self.buttons[mode] = (button, index)
            if mode in ('all', 'reset'):
                if mode == 'all':
                    button.setObjectName('settingsRestore')
                footer.addWidget(button)
            else:
                group_layouts[{'logs': 0, 'waveforms': 1, 'usage': 1, 'dumps': 2}[mode]].addWidget(
                    button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(footer)
        self.status = QLabel(); self.status.setWordWrap(True)
        self.status.setContentsMargins(2, 0, 2, 0)
        layout.addWidget(self.status)
        self._load(load_policy())
        self.retranslate()
        self.destroyed.connect(lambda *_: self.executor.shutdown(wait=False, cancel_futures=True))

    def _load(self, policy):
        for name, control in self.controls.items():
            with QSignalBlocker(control):
                if name == 'startup':
                    control.setChecked(policy.startup)
                else:
                    control.setValue(getattr(policy, name))

    def _save(self, *_):
        values = {name: control.isChecked() if name == 'startup' else control.value()
                  for name, control in self.controls.items()}
        save_policy(StoragePolicy(**values))

    def start(self):
        if not self.periodic.isActive():
            self.periodic.start()
            self.run('auto' if load_policy().startup else 'startup_without_cache')

    def retranslate(self):
        for group, i in self.groups:
            group.setTitle(storage_text(i))
        for label, i in self.labels:
            label.setText(storage_text(i))
        self.startup.setText(storage_text(8))
        self.hint.setText(storage_text(9))
        self.dump_limit.setText(storage_text(26))
        for button, i in self.buttons.values():
            button.setText(storage_text(i))
        self._update_usage()

    def _update_usage(self):
        self.usage.setText('…' if self.usage_bytes is None else storage_text(14).format(size=self.usage_bytes / MIB))

    def request(self, mode):
        if self.future is not None:
            return
        if mode == 'reset':
            self._load(StoragePolicy()); self._save(); return
        if mode != 'usage':
            if QMessageBox.question(self, storage_text(0), storage_text(15),
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        self.run(mode)

    def run(self, mode):
        if self.future is not None:
            return
        self.manual = mode in ('waveforms', 'dumps', 'logs', 'all')
        log_error = ''
        log_result = CleanupResult()
        if mode in ('logs', 'all') and self.controller is not None:
            try:
                path = self.controller._synclog_path
                size = path.stat().st_size if path.is_file() else 0
                self.controller.limpar_logs()
                log_result.freed = size
                log_result.removed = int(size > 0)
                from utils.crash_journal import clear_journal
                clear_journal()
            except OSError as error:
                log_error = str(error)
        policy = load_policy()
        def job():
            result = log_result
            if mode in ('auto', 'waveforms', 'all'):
                result.merge(prune_waveforms(policy=policy, clear=mode != 'auto'))
            if mode in ('auto', 'startup_without_cache', 'dumps', 'all', 'logs'):
                result.merge(prune_diagnostics(policy=policy, clear=mode in ('dumps', 'all'),
                                                 all_data=mode in ('all', 'logs'),
                                                 categories=("dumps",) if mode == "dumps" else
                                                 ("reports",) if mode == "logs" else
                                                 ("dumps", "reports", "temporary")))
            return result, waveform_usage(), log_error
        self.future = self.executor.submit(job)
        for button, _ in self.buttons.values():
            button.setEnabled(False)
        self.status.setText(storage_text(16))
        self.timer.start()

    def _poll(self):
        if self.future is None or not self.future.done():
            return
        self.timer.stop()
        future, self.future = self.future, None
        try:
            result, self.usage_bytes, error = future.result()
            self._update_usage()
            self.status.setText(storage_text(17).format(count=result.removed, size=result.freed / MIB,
                                                         skipped=result.skipped) if self.manual else '')
            if error:
                self.status.setText(self.status.text() + '\n' + storage_text(18).format(error=error))
        except Exception as error:
            self.status.setText(storage_text(18).format(error=error))
        finally:
            for button, _ in self.buttons.values():
                button.setEnabled(True)
