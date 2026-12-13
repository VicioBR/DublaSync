"""Catálogo, preferências e despacho contextual de atalhos Qt."""
import json
from functools import lru_cache

from PySide6.QtCore import QEvent, QKeyCombination, QObject, QSettings, Qt, Signal
from PySide6.QtGui import QKeySequence
from shiboken6 import isValid
from PySide6.QtWidgets import (QAbstractItemView, QAbstractSpinBox,
    QApplication, QComboBox, QKeySequenceEdit, QLineEdit, QMenu, QPlainTextEdit, QTextEdit)

# id: categoria, descrição PT/EN, combinações, contexto, repetição
COMMANDS = {}
def _define(category, scope, rows):
    for ident, pt, en, keys, repeat in rows:
        COMMANDS[ident] = (category, pt, en, tuple(keys.split('|')), scope, repeat)

_define('Reprodução / Playback', 'preview', [
 ('play','Reproduzir / pausar','Play / pause','Space|P',False),
 ('loop','Loop','Loop','L',False), ('magnet','Ímã de pausa','Pause magnet','Shift+M',False),
 ('previous','Quadro / ms anterior','Previous frame / ms','Left',True),
 ('next','Próximo quadro / ms','Next frame / ms','Right',True),
 ('back','Retroceder 1 segundo','Back 1 second','Shift+Left',True),
 ('forward','Avançar 1 segundo','Forward 1 second','Shift+Right',True),
 ('fullscreen','Tela cheia','Fullscreen','F11',False),
 ('time','Focar campo de tempo','Focus time field','Ctrl+G',False),
 ('mode','Quadro / timestamp','Frame / timestamp','T',False),
 ('start','Início da mídia','Media start','Home',False),
 ('end','Final da mídia','Media end','End',False),
])
_define('Waveforms', 'preview', [
 ('zoom_in','Aumentar zoom','Zoom in','Ctrl+1',True),
 ('zoom_reset','Restaurar zoom','Reset zoom','Ctrl+2',False),
 ('zoom_out','Diminuir zoom','Zoom out','Ctrl+3',True),
 ('waves','Exibir / ocultar waveforms','Show / hide waveforms','W',False),
])
_define('Áudio / Audio', 'preview', [
 ('original','Áudio original','Original audio','Alt+1',False),
 ('adjusted','Dublagem ajustada','Adjusted dub','Alt+2',False),
 ('audio_switch','Alternar áudio','Switch audio','A',False),
 ('volume_up','Aumentar volume','Volume up','Alt+Up',True),
 ('volume_down','Diminuir volume','Volume down','Alt+Down',True),
 ('mute','Silenciar / restaurar volume','Mute / restore volume','Shift+V',False),
 ('gain_top_up','Aumentar ganho superior','Increase upper gain','Ctrl+Up',True),
 ('gain_top_down','Diminuir ganho superior','Decrease upper gain','Ctrl+Down',True),
 ('gain_bottom_up','Aumentar ganho inferior','Increase lower gain','Ctrl+Shift+Up',True),
 ('gain_bottom_down','Diminuir ganho inferior','Decrease lower gain','Ctrl+Shift+Down',True),
])
_define('Checkpoints', 'review', [
 ('insert','Inserir checkpoint / quebra','Insert checkpoint / break','Ctrl+B',False),
 ('point_prev','Checkpoint anterior','Previous checkpoint','Alt+Left',True),
 ('point_next','Próximo checkpoint','Next checkpoint','Alt+Right',True),
 ('point_toggle','Ativar / desativar checkpoint','Toggle checkpoint','Ctrl+Space',False),
 ('all_toggle','Marcar / desmarcar todos','Toggle all checkpoints','Ctrl+Shift+A',False),
 ('delete','Excluir checkpoint','Delete checkpoint','Del',False),
 ('restore','Restaurar checkpoint','Restore checkpoint','Ctrl+R',False),
 ('restore_all','Restaurar todos','Restore all','Ctrl+Shift+R',False),
 ('points','Exibir / ocultar checkpoints','Show / hide checkpoints','C',False),
 ('undo','Desfazer','Undo','Ctrl+Z',False),
 ('redo','Refazer','Redo','Ctrl+Y|Ctrl+Shift+Z',False),
 ('move','Mover áudio','Move audio','M',False),
 ('chart','Exibir / ocultar gráfico','Show / hide chart','Ctrl+Shift+G',False),
])
_define('Análise segmentada / Segmented analysis', 'segmented', [
 ('review_open','Abrir revisão de checkpoints','Open checkpoint review','Ctrl+K',False),
 ('fill','Preencher checkpoint','Fill checkpoint','F',False),
 ('fill_all','Preencher todos','Fill all','Shift+F',False),
 ('restore_correction','Restaurar correção','Restore correction','Ctrl+Alt+R',False),
])
_define('Projeto / Project', 'review', [
 ('import','Importar projeto','Import project','Ctrl+O',False),
 ('export','Exportar projeto','Export project','Ctrl+S',False),
 ('project','Menu Projeto','Project menu','Ctrl+Shift+P',False),
 ('sync','Menu Sincronizar','Sync menu','Ctrl+Return',False),
 ('sync_video','Sincronizar vídeo','Sync video','Ctrl+Shift+V',False),
 ('sync_audio','Sincronizar áudio','Sync audio','Ctrl+Alt+A',False),
 ('close','Fechar janela','Close window','Ctrl+W',False),
 ('cancel','Cancelar processamento','Cancel processing','Ctrl+Pause',False),
])
_define('Projeto / Project', 'main_and_review', [
 ('help','Ajuda','Help','F1',False),
])
RESERVED = ('Ctrl+Shift+S',)  # SmartSync: não registrado nem exibido.
NATIVE = QKeySequence.SequenceFormat.NativeText
PORTABLE = QKeySequence.SequenceFormat.PortableText

