"""Windows 全局快捷键及设置窗口。只为已存在的配置注册。"""
import ctypes
from ctypes import wintypes

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (QDialog, QGridLayout, QHBoxLayout, QLabel,
                               QKeySequenceEdit, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)


CURRENT = "@current"
DEFAULTS = {CURRENT: "Ctrl+Shift+F8", "比对.json": "Ctrl+Shift+G", "盖章.json": "Ctrl+Alt+G"}
WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000
PORTABLE = QKeySequence.SequenceFormat.PortableText


def build_bindings(filenames, overrides):
    return {name: overrides.get(name, DEFAULTS.get(name, ""))
            for name in [CURRENT, *filenames]}


def title(name):
    return "运行当前标签" if name == CURRENT else name[:-5]


def parse_key(text):
    """限制为可明确映射到 Windows 虚拟键的单段组合，避免占用普通输入。"""
    seq = QKeySequence.fromString(text, PORTABLE)
    if seq.count() != 1:
        raise ValueError("请只录入一组快捷键")
    combo = seq[0]
    mods = combo.keyboardModifiers()
    flags = 0
    for modifier, flag in ((Qt.AltModifier, 1), (Qt.ControlModifier, 2), (Qt.ShiftModifier, 4)):
        if mods & modifier:
            flags |= flag
    if mods & ~(Qt.ControlModifier | Qt.AltModifier | Qt.ShiftModifier):
        raise ValueError("不支持 Win 键或小键盘")
    key = combo.key().value
    if Qt.Key_F1.value <= key <= Qt.Key_F11.value:
        vk = 0x70 + key - Qt.Key_F1.value
    elif 48 <= key <= 57 or 65 <= key <= 90:
        if not flags & 3:
            raise ValueError("字母或数字需搭配 Ctrl 或 Alt")
        vk = key
    else:
        raise ValueError("请使用字母、数字或 F1–F11")
    if (flags, vk) == (1, 0x73):
        raise ValueError("Alt+F4 用于关闭窗口")
    return flags, vk


def validate(bindings):
    errors, used = {}, {}
    for name, text in bindings.items():
        if not text:
            continue
        try:
            pair = parse_key(text)
        except ValueError as exc:
            errors[name] = str(exc)
            continue
        if pair in used:
            errors[name] = errors[used[pair]] = "快捷键重复"
        used[pair] = name
    return errors


class GlobalKeys:
    def __init__(self, hwnd):
        self.hwnd = wintypes.HWND(hwnd)
        self.api = ctypes.WinDLL("user32", use_last_error=True)
        self.active = {}
        self.errors = {}
        self.next_id = 1

    def clear(self):
        for key_id in self.active:
            self.api.UnregisterHotKey(self.hwnd, key_id)
        self.active.clear()

    def apply(self, bindings):
        self.clear()
        self.errors = validate(bindings)
        for name, text in bindings.items():
            if not text or name in self.errors:
                continue
            flags, vk = parse_key(text)
            # 刷新后不把队列中旧的 WM_HOTKEY 派发给新配置。
            key_id = self.next_id
            self.next_id = self.next_id % 0xBFFF + 1
            if self.api.RegisterHotKey(self.hwnd, key_id, flags | MOD_NOREPEAT, vk):
                self.active[key_id] = (name, vk)
            else:
                code = ctypes.get_last_error()
                self.errors[name] = "已被占用，请换键" if code == 1409 else f"注册失败 ({code})"
        return self.errors


class ShortcutDialog(QDialog):
    """编辑时主窗口暂时释放快捷键。保存前尝试注册，取消由主窗口恢复。"""

    def __init__(self, parent, bindings, errors, apply):
        super().__init__(parent)
        self.setWindowTitle("快捷键设置")
        self.resize(600, min(620, 245 + 45 * len(bindings)))
        self.setMinimumWidth(550)
        self.apply = apply
        self.edits = {}
        self.status = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        heading = QLabel("全局快捷键")
        heading.setStyleSheet("font-size: 18px; font-weight: bold;")
        layout.addWidget(heading)
        layout.addWidget(QLabel(
            "点击输入框后直接按键。支持 Ctrl / Alt 搭配字母、数字，或 F1–F11，可加 Shift。\n"
            "当前标签使用界面上的步骤；指定配置使用已保存的步骤。编辑期间暂停全局快捷键。"))
        area = QScrollArea()
        area.setWidgetResizable(True)
        content = QWidget()
        grid = QGridLayout(content)
        grid.setVerticalSpacing(10)
        for row, (name, text) in enumerate(bindings.items()):
            label = QLabel(title(name))
            label.setTextFormat(Qt.PlainText)
            if name == CURRENT:
                label.setStyleSheet("font-weight: bold;")
            edit = QKeySequenceEdit(QKeySequence.fromString(text, PORTABLE))
            edit.setMaximumSequenceLength(1)
            edit.setMinimumWidth(145)
            edit.setAccessibleName(title(name))
            clear = QPushButton("清除")
            clear.setFixedWidth(52)
            clear.clicked.connect(edit.clear)
            self.edits[name] = edit
            self.status[name] = QLabel()
            for col, widget in enumerate((label, edit, clear, self.status[name])):
                grid.addWidget(widget, row, col)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(len(bindings), 1)
        area.setWidget(content)
        layout.addWidget(area)
        self.hint = QLabel("设置会保存在本机，窗口最小化后仍可使用。")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        buttons = QHBoxLayout()
        defaults = QPushButton("恢复默认")
        defaults.clicked.connect(self.restore)
        buttons.addWidget(defaults)
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.save = QPushButton("保存并启用")
        self.save.setDefault(True)
        self.save.clicked.connect(self.submit)
        buttons.addWidget(self.save)
        layout.addLayout(buttons)
        for edit in self.edits.values():
            edit.keySequenceChanged.connect(self.refresh)
        self.show_status(errors, initial=True)

    def values(self):
        return {name: edit.keySequence().toString(PORTABLE) for name, edit in self.edits.items()}

    def restore(self):
        for name, edit in self.edits.items():
            edit.setKeySequence(QKeySequence(DEFAULTS.get(name, "")))
        self.refresh()

    def show_status(self, errors, initial=False):
        for name, text in self.values().items():
            status = self.status[name]
            if name in errors:
                status.setText(errors[name])
                status.setStyleSheet("color: #c13c32;")
            else:
                status.setText(("已启用" if initial else "待保存") if text else "未绑定")
                status.setStyleSheet("color: #218253;" if text else "color: #888;")

    def refresh(self):
        errors = validate(self.values())
        self.show_status(errors)
        self.save.setEnabled(not errors)
        self.hint.setText("请修改标红的快捷键。" if errors else "保存时会检查是否有其他程序占用。")

    def submit(self):
        errors, message = self.apply(self.values())
        if errors or message:
            self.show_status(errors)
            self.hint.setText(message or "未保存。请更换或清除冲突项，也可关闭占用程序后重试。")
            return
        self.accept()
