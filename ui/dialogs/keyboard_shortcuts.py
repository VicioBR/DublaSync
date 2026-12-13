"""Editor de atalhos, sem alterar preferências até aplicar/confirmar."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QHBoxLayout,
    QHeaderView, QKeySequenceEdit, QLabel, QLineEdit, QMessageBox, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout)
from utils.shortcut_manager import (COMMANDS, PORTABLE, preferences, defaults, conflicts,
    event_shortcut_candidates, normalize)
from utils.translations import tr


def shortcut_text(pt, en, es):
    from utils.translations import get_idioma
    return {'pt':pt, 'en':en, 'es':es}.get(get_idioma(), en)


_GROUP_KEYS = {'Reprodução / Playback': 'shortcut_group_playback', 'Waveforms': 'shortcut_group_waveforms', 'Áudio / Audio': 'shortcut_group_audio', 'Checkpoints': 'shortcut_group_checkpoints', 'Análise segmentada / Segmented analysis': 'shortcut_group_segmented', 'Projeto / Project': 'shortcut_group_project'}



def conflict_message(key, ident, other, *, target=None):
    """Exibe o proprietário da combinação usando o nome visível da função."""
    if other == 'invalid':
        return shortcut_text('Combinação inválida: ', 'Invalid shortcut: ', 'Atajo no válido: ') + key
    owner = other if target != other else ident
    if owner in COMMANDS:
        label = tr("shortcut_command_" + owner)
        return shortcut_text('A tecla {key} já está atribuída à função {label}.',
                             'The shortcut {key} is already assigned to {label}.',
                             'El atajo {key} ya está asignado a {label}.').format(key=key, label=label)
    return shortcut_text('Combinação reservada: ', 'Reserved shortcut: ', 'Atajo reservado: ') + key + ' (SmartSync)'


class ShortcutCapture(QKeySequenceEdit):
    """Mantém a captura nativa e alinha combinações divergentes ao despacho."""
    def keyPressEvent(self, event):
        previous = self.keySequence().toString(PORTABLE)
        super().keyPressEvent(event)
        recorded = self.keySequence().toString(PORTABLE)
        if (not recorded or recorded == previous or event.isAutoRepeat()
                or event.keyCombination() in self.finishingKeyCombinations() or event.key() in (
                Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt,
                Qt.Key.Key_Meta, Qt.Key.Key_AltGr, Qt.Key.Key_unknown)):
            return
        candidates = event_shortcut_candidates(event)
        if candidates and recorded not in candidates and normalize(candidates[0]):
            self.setKeySequence(QKeySequence.fromString(candidates[0], PORTABLE))


class KeyboardShortcutsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(shortcut_text('Atalhos de teclado','Keyboard shortcuts','Atajos de teclado'))
        self.resize(850, 550)
        self.prefs = preferences()
        self.draft = {k:list(v) for k,v in self.prefs.mapping.items()}
        self.ids = list(COMMANDS)
        layout = QVBoxLayout(self)
        self.search = QLineEdit(self)
        self.search.setPlaceholderText(shortcut_text('Pesquisar função ou tecla…','Search command or key…','Buscar comando o tecla…'))
        self.category = QComboBox(self)
        self.category.addItem(shortcut_text('Todas as categorias','All categories','Todas las categorías'), '')
        for group in dict.fromkeys(c[0] for c in COMMANDS.values()):
            self.category.addItem(tr(_GROUP_KEYS[group]), group)
        filters = QHBoxLayout(); filters.addWidget(self.search,1); filters.addWidget(self.category)
        layout.addLayout(filters)
        self.table = QTableWidget(self)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels([shortcut_text('Função','Command','Función'), shortcut_text('Contexto','Context','Contexto'), shortcut_text('Atual','Current','Actual'), shortcut_text('Padrão','Default','Predeterminado')])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3,QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table)
        row = QHBoxLayout()
        self.capture = ShortcutCapture(self)
        self.capture.setMaximumSequenceLength(1)
        row.addWidget(self.capture,1)
        for pt,en,es,callback in [
            ('Alterar','Replace','Cambiar',lambda:self._change(False)),
            ('Adicionar alternativo','Add alternative','Añadir alternativo',lambda:self._change(True)),
            ('Remover todos','Clear shortcuts','Quitar atajos',self._clear),
            ('Restaurar','Restore','Restaurar',self._restore),
            ('Restaurar padrões','Restore defaults','Restaurar valores',self._restore_all)]:
            button=QPushButton(shortcut_text(pt,en,es),self); button.clicked.connect(callback); row.addWidget(button)
        layout.addLayout(row)
        self.status=QLabel(self); self.status.setWordWrap(True); layout.addWidget(self.status)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Apply|QDialogButtonBox.StandardButton.Cancel,self)
        buttons.accepted.connect(self._accept); buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self._apply)
        layout.addWidget(buttons)
        self.search.textChanged.connect(self.refresh)
        self.category.currentIndexChanged.connect(self.refresh)
        self.refresh()
    def selected(self):
        item=self.table.item(self.table.currentRow(),0)
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None
    def refresh(self,*_):
        selected=self.selected()
        term=self.search.text().casefold(); group=self.category.currentData()
        self.table.setRowCount(0)
        for ident in self.ids:
            category,_,_,default,scope,_=COMMANDS[ident]
            label=tr("shortcut_command_" + ident)
            category_label=tr(_GROUP_KEYS[category])
            scope_label=tr("shortcut_scope_" + scope)
            current=' / '.join(self.draft[ident]); standard=' / '.join(default)
            # Pesquisar somente o idioma exibido; 'Undo' não deve encontrar
            # 'segundo' nos nomes portugueses ocultos de outras funções.
            if (group and group != category) or term not in f'{label} {current} {standard} {category_label} {scope_label}'.casefold():
                continue
            r=self.table.rowCount(); self.table.insertRow(r)
            for c,value in enumerate((label,scope_label,current,standard)):
                item=QTableWidgetItem(value); self.table.setItem(r,c,item)
                if c==0: item.setData(Qt.ItemDataRole.UserRole,ident)
            if ident==selected: self.table.selectRow(r)
        if self.table.currentRow()<0 and self.table.rowCount(): self.table.selectRow(0)
        errors=conflicts(self.draft)
        self.status.setText('\n'.join(conflict_message(k,a,b) for k,a,b in errors) if errors else shortcut_text('Nenhum conflito.','No conflicts.','Sin conflictos.'))
    def _change(self, append):
        ident=self.selected(); key=self.capture.keySequence().toString(PORTABLE)
        if not ident or not key: return
        old=self.draft[ident]; self.draft[ident]=list(dict.fromkeys((old if append else [])+[key]))
        errors=conflicts(self.draft)
        if errors:
            self.draft[ident]=old
            QMessageBox.warning(self,self.windowTitle(),'\n'.join(conflict_message(k,a,b,target=ident) for k,a,b in errors))
        self.capture.clear(); self.refresh()
    def _clear(self):
        ident=self.selected()
        if ident: self.draft[ident]=[]; self.refresh()
    def _restore(self):
        ident=self.selected()
        if ident:
            old = self.draft[ident]
            self.draft[ident] = defaults()[ident]
            errors = conflicts(self.draft)
            if errors:
                self.draft[ident] = old
                QMessageBox.warning(self, self.windowTitle(), '\n'.join(
                    conflict_message(k,a,b,target=ident) for k,a,b in errors))
            self.refresh()
    def _restore_all(self):
        self.draft=defaults(); self.refresh()
    def _apply(self):
        errors = conflicts(self.draft)
        if errors:
            QMessageBox.warning(self,self.windowTitle(),'\n'.join(conflict_message(k,a,b) for k,a,b in errors)); return False
        self.prefs.save(self.draft); return True
    def _accept(self):
        if self._apply(): self.accept()