def normalize(key):
    seq = QKeySequence.fromString(key, PORTABLE)
    if seq.count() != 1 or not seq[0].key() or seq[0].key() == Qt.Key.Key_unknown:
        return ''
    return seq.toString(PORTABLE)

def event_shortcut_codes(event):
    """Combinações Qt exatas e alternativas, calculadas como máscaras inteiras.

    Não depender da inversão de enums do PySide nem da apresentação textual
    de QKeySequence para comparar símbolos. Preservar Ctrl/Alt/Meta ao
    remover apenas Num ou o Shift necessário para produzir pontuação.
    """
    key = int(event.key())
    modifiers = event.modifiers().value
    keypad = Qt.KeyboardModifier.KeypadModifier.value
    shift = Qt.KeyboardModifier.ShiftModifier.value
    masks = [modifiers]
    if modifiers & keypad:
        masks.append(modifiers & ~keypad)
    if (modifiers & shift and 0x21 <= key <= 0x10ffff
            and chr(key).isprintable() and not chr(key).isalnum()
            and not chr(key).isspace()):
        masks.extend(mask & ~shift for mask in tuple(masks))
    return tuple(dict.fromkeys(key | mask for mask in masks))


def event_shortcut_candidates(event):
    """Representações portáveis para reconciliar a captura de atalhos."""
    return tuple(dict.fromkeys(QKeySequence(QKeyCombination.fromCombined(code)).toString(PORTABLE)
                               for code in event_shortcut_codes(event)))


@lru_cache(maxsize=512)
def shortcut_code(key):
    """Código de uma preferência portátil; cache limitado para o despacho."""
    seq = QKeySequence.fromString(key, PORTABLE)
    if seq.count() != 1 or not seq[0].key() or seq[0].key() == Qt.Key.Key_unknown:
        return None
    return seq[0].toCombined()


def _read_saved_keys(value):
    """Lê o formato legado e o formato sem separador ambíguo."""
    raw = str(value or '')
    if raw.startswith('json:'):
        try:
            keys = json.loads(raw[5:])
            if isinstance(keys, list) and all(isinstance(key, str) for key in keys):
                return keys
        except (ValueError, TypeError):
            pass
        return ['']  # configuração inválida, não tratar como remoção intencional
    # Valores legados com uma única barra vertical ainda podem ser recuperados.
    if raw.endswith('|') and raw.count('|') == 1 and normalize(raw):
        return [raw]
    return [key for key in raw.split('|') if key]


def _encode_saved_keys(keys):
    # Preserva a compatibilidade com preferências antigas nos casos comuns.
    return 'json:' + json.dumps(keys, ensure_ascii=False) if any('|' in k for k in keys) else '|'.join(keys)


def defaults():
    return {key: [normalize(k) for k in value[3]] for key, value in COMMANDS.items()}

def conflicts(mapping):
    seen = {normalize(k): 'SmartSync (reservado)' for k in RESERVED}
    errors = []
    for ident, keys in mapping.items():
        for key in keys:
            norm = normalize(key)
            if not norm:
                errors.append((key, ident, 'invalid'))
            elif norm in seen:
                errors.append((norm, ident, seen[norm]))
            else:
                seen[norm] = ident
    return errors

class ShortcutPreferences(QObject):
    changed = Signal()
    def __init__(self, parent=None):
        super().__init__(parent)
        self.settings = QSettings('Vicio','DublaSync')
        self.mapping = defaults()
        for ident in COMMANDS:
            name = 'keyboard_shortcuts/v1/' + ident
            if self.settings.contains(name):
                value = self.settings.value(name)
                self.mapping[ident] = [normalize(k) for k in _read_saved_keys(value)]
        if conflicts(self.mapping):
            self.mapping = defaults()
    def save(self, mapping):
        if conflicts(mapping):
            raise ValueError('Conflicting shortcuts')
        self.mapping = {k:[normalize(key) for key in v] for k,v in mapping.items()}
        for ident, keys in self.mapping.items():
            name = 'keyboard_shortcuts/v1/' + ident
            if keys == defaults()[ident]:
                self.settings.remove(name)
            else:
                self.settings.setValue(name, _encode_saved_keys(keys))
        self.settings.sync()
        self.changed.emit()
    def text(self, ident):
        return ', '.join(QKeySequence.fromString(k, PORTABLE).toString(NATIVE)
                         for k in self.mapping[ident])

def preferences():
    app = QApplication.instance()
    if not hasattr(app, '_dublasync_shortcut_preferences'):
        app._dublasync_shortcut_preferences = ShortcutPreferences(app)
    return app._dublasync_shortcut_preferences

KEY_EVENTS = (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease)


def focus_accepts_native_keys(app):
    """Edição explícita e menus abertos conservam seus eventos de teclado."""
    if app.activePopupWidget() is not None:
        return True
    current = app.focusWidget()
    while current is not None:
        if isinstance(current, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox,
                                QKeySequenceEdit, QMenu)):
            return True
        if isinstance(current, QComboBox) and current.isEditable():
            return True
        if isinstance(current, QAbstractItemView) and current.state() == QAbstractItemView.State.EditingState:
            return True
        if current.property('previewComboPopup'):
            return True
        current = current.parentWidget()
    return False


class _SpaceFallback(QObject):
    """Sem comando contextual, Espaço não aciona controles por acidente."""
    def eventFilter(self, watched, event):
        if event.type() not in KEY_EVENTS:
            return False
        if (event.key() == Qt.Key.Key_Space and
                event.modifiers() == Qt.KeyboardModifier.NoModifier and
                not focus_accepts_native_keys(self.parent())):
            event.accept()
            return True
        return False


def install_space_fallback(app):
    # Instalar antes dos gerenciadores: os filtros posteriores têm prioridade no Qt.
    if not hasattr(app, '_dublasync_space_fallback'):
        app._dublasync_space_fallback = _SpaceFallback(app)
        app.installEventFilter(app._dublasync_space_fallback)
    return app._dublasync_space_fallback


class ShortcutManager(QObject):
    """Uma instância por componente; sem atalhos globais fora da janela ativa."""
    def __init__(self, owner, *, focus_only=False):
        super().__init__(owner)
        self.owner = owner
        self._focus_only = focus_only
        if focus_only:
            owner._focused_shortcuts = self
        self.entries = {}
        self.tips = {}
        self.rendered_tips = {}
        self.menu_tips = {}
        self._updating_tip = False
        self.prefs = preferences()
        self.prefs.changed.connect(self.refresh_tips)
        # Observe a visibilidade pelo próprio dono; só a janela visível precisa
        # do despacho global. Tooltips são observados localmente, mesmo ocultos.
        self._global_filter_active = False
        owner.installEventFilter(self)
        self._set_global_filter(owner.isVisible())
    def _set_global_filter(self, enabled):
        if self._global_filter_active == enabled:
            return
        app = QApplication.instance()
        if app is None or not isValid(app):
            return
        self._global_filter_active = enabled
        if enabled:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
    def bind(self, ident, callback, available=lambda: True, widget=None):
        self.entries[ident] = (callback, available)
        if widget is not None:
            self.tip(widget, ident)
    def button(self, ident, widget, *, menu=False, visible=True, extra=lambda: True):
        if widget is None:
            return
        self.bind(ident, widget.showMenu if menu else widget.click,
                  lambda: widget.isEnabled() and (widget.isVisible() or not visible) and extra(), widget)
    def action(self, ident, action, extra=lambda: True):
        self.bind(ident, action.trigger, lambda: action.isEnabled() and extra())
        # O despacho é feito exclusivamente por este gerenciador.
        action.setShortcuts([])
        action.setProperty('shortcutId', ident)
        if ident not in ('undo', 'redo'):
            self.menu_hint(action, ident)
    def menu_hint(self, action, ident):
        self.menu_tips[action] = ident
        action.destroyed.connect(lambda *_: self.menu_tips.pop(action, None))
        action.changed.connect(lambda: self._refresh_menu_hint(action))
        self._refresh_menu_hint(action)
    def _refresh_menu_hint(self, action):
        if action not in self.menu_tips:
            return
        base = action.text().split('\t', 1)[0]
        keys = self.prefs.text(self.menu_tips[action])
        text = base + ('\t' + keys if keys else '')
        if action.text() != text:
            action.setText(text)
    def tip(self, widget, *ids):
        if widget in self.tips:
            old_ids, base = self.tips[widget]
            ids = tuple(dict.fromkeys((*old_ids, *ids)))
        else:
            base = widget.toolTip() or widget.accessibleName() or getattr(widget, 'text', lambda: '')()
            def remove_tip(*_):
                self.tips.pop(widget, None)
                self.rendered_tips.pop(widget, None)
            widget.destroyed.connect(remove_tip)
            widget.installEventFilter(self)
        self.tips[widget] = (ids, base)
        self._refresh_tip(widget)
    def _refresh_tip(self, widget):
        ids, base = self.tips[widget]
        keys = ' / '.join(s for s in (self.prefs.text(i) for i in ids) if s)
        text = f'{base}\n({keys})' if keys else base
        self.rendered_tips[widget] = text
        if widget.toolTip() != text:
            self._updating_tip = True
            try:
                widget.setToolTip(text)
            finally:
                self._updating_tip = False
    def refresh_tips(self):
        for widget in list(self.tips):
            if isValid(widget):
                self._refresh_tip(widget)
        for action in list(self.menu_tips):
            if isValid(action):
                self._refresh_menu_hint(action)
    def eventFilter(self, watched, event):
        if not isinstance(watched, QObject) or not isValid(watched):
            return False
        typ = event.type()
        if watched is self.owner:
            if typ == QEvent.Type.Show:
                self._set_global_filter(True)
            elif typ == QEvent.Type.Hide:
                self._set_global_filter(False)
        if typ == QEvent.Type.ToolTipChange and not self._updating_tip and watched in self.tips:
            ids, _ = self.tips[watched]
            new_tip = watched.toolTip()
            if new_tip != self.rendered_tips.get(watched):
                self.tips[watched] = (ids, new_tip)
                self._refresh_tip(watched)
        if typ not in KEY_EVENTS:
            return False
        app = QApplication.instance()
        if not isValid(self.owner) or not self.owner.isVisible() or app.activeWindow() != self.owner.window():
            return False
        if app.activeModalWidget() is not None and app.activeModalWidget().window() != self.owner.window():
            return False
        native_focus = focus_accepts_native_keys(app)
        # Resolver no catálogo inteiro antes de consultar o componente: uma
        # atribuição explícita Num/Shift não pode cair em outro gerenciador.
        for code in event_shortcut_codes(event):
            ident = next((name for name, keys in self.prefs.mapping.items()
                          if any(shortcut_code(key) == code for key in keys)), None)
            if ident is not None:
                break
        else:
            return False
        if ident in self.entries:
            # Um controle em foco pode reservar seus comandos, como o zoom do gráfico.
            focused = getattr(app.focusWidget(), '_focused_shortcuts', None)
            if self._focus_only and focused is not self:
                return False
            if focused is not None and focused is not self and ident in focused.entries:
                return False
            callback, available = self.entries[ident]
            if native_focus and (ident != 'help' or code != Qt.Key.Key_F1.value or app.activePopupWidget() is not None):
                return False
            # O atalho configurado tem prioridade sobre o comportamento nativo.
            # Se indisponível, não execute outra ação por causa do foco.
            event.accept()
            if typ == QEvent.Type.KeyPress and (COMMANDS[ident][5] or not event.isAutoRepeat()) and available():
                callback()
            return True
        return False
