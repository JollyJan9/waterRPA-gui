import sys
import os
import time
import json
import shutil
import ctypes
import ctypes.wintypes

# PyAutoGUI 导入时会设置旧式系统 DPI 感知，必须在它之前启用逐屏感知。
if hasattr(ctypes.windll.user32, "SetProcessDpiAwarenessContext"):
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

import pyautogui
import pyperclip
import traceback
from screen_match import ScreenFinder, load_template, monitors
from hotkeys import CURRENT, WM_HOTKEY, GlobalKeys, ShortcutDialog, build_bindings, title
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                               QPushButton, QLabel, QComboBox, QLineEdit, QScrollArea,
                               QFileDialog, QTextEdit, QMessageBox, QFrame, QInputDialog,
                               QCheckBox, QButtonGroup)
from PySide6.QtCore import Qt, QThread, Signal, QMimeData, QPoint, QEvent, QTimer
from PySide6.QtGui import QPixmap, QDrag

# --------------------
# 偏好设置持久化
# --------------------
def _app_dir() -> str:
    """程序目录：源码运行时是脚本所在目录，打包成 exe 后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def _resource_dir() -> str:
    """只读资源目录（图标等）。exe 单文件模式下指向解压后的临时目录。"""
    return getattr(sys, "_MEIPASS", _app_dir())

_SCRIPT_DIR = _app_dir()
PREFS_PATH  = os.path.join(_SCRIPT_DIR, "prefs.json")

def _abs_if_relative(path: str, base: str) -> str:
    if not path:
        return path
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(base, path))

def load_prefs() -> dict:
    defaults = {
        "configs_dir": os.path.join(_SCRIPT_DIR, "configs"),
        "last_config": None,
        "config_order": [],
    }
    if os.path.exists(PREFS_PATH):
        try:
            with open(PREFS_PATH, "r", encoding="utf-8") as f:
                defaults.update(json.load(f))
        except Exception:
            pass
    cfg_dir = defaults.get("configs_dir") or os.path.join(_SCRIPT_DIR, "configs")
    cfg_dir = _abs_if_relative(cfg_dir, _SCRIPT_DIR)
    if not os.path.isdir(cfg_dir):
        cfg_dir = os.path.join(_SCRIPT_DIR, "configs")
    defaults["configs_dir"] = cfg_dir

    last = defaults.get("last_config")
    if last:
        last = _abs_if_relative(last, cfg_dir)
        if not os.path.exists(last):
            guess = os.path.join(cfg_dir, os.path.basename(last))
            last = guess if os.path.exists(guess) else None
        defaults["last_config"] = last
    return defaults

def save_prefs(prefs: dict):
    """写入时尽量用相对路径，方便整个文件夹拷到别人电脑。"""
    out = dict(prefs)
    default_cfg = os.path.abspath(os.path.join(_SCRIPT_DIR, "configs"))
    cfg = os.path.abspath(out.get("configs_dir") or default_cfg)
    if os.path.normcase(cfg) == os.path.normcase(default_cfg):
        out["configs_dir"] = "configs"
    last = out.get("last_config")
    if last:
        out["last_config"] = os.path.basename(last)
    try:
        with open(PREFS_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(out, f, indent=4, ensure_ascii=False)
        os.replace(PREFS_PATH + ".tmp", PREFS_PATH)
    except OSError as exc:
        return str(exc)
    return None


def read_config(filepath):
    """读取旧版步骤列表或带运行设置的配置。"""
    with open(filepath, "r", encoding="utf-8") as f:
        config = json.load(f)
    if isinstance(config, list):
        tasks, skip_enabled, skip_timeout = config, False, "5"
    elif isinstance(config, dict) and "tasks" in config:
        tasks = config["tasks"]
        skip_enabled = config.get("skip_enabled", False)
        skip_timeout = str(config.get("skip_timeout_global", "5"))
    else:
        raise ValueError("文件格式不正确")
    if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
        raise ValueError("步骤格式不正确")
    return tasks, skip_enabled, skip_timeout


# --------------------
# 全局：记录当前正在拖拽的行
# --------------------
_dragging_row = None

# --------------------
# RPA 核心引擎
# --------------------

def match_description(hit):
    return (f"{hit.monitor.label}，坐标 ({hit.x}, {hit.y})，"
            f"匹配度 {hit.score:.1%}，模板比例 {hit.scale:.0%}")

class RPAEngine:
    def __init__(self):
        self.is_running = False
        self.stop_requested = False

    def stop(self):
        self.stop_requested = True
        self.is_running = False

    def _image_action(self, finder, kind, path, retry, timeout, log):
        template = load_template(path)
        start = time.monotonic()
        count = 0
        while not self.stop_requested:
            if timeout and time.monotonic() - start > timeout:
                return False
            hit = finder.find(template)
            if self.stop_requested:
                return False
            if hit is not None:
                if log:
                    log(f"{CMD_TYPES_REV[kind]}：{match_description(hit)}")
                if kind == 8:
                    pyautogui.moveTo(hit.x, hit.y, duration=0.2)
                    return True
                pyautogui.click(hit.x, hit.y, clicks=2 if kind == 2 else 1,
                                interval=0.2, duration=0.2, button="right" if kind == 3 else "left")
                count += 1
                if retry != -1 and count >= retry:
                    return True
            time.sleep(0.1)
        return False

    def run_tasks(self, tasks, finder, loop_forever=False, callback_msg=None,
                  skip_enabled=False, default_skip_timeout=5.0):
        self.is_running = True
        self.stop_requested = False
        try:
            while True:
                for idx, task in enumerate(tasks):
                    if self.stop_requested:
                        if callback_msg: callback_msg("任务已停止")
                        return
                    cmd_type  = task.get("type")
                    cmd_value = task.get("value")
                    retry     = task.get("retry", 1)

                    # 计算本步有效超时：skip开启时用per-step值（或默认），否则60s兜底
                    if skip_enabled:
                        st = task.get("skip_timeout")
                        effective_timeout = float(st) if st is not None else default_skip_timeout
                    else:
                        effective_timeout = 60

                    if callback_msg:
                        callback_msg(f"执行步骤 {idx+1}: 类型={cmd_type}, 内容={cmd_value}")

                    skipped = False  # 标记本步是否被跳过

                    if cmd_type in IMAGE_TYPES:
                        skipped = not self._image_action(
                            finder, cmd_type, cmd_value, retry, effective_timeout, callback_msg)
                        if self.stop_requested:
                            return
                    elif cmd_type == 4.0:
                        pyperclip.copy(str(cmd_value))
                        pyautogui.hotkey('ctrl', 'v')
                        time.sleep(0.5)
                        if callback_msg: callback_msg(f"输入文本: {cmd_value}")
                    elif cmd_type == 5.0:
                        sleep_time = float(cmd_value)
                        time.sleep(sleep_time)
                        if callback_msg: callback_msg(f"等待 {sleep_time} 秒")
                    elif cmd_type == 6.0:
                        scroll_val = int(cmd_value)
                        pyautogui.scroll(scroll_val)
                        if callback_msg: callback_msg(f"滚轮滑动 {scroll_val}")
                    elif cmd_type == 7.0:
                        keys = str(cmd_value).lower().split('+')
                        keys = [k.strip() for k in keys]
                        pyautogui.hotkey(*keys)
                        if callback_msg: callback_msg(f"按键组合: {cmd_value}")
                    elif cmd_type == 9.0:
                        path = str(cmd_value)
                        if os.path.isdir(path):
                            timestamp = time.strftime("%Y%m%d_%H%M%S")
                            filename = os.path.join(path, f"screenshot_{timestamp}.png")
                        else:
                            filename = path
                            if not filename.endswith(('.png', '.jpg', '.bmp')):
                                filename += '.png'
                        pyautogui.screenshot(filename)
                        if callback_msg: callback_msg(f"截图已保存: {filename}")

                    if skipped:
                        img_name = os.path.basename(str(cmd_value))
                        stop_on_fail = task.get("stop_on_fail", False)
                        if stop_on_fail:
                            if callback_msg:
                                callback_msg(f"🛑 步骤 {idx+1}「{img_name}」未找到，该步骤标记为【必须】，任务终止！")
                            return
                        elif callback_msg:
                            callback_msg(f"⏭ 步骤 {idx+1}「{img_name}」未找到，已跳过")
                    else:
                        # 成功执行后加一个短暂间隔，给应用响应时间
                        time.sleep(0.15)

                if not loop_forever:
                    break
                if callback_msg: callback_msg("等待 0.1 秒进入下一轮循环...")
                time.sleep(0.1)
        except Exception as e:
            if callback_msg: callback_msg(f"执行出错: {e}")
            traceback.print_exc()
        finally:
            self.is_running = False
            if callback_msg: callback_msg("任务结束")

# --------------------
# GUI 组件定义
# --------------------

CMD_TYPES = {
    "左键单击": 1.0,
    "左键双击": 2.0,
    "右键单击": 3.0,
    "输入文本": 4.0,
    "等待(秒)": 5.0,
    "滚轮滑动": 6.0,
    "系统按键": 7.0,
    "鼠标悬停": 8.0,
    "截图保存": 9.0,
}
CMD_TYPES_REV = {v: k for k, v in CMD_TYPES.items()}
IMAGE_TYPES = {1.0, 2.0, 3.0, 8.0}
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp")


def resolve_image_path(value: str, config_path: str | None) -> str:
    """把配置里的相对路径/旧绝对路径解析成当前机器上真实存在的文件。"""
    if not value:
        return value
    if os.path.isabs(value) and os.path.exists(value):
        return value
    config_dir = os.path.dirname(config_path) if config_path else os.path.join(_SCRIPT_DIR, "configs")
    rel = value.replace("/", os.sep)
    candidate = os.path.normpath(os.path.join(config_dir, rel))
    if os.path.exists(candidate):
        return candidate
    fallback = os.path.join(config_dir, "images", os.path.basename(value))
    if os.path.exists(fallback):
        return fallback
    return value


def relativize_image_path(value: str, config_path: str | None) -> str:
    """能放到配置文件旁边时，改成相对路径再保存。"""
    if not value or not config_path:
        return value
    config_dir = os.path.abspath(os.path.dirname(config_path))
    abs_val = value if os.path.isabs(value) else os.path.normpath(os.path.join(config_dir, value.replace("/", os.sep)))
    if not os.path.exists(abs_val):
        return value.replace("\\", "/") if not os.path.isabs(value) else value
    try:
        rel = os.path.relpath(abs_val, config_dir)
    except ValueError:
        return abs_val
    if rel.startswith(".."):
        return abs_val
    return rel.replace("\\", "/")


def resolve_tasks(tasks: list, config_path: str | None) -> list:
    resolved = []
    for task in tasks:
        item = dict(task)
        if item.get("type") in IMAGE_TYPES:
            item["value"] = resolve_image_path(str(item.get("value", "")), config_path)
        resolved.append(item)
    return resolved


def relativize_tasks(tasks: list, config_path: str | None) -> list:
    out = []
    for task in tasks:
        item = dict(task)
        if item.get("type") in IMAGE_TYPES:
            item["value"] = relativize_image_path(str(item.get("value", "")), config_path)
        out.append(item)
    return out


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def import_config_into_library(src_path: str, dest_dir: str) -> str:
    """把外部 JSON 及其截图复制进配置目录，之后就会出现在快速切换栏。"""
    os.makedirs(dest_dir, exist_ok=True)
    dest_json = os.path.join(dest_dir, os.path.basename(src_path))
    if _same_path(src_path, dest_json):
        return dest_json

    tasks, skip_enabled, skip_timeout = read_config(src_path)
    resolved = resolve_tasks(tasks, src_path)
    images_dir = os.path.join(dest_dir, "images")
    os.makedirs(images_dir, exist_ok=True)
    for task in resolved:
        if task.get("type") not in IMAGE_TYPES:
            continue
        src_img = str(task.get("value") or "")
        if not src_img or not os.path.exists(src_img):
            continue
        dest_img = os.path.join(images_dir, os.path.basename(src_img))
        if not _same_path(src_img, dest_img):
            shutil.copy2(src_img, dest_img)
        task["value"] = dest_img

    data = {
        "skip_enabled": skip_enabled,
        "skip_timeout_global": skip_timeout,
        "tasks": relativize_tasks(resolved, dest_json),
    }
    with open(dest_json, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    return dest_json


class ThumbnailLabel(QLabel):
    """可接收键盘焦点、支持 Ctrl+V 粘贴图片的缩略图控件"""

    def __init__(self, task_row):
        super().__init__()
        self.task_row = task_row
        self.setFixedSize(40, 40)
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet(
            "border: 1px dashed #bbb; background: #f5f5f5; border-radius: 3px; color: #bbb; font-size: 18px;"
        )
        self.setText("🖼")
        self.setFocusPolicy(Qt.ClickFocus)
        self.setToolTip("图片预览（在路径框内按 Ctrl+V 可粘贴剪贴板图片）")

    def update_image(self, path):
        if path and os.path.exists(path):
            try:
                pixmap = QPixmap(path)
                if not pixmap.isNull():
                    self.setPixmap(
                        pixmap.scaled(38, 38, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )
                    self.setStyleSheet(
                        "border: 1px solid #4CAF50; background: #f5f5f5; border-radius: 3px;"
                    )
                    self.setToolTip(path)
                    return
            except Exception:
                pass
        self.setPixmap(QPixmap())
        self.setText("🖼")
        self.setStyleSheet(
            "border: 1px dashed #bbb; background: #f5f5f5; border-radius: 3px; color: #bbb; font-size: 18px;"
        )
        self.setToolTip("图片预览（在路径框内按 Ctrl+V 可粘贴剪贴板图片）")

    def mousePressEvent(self, event):
        self.setFocus()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_V and (event.modifiers() & Qt.ControlModifier):
            self.task_row.paste_from_clipboard()
        else:
            super().keyPressEvent(event)


class ImagePathLineEdit(QLineEdit):
    """路径输入框：Ctrl+V 时如剪贴板含图片则自动保存并填路径，否则正常粘贴文字"""

    def __init__(self, task_row):
        super().__init__()
        self.task_row = task_row

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_V and (event.modifiers() & Qt.ControlModifier):
            cmd_type = CMD_TYPES[self.task_row.type_combo.currentText()]
            if cmd_type in IMAGE_TYPES:
                # 图片类步骤：无论剪贴板格式如何，都交给 paste_from_clipboard 处理
                if self.task_row.paste_from_clipboard():
                    return
                # paste_from_clipboard 未找到图片时不干扰用户
                return
        super().keyPressEvent(event)


class DragHandle(QLabel):
    """拖拽排序手柄"""

    def __init__(self):
        super().__init__("⠿")
        self.setFixedWidth(22)
        self.setAlignment(Qt.AlignCenter)
        self.setCursor(Qt.SizeVerCursor)
        self.setStyleSheet("color: #bbb; font-size: 18px;")
        self.setToolTip("拖动调整步骤顺序")


class TaskContainer(QWidget):
    """支持内部拖拽排序的任务列表容器"""

    def __init__(self, rows_ref, task_layout):
        super().__init__()
        self._rows = rows_ref
        self._task_layout = task_layout
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasText() and event.mimeData().text() == "waterrpa_row":
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasText() and event.mimeData().text() == "waterrpa_row":
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        global _dragging_row
        if _dragging_row is None or _dragging_row not in self._rows:
            event.ignore()
            return

        drop_y = event.position().y()
        target_idx = len(self._rows)
        for i, row in enumerate(self._rows):
            if drop_y < row.y() + row.height() / 2:
                target_idx = i
                break

        src_idx = self._rows.index(_dragging_row)
        if target_idx == src_idx or target_idx == src_idx + 1:
            event.ignore()
            return

        self._rows.pop(src_idx)
        insert_at = target_idx if target_idx < src_idx else target_idx - 1
        self._rows.insert(insert_at, _dragging_row)

        while self._task_layout.count():
            self._task_layout.takeAt(0)
        for i, row in enumerate(self._rows):
            self._task_layout.addWidget(row)
            row.index_label.setText(str(i + 1))
        self._task_layout.addStretch()

        event.acceptProposedAction()


class TaskRow(QFrame):
    def __init__(self, parent_layout, delete_callback, get_image_dir_fn):
        super().__init__()
        self._get_image_dir = get_image_dir_fn
        self._drag_start_pos = None

        self.setFrameShape(QFrame.StyledPanel)
        row_layout = QHBoxLayout(self)
        row_layout.setContentsMargins(4, 4, 4, 4)
        row_layout.setSpacing(5)

        self._handle = DragHandle()
        self._handle.mousePressEvent = self._drag_press
        self._handle.mouseMoveEvent = self._drag_move
        row_layout.addWidget(self._handle)

        self.index_label = QLabel("--")
        self.index_label.setFixedWidth(24)
        self.index_label.setAlignment(Qt.AlignCenter)
        self.index_label.setStyleSheet("color: #999; font-size: 11px;")
        row_layout.addWidget(self.index_label)

        self.type_combo = QComboBox()
        self.type_combo.addItems(list(CMD_TYPES.keys()))
        self.type_combo.currentTextChanged.connect(self.on_type_changed)
        row_layout.addWidget(self.type_combo)

        self.thumbnail = ThumbnailLabel(self)
        row_layout.addWidget(self.thumbnail)

        self.value_input = ImagePathLineEdit(self)
        self.value_input.setPlaceholderText("图片路径（Ctrl+V 粘贴图片）")
        self.value_input.textChanged.connect(self._on_value_changed)
        row_layout.addWidget(self.value_input)

        self.file_btn = QPushButton("选择图片")
        self.file_btn.setFixedWidth(76)
        self.file_btn.clicked.connect(self.select_file)
        row_layout.addWidget(self.file_btn)

        self.retry_input = QLineEdit()
        self.retry_input.setPlaceholderText("重试")
        self.retry_input.setText("1")
        self.retry_input.setFixedWidth(46)
        row_layout.addWidget(self.retry_input)

        self.skip_timeout_input = QLineEdit()
        self.skip_timeout_input.setPlaceholderText("跳过(秒)")
        self.skip_timeout_input.setFixedWidth(62)
        self.skip_timeout_input.setToolTip("自动跳过开启时，超过此秒数未找到目标则跳过（留空用全局默认值）")
        row_layout.addWidget(self.skip_timeout_input)

        self.stop_on_fail_check = QCheckBox("必须")
        self.stop_on_fail_check.setToolTip("勾选后：此步骤未找到目标时，立即停止整个任务（不会跳过继续执行）")
        self.stop_on_fail_check.setStyleSheet("color: #c0392b; font-size: 11px;")
        row_layout.addWidget(self.stop_on_fail_check)

        del_btn = QPushButton("✕")
        del_btn.setStyleSheet("color: red; font-weight: bold;")
        del_btn.setFixedWidth(26)
        del_btn.clicked.connect(lambda: delete_callback(self))
        row_layout.addWidget(del_btn)

        parent_layout.addWidget(self)

    def _drag_press(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_start_pos = event.pos()

    def _drag_move(self, event):
        global _dragging_row
        if not (event.buttons() & Qt.LeftButton) or self._drag_start_pos is None:
            return
        if (event.pos() - self._drag_start_pos).manhattanLength() < QApplication.startDragDistance():
            return

        _dragging_row = self
        drag = QDrag(self._handle)
        mime = QMimeData()
        mime.setText("waterrpa_row")
        drag.setMimeData(mime)

        pix = self.grab()
        scaled = pix.scaledToWidth(min(pix.width(), 500), Qt.SmoothTransformation)
        drag.setPixmap(scaled)
        drag.setHotSpot(QPoint(scaled.width() // 2, scaled.height() // 2))

        drag.exec(Qt.MoveAction)
        _dragging_row = None

    def _on_value_changed(self, text):
        if CMD_TYPES[self.type_combo.currentText()] in IMAGE_TYPES:
            self.thumbnail.update_image(text)

    def on_type_changed(self, text):
        cmd_type = CMD_TYPES[text]
        is_img = cmd_type in IMAGE_TYPES

        self.thumbnail.setVisible(is_img)

        if is_img:
            self.file_btn.setVisible(True)
            self.file_btn.setText("选择图片")
            self.retry_input.setVisible(True)
            self.value_input.setPlaceholderText("图片路径（Ctrl+V 粘贴图片）")
        elif cmd_type == 4.0:
            self.file_btn.setVisible(False)
            self.retry_input.setVisible(False)
            self.value_input.setPlaceholderText("请输入要发送的文本")
        elif cmd_type == 5.0:
            self.file_btn.setVisible(False)
            self.retry_input.setVisible(False)
            self.value_input.setPlaceholderText("等待秒数 (如 1.5)")
        elif cmd_type == 6.0:
            self.file_btn.setVisible(False)
            self.retry_input.setVisible(False)
            self.value_input.setPlaceholderText("滚动距离 (正数向上，负数向下)")
        elif cmd_type == 7.0:
            self.file_btn.setVisible(False)
            self.retry_input.setVisible(False)
            self.value_input.setPlaceholderText("组合键 (如 ctrl+s, alt+tab)")
        elif cmd_type == 9.0:
            self.file_btn.setVisible(True)
            self.file_btn.setText("选择文件夹")
            self.retry_input.setVisible(False)
            self.value_input.setPlaceholderText("保存目录 (如 D:\\Screenshots)")

    def paste_from_clipboard(self):
        """尝试从剪贴板粘贴图片，成功返回 True，否则返回 False"""
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData()

        # 1. 先尝试直接获取图片数据（Win+Shift+S、PrtScn、复制图片内容等）
        q_image = clipboard.image()
        if not q_image.isNull():
            save_dir = self._get_image_dir()
            os.makedirs(save_dir, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            filepath = os.path.join(save_dir, f"paste_{ts}.png")
            q_image.save(filepath)
            self.value_input.setText(filepath)
            self.thumbnail.update_image(filepath)
            return True

        # 2. 从资源管理器复制文件（Ctrl+C 文件）时走 URL 格式
        if mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    path = url.toLocalFile()
                    if path.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp')):
                        self.value_input.setText(path)
                        self.thumbnail.update_image(path)
                        return True

        return False

    def select_file(self):
        cmd_type = CMD_TYPES[self.type_combo.currentText()]
        if cmd_type == 9.0:
            folder = QFileDialog.getExistingDirectory(self, "选择保存文件夹", os.getcwd())
            if folder:
                self.value_input.setText(folder)
        else:
            filename, _ = QFileDialog.getOpenFileName(
                self, "选择图片", os.getcwd(), "Image Files (*.png *.jpg *.jpeg *.bmp)"
            )
            if filename:
                self.value_input.setText(filename)
                self.thumbnail.update_image(filename)

    def set_data(self, data):
        cmd_type = data.get("type")
        value = data.get("value", "")
        retry = data.get("retry", 1)
        skip_timeout = data.get("skip_timeout", None)
        stop_on_fail = data.get("stop_on_fail", False)
        if cmd_type in CMD_TYPES_REV:
            self.type_combo.setCurrentText(CMD_TYPES_REV[cmd_type])
        self.value_input.setText(str(value))
        self.retry_input.setText(str(retry))
        self.skip_timeout_input.setText(str(skip_timeout) if skip_timeout is not None else "")
        self.stop_on_fail_check.setChecked(bool(stop_on_fail))
        if cmd_type in IMAGE_TYPES:
            self.thumbnail.update_image(str(value))

    def get_data(self):
        cmd_type = CMD_TYPES[self.type_combo.currentText()]
        value = self.value_input.text()
        skip_timeout = None
        try:
            if cmd_type in [5.0, 6.0] and not value:
                value = "0"
            retry = 1
            if cmd_type in IMAGE_TYPES:
                retry_text = self.retry_input.text()
                if retry_text:
                    retry = int(retry_text)
            st_text = self.skip_timeout_input.text().strip()
            if st_text:
                skip_timeout = float(st_text)
        except ValueError:
            pass
        stop_on_fail = self.stop_on_fail_check.isChecked()
        return {"type": cmd_type, "value": value, "retry": retry,
                "skip_timeout": skip_timeout, "stop_on_fail": stop_on_fail}


class WorkerThread(QThread):
    log_signal = Signal(str)

    def __init__(self, engine, tasks, finder, loop_forever, skip_enabled=False, default_skip_timeout=5.0):
        super().__init__()
        self.engine = engine
        self.tasks = tasks
        self.finder = finder
        self.loop_forever = loop_forever
        self.skip_enabled = skip_enabled
        self.default_skip_timeout = default_skip_timeout

    def run(self):
        self.engine.run_tasks(
            self.tasks, self.finder, self.loop_forever, self.log_callback,
            skip_enabled=self.skip_enabled,
            default_skip_timeout=self.default_skip_timeout,
        )

    def log_callback(self, msg):
        self.log_signal.emit(msg)


# --------------------
# 主窗口
# --------------------

# --------------------
# 快速切换标签按钮样式（未选中 / 选中态由 :checked 伪状态区分）
# --------------------
_TAB_BTN_QSS = """
QPushButton {
    background-color: #eee;
    color: #555;
    border: 1px solid #ccc;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 4px 14px;
}
QPushButton:hover {
    background-color: #ddd;
}
QPushButton:checked {
    background-color: #4CAF50;
    color: white;
    font-weight: bold;
    border-color: #4CAF50;
}
"""

# --------------------
# 全局：记录当前正在拖拽的快速切换标签
# --------------------
_dragging_tab_btn = None


class ConfigTabButton(QPushButton):
    """可拖拽排序的快速切换标签按钮：单击切换配置，按住并移动可调整顺序"""

    def __init__(self, text):
        super().__init__(text)
        self._drag_start_pos = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_start_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        global _dragging_tab_btn
        if (event.buttons() & Qt.LeftButton) and self._drag_start_pos is not None:
            if (event.position().toPoint() - self._drag_start_pos).manhattanLength() >= QApplication.startDragDistance():
                _dragging_tab_btn = self
                drag = QDrag(self)
                mime = QMimeData()
                mime.setText("waterrpa_config_tab")
                drag.setMimeData(mime)

                pix = self.grab()
                drag.setPixmap(pix)
                drag.setHotSpot(QPoint(pix.width() // 2, pix.height() // 2))

                drag.exec(Qt.MoveAction)
                _dragging_tab_btn = None
                self._drag_start_pos = None
                return
        super().mouseMoveEvent(event)


class ConfigTabsContainer(QWidget):
    """承载快速切换标签按钮的容器，支持拖拽调整标签顺序"""

    def __init__(self, window):
        super().__init__()
        self._window = window
        self.setAcceptDrops(True)
        self.tabs_layout = QHBoxLayout(self)
        self.tabs_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs_layout.setSpacing(2)

    def dragEnterEvent(self, event):
        if event.mimeData().hasText() and event.mimeData().text() == "waterrpa_config_tab":
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasText() and event.mimeData().text() == "waterrpa_config_tab":
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        global _dragging_tab_btn
        buttons = self._window.config_tab_buttons
        if _dragging_tab_btn is None or _dragging_tab_btn not in buttons:
            event.ignore()
            return

        drop_x = event.position().x()
        target_idx = len(buttons)
        for i, btn in enumerate(buttons):
            if drop_x < btn.x() + btn.width() / 2:
                target_idx = i
                break

        src_idx = buttons.index(_dragging_tab_btn)
        if target_idx == src_idx or target_idx == src_idx + 1:
            event.ignore()
            return

        buttons.pop(src_idx)
        insert_at = target_idx if target_idx < src_idx else target_idx - 1
        buttons.insert(insert_at, _dragging_tab_btn)

        while self.tabs_layout.count():
            self.tabs_layout.takeAt(0)
        for btn in buttons:
            self.tabs_layout.addWidget(btn)

        self._window._save_config_order()
        event.acceptProposedAction()


class RPAWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("不高兴就喝水 RPA 配置工具")
        self.resize(900, 640)

        self.engine = RPAEngine()
        self.worker = None
        self.rows = []
        self.current_json_path = None
        self.prefs = load_prefs()
        self._tabs_updating = False  # 防止 scan/sync 时误触 _on_config_tab_toggled
        self.config_tab_buttons = []  # 按顺序保存，供 Tab 键循环切换使用

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setSpacing(4)

        # ── 第一行工具栏：编辑 & 执行 ──────────────────────────
        top_bar = QHBoxLayout()
        top_bar.setSpacing(4)

        self.add_btn = QPushButton("＋ 新增步骤")
        self.add_btn.clicked.connect(self.add_row)
        top_bar.addWidget(self.add_btn)

        self.new_btn = QPushButton("📄 新建")
        self.new_btn.setToolTip("新建一个空配置文件")
        self.new_btn.clicked.connect(self.new_config)
        top_bar.addWidget(self.new_btn)

        self.save_btn = QPushButton("💾 保存")
        self.save_btn.clicked.connect(self.save_config)
        top_bar.addWidget(self.save_btn)

        self.import_btn = QPushButton("📂 导入任意")
        self.import_btn.setToolTip("从任意位置导入 JSON 配置文件")
        self.import_btn.clicked.connect(self.load_config_any)
        top_bar.addWidget(self.import_btn)

        # 自动跳过开关
        self.skip_btn = QPushButton("⏭ 自动跳过: 关")
        self.skip_btn.setCheckable(True)
        self.skip_btn.setChecked(False)
        self.skip_btn.setToolTip("开启后，步骤超时未找到目标将自动跳过继续执行")
        self.skip_btn.clicked.connect(self._on_skip_toggle)
        self._update_skip_btn_style()
        top_bar.addWidget(self.skip_btn)

        top_bar.addWidget(QLabel("默认跳过超时:"))
        self.skip_timeout_global = QLineEdit("5")
        self.skip_timeout_global.setFixedWidth(40)
        self.skip_timeout_global.setToolTip("全局默认跳过等待秒数（步骤未单独设置时使用）")
        top_bar.addWidget(self.skip_timeout_global)
        top_bar.addWidget(QLabel("秒"))

        top_bar.addStretch()

        self.loop_check = QComboBox()
        self.loop_check.addItems(["执行一次", "循环执行"])
        top_bar.addWidget(self.loop_check)

        self.start_btn = QPushButton("▶ 开始运行")
        self.start_btn.setStyleSheet("background-color: #4CAF50; color: white; font-weight: bold;")
        self.start_btn.clicked.connect(self.start_task)
        top_bar.addWidget(self.start_btn)

        self.stop_btn = QPushButton("■ 停止")
        self.stop_btn.setStyleSheet("background-color: #f44336; color: white; font-weight: bold;")
        self.stop_btn.clicked.connect(self.stop_task)
        self.stop_btn.setEnabled(False)
        top_bar.addWidget(self.stop_btn)

        main_layout.addLayout(top_bar)

        # ── 第二行工具栏：配置快速切换 ─────────────────────────
        config_bar = QHBoxLayout()
        config_bar.setSpacing(4)

        config_bar.addWidget(QLabel("快速切换:"))

        self.config_tabs_container = ConfigTabsContainer(self)
        self.config_tabs_layout = self.config_tabs_container.tabs_layout
        self.config_tab_group = QButtonGroup(self)
        self.config_tab_group.setExclusive(True)
        config_bar.addWidget(self.config_tabs_container)

        refresh_btn = QPushButton("🔄")
        refresh_btn.setFixedWidth(32)
        refresh_btn.setToolTip("刷新配置、显示器列表和快捷键状态")
        refresh_btn.clicked.connect(self.scan_configs)
        config_bar.addWidget(refresh_btn)

        set_dir_btn = QPushButton("⚙ 设置目录")
        set_dir_btn.setToolTip("选择存放配置文件的文件夹")
        set_dir_btn.clicked.connect(self.set_configs_dir)
        config_bar.addWidget(set_dir_btn)

        self.dir_label = QLabel()
        self.dir_label.setStyleSheet("color: #888; font-size: 11px;")
        config_bar.addWidget(self.dir_label)

        config_bar.addStretch()
        main_layout.addLayout(config_bar)

        tools = QHBoxLayout()
        tools.addWidget(QLabel("找图范围："))
        self.scope = QComboBox()
        self.scope.setToolTip("仅影响图片点击和悬停。选择特定屏幕后不会跨屏查找。")
        self.scope.currentIndexChanged.connect(self._save_scope)
        tools.addWidget(self.scope)
        self.adaptive = QCheckBox("适应缩放")
        self.adaptive.setChecked(bool(self.prefs.get("adaptive", False)))
        self.adaptive.setToolTip("原图未命中时尝试常见缩放比例；会增大耗时和误匹配风险。建议先测试找图。")
        self.adaptive.toggled.connect(self._save_scope)
        tools.addWidget(self.adaptive)
        self.test_btn = QPushButton("测试找图")
        self.test_btn.setToolTip("选择一个图片步骤，只报告位置，不执行点击或键盘操作")
        self.test_btn.clicked.connect(self._test_image)
        tools.addWidget(self.test_btn)
        self.test_timer = QTimer(self)
        self.test_timer.setSingleShot(True)
        self.test_timer.timeout.connect(self._report_test)
        tools.addStretch()
        self.key_status = QLabel()
        tools.addWidget(self.key_status)
        self.key_btn = QPushButton("快捷键设置…")
        self.key_btn.clicked.connect(self._edit_keys)
        tools.addWidget(self.key_btn)
        main_layout.addLayout(tools)

        # ── 任务列表（可滚动，支持拖拽排序）──────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        self.task_layout = QVBoxLayout()
        self.task_layout.addStretch()

        self.task_container = TaskContainer(self.rows, self.task_layout)
        self.task_container.setLayout(self.task_layout)
        scroll.setWidget(self.task_container)
        main_layout.addWidget(scroll)

        # ── 日志 ───────────────────────────────────────────────
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setMaximumHeight(120)
        main_layout.addWidget(QLabel("运行日志:"))
        main_layout.addWidget(self.log_area)

        # ── 初始化 ─────────────────────────────────────────────
        # 确保 configs_dir 存在
        os.makedirs(self.prefs["configs_dir"], exist_ok=True)
        self._update_dir_label()

        self._pending_hotkey = None
        self._hotkey_release_timer = QTimer(self)
        self._hotkey_release_timer.setInterval(20)
        self._hotkey_release_timer.timeout.connect(self._run_pending_hotkey)
        self.keys = GlobalKeys(int(self.winId()))

        # 扫描目录（不触发切换）
        self.scan_configs()

        # 自动加载上次配置
        last = self.prefs.get("last_config")
        if last and os.path.exists(last):
            self._load_file(last, silent=True)
            self._sync_config_tabs()
        else:
            self.add_row()  # 空白时默认一行

        # 全局安装事件过滤器：在非编辑状态下按 Tab / Shift+Tab 可在快速切换标签间循环跳转
        QApplication.instance().installEventFilter(self)

    def _refresh_scope(self):
        chosen = self.prefs.get("screen_scope", "all")
        self.scope.blockSignals(True)
        self.scope.clear()
        self.scope.addItem("全部屏幕 · 最佳匹配", "all")
        self.scope.addItem("仅主屏", "primary")
        self.scope.addItem("启动时鼠标所在屏", "cursor")
        try:
            for screen in monitors():
                self.scope.addItem(screen.label, screen.name)
        except OSError as exc:
            self.log(str(exc))
        if self.scope.findData(chosen) < 0:
            self.scope.addItem("指定屏幕已断开 · 请重选", chosen)
        self.scope.setCurrentIndex(self.scope.findData(chosen))
        self.scope.blockSignals(False)

    def _save_scope(self):
        self.prefs.update(screen_scope=self.scope.currentData(), adaptive=self.adaptive.isChecked())
        error = save_prefs(self.prefs)
        if error:
            self.log(f"⚠ 无法保存找图设置：{error}")

    def _finder(self):
        return ScreenFinder(self.scope.currentData(), self.adaptive.isChecked())

    def _test_image(self):
        choices = {}
        for index, row in enumerate(self.rows, 1):
            task = row.get_data()
            if task["type"] in IMAGE_TYPES and task["value"]:
                path = resolve_image_path(task["value"], self.current_json_path)
                choices[f"第 {index} 步 · {os.path.basename(path)}"] = path
        if not choices:
            QMessageBox.information(self, "测试找图", "当前配置还没有带截图的步骤。")
            return
        label, ok = QInputDialog.getItem(
            self, "测试找图（不点击）", "选好后窗口将最小化，2 秒后查找，请让目标按钮可见。",
            list(choices), 0, False)
        if ok:
            self._test_path = choices[label]
            self.start_btn.setEnabled(False)
            self.test_btn.setEnabled(False)
            self.showMinimized()
            self.test_timer.start(2000)

    def _report_test(self):
        try:
            hit = self._finder().find(load_template(self._test_path))
            result = match_description(hit) if hit else "未找到。请检查选屏、截图和缩放比例。"
        except Exception as exc:
            result = f"测试失败：{exc}"
        self.log(f"测试找图（未点击）：{result}")
        self.start_btn.setEnabled(True)
        self.test_btn.setEnabled(True)
        self.showNormal()

    def _refresh_keys(self):
        self._hotkey_release_timer.stop()
        self._pending_hotkey = None
        names = [os.path.basename(btn.property("config_path")) for btn in self.config_tab_buttons]
        self.bindings = build_bindings(names, self.prefs.get("shortcuts", {}))
        errors = self.keys.apply(self.bindings)
        current = self.bindings[CURRENT]
        hint = f"运行当前：{current}" if current else "运行当前：未绑定"
        self.start_btn.setToolTip(hint if CURRENT not in errors else errors[CURRENT])
        self.key_status.setText(f"⚠ {len(errors)} 个快捷键不可用" if errors else hint)
        self.key_status.setStyleSheet("color: #c13c32;" if errors else "")
        for name, reason in errors.items():
            self.log(f"⚠ {title(name)} · {self.bindings[name]}：{reason}")
        for btn, name in zip(self.config_tab_buttons, names):
            status = errors.get(name) or self.bindings[name] or "未绑定"
            btn.setToolTip(f"{btn.property('config_path')}\n快捷键：{status} · 按住拖动可排序")

    def _apply_keys(self, values):
        errors = self.keys.apply(values)
        if errors:
            self.keys.clear()
            return errors, ""
        updated = {**self.prefs.get("shortcuts", {}), **values}
        error = save_prefs({**self.prefs, "shortcuts": updated})
        if error:
            self.keys.clear()
            return {}, f"无法保存：{error}"
        self.prefs["shortcuts"] = updated
        return {}, ""

    def _edit_keys(self):
        self._hotkey_release_timer.stop()
        self._pending_hotkey = None
        self.keys.clear()
        try:
            dialog = ShortcutDialog(self, self.bindings, self.keys.errors, self._apply_keys)
            dialog.exec()
            dialog.deleteLater()
        finally:
            self._refresh_keys()

    # ──────────────────────────────────────────────────────────
    # 配置目录管理
    # ──────────────────────────────────────────────────────────

    def set_configs_dir(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择配置目录", self.prefs["configs_dir"]
        )
        if folder:
            self.prefs["configs_dir"] = folder
            save_prefs(self.prefs)
            os.makedirs(folder, exist_ok=True)
            self._update_dir_label()
            self.scan_configs()

    def _update_dir_label(self):
        d = self.prefs["configs_dir"]
        # 只显示末尾两级路径，避免太长
        parts = d.replace("\\", "/").rstrip("/").split("/")
        short = "/".join(parts[-2:]) if len(parts) >= 2 else d
        self.dir_label.setText(f"({short})")
        self.dir_label.setToolTip(d)

    def scan_configs(self):
        """扫描 configs_dir，重新生成快速切换标签按钮（不触发切换逻辑）"""
        self._tabs_updating = True

        for btn in self.config_tab_buttons:
            self.config_tab_group.removeButton(btn)
            self.config_tabs_layout.removeWidget(btn)
            btn.deleteLater()
        self.config_tab_buttons = []

        d = self.prefs["configs_dir"]
        if os.path.isdir(d):
            files = sorted(
                f for f in os.listdir(d) if f.lower().endswith(".json")
            )
            # 按上次保存的顺序排列，新增文件追加到末尾，已删除的文件自动跳过
            order = self.prefs.get("config_order", [])
            ordered_files = [f for f in order if f in files]
            ordered_files += [f for f in files if f not in ordered_files]

            for f in ordered_files:
                filepath = os.path.join(d, f)
                name = f[:-5] if f.lower().endswith(".json") else f
                btn = ConfigTabButton(name)
                btn.setCheckable(True)
                btn.setCursor(Qt.PointingHandCursor)
                btn.setProperty("config_path", filepath)
                btn.setToolTip(f"{filepath}\n（按住并拖动可调整顺序）")
                btn.setStyleSheet(_TAB_BTN_QSS)
                btn.toggled.connect(lambda checked, b=btn: self._on_config_tab_toggled(b, checked))
                self.config_tab_group.addButton(btn)
                self.config_tabs_layout.addWidget(btn)
                self.config_tab_buttons.append(btn)

        self._tabs_updating = False
        self._sync_config_tabs()
        self._refresh_scope()
        self._refresh_keys()

    def _save_config_order(self):
        """保存当前标签顺序，下次启动/刷新时按此顺序显示"""
        self.prefs["config_order"] = [
            os.path.basename(btn.property("config_path")) for btn in self.config_tab_buttons
        ]
        save_prefs(self.prefs)

    def _sync_config_tabs(self):
        """将标签按钮的选中态同步到 current_json_path"""
        self._tabs_updating = True
        for btn in self.config_tab_buttons:
            btn.setChecked(btn.property("config_path") == self.current_json_path)
        self._tabs_updating = False

    def _cycle_config_tab(self, direction: int):
        """按 Tab(direction=1) / Shift+Tab(direction=-1) 循环切换到相邻的快速切换标签"""
        if not self.config_tab_buttons:
            return
        checked_btn = self.config_tab_group.checkedButton()
        idx = self.config_tab_buttons.index(checked_btn) if checked_btn in self.config_tab_buttons else -1
        next_idx = (idx + direction) % len(self.config_tab_buttons)
        self.config_tab_buttons[next_idx].setChecked(True)
        self.config_tab_buttons[next_idx].setFocus()

    def _on_config_tab_toggled(self, btn, checked):
        if self._tabs_updating or not checked:
            return
        filepath = btn.property("config_path")
        if not filepath or filepath == self.current_json_path:
            return

        if self._is_dirty():
            reply = QMessageBox.question(
                self, "未保存的改动",
                "当前配置有未保存的改动，是否先保存？",
                QMessageBox.StandardButton.Save |
                QMessageBox.StandardButton.Discard |
                QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                self._sync_config_tabs()  # 恢复选中态
                return
            if reply == QMessageBox.StandardButton.Save:
                self._do_save()

        self._load_file(filepath, silent=True)
        self._sync_config_tabs()

    def eventFilter(self, obj, event):
        """全局按键过滤：非编辑状态下用 Tab / Shift+Tab 在快速切换标签间循环跳转"""
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Tab, Qt.Key_Backtab):
            if QApplication.activeWindow() is self and not isinstance(
                QApplication.focusWidget(), (QLineEdit, QTextEdit)
            ):
                if self.config_tab_buttons:
                    self._cycle_config_tab(1 if event.key() == Qt.Key_Tab else -1)
                    return True
        return super().eventFilter(obj, event)

    # ──────────────────────────────────────────────────────────
    # 脏数据检测
    # ──────────────────────────────────────────────────────────

    def _is_dirty(self) -> bool:
        if self.current_json_path is None:
            return bool(self.rows)
        try:
            disk_tasks, disk_skip_enabled, disk_skip_timeout = read_config(self.current_json_path)
            disk_tasks = relativize_tasks(disk_tasks, self.current_json_path)
            cur = self._build_config_dict()
            # 比较时用默认值补全磁盘上缺失的字段，避免新增字段导致误判脏数据
            TASK_DEFAULTS = {"stop_on_fail": False, "skip_timeout": None, "retry": 1}
            def normalize(task):
                t = dict(TASK_DEFAULTS)
                t.update(task)
                return t
            cur_tasks_norm = [normalize(t) for t in cur["tasks"]]
            disk_tasks_norm = [normalize(t) for t in disk_tasks]
            return (
                cur_tasks_norm != disk_tasks_norm
                or cur["skip_enabled"] != disk_skip_enabled
                or cur["skip_timeout_global"] != disk_skip_timeout
            )
        except Exception:
            return False

    # ──────────────────────────────────────────────────────────
    # 图片存储目录
    # ──────────────────────────────────────────────────────────

    def get_image_dir(self):
        if self.current_json_path:
            return os.path.join(os.path.dirname(self.current_json_path), "images")
        return os.path.join(_SCRIPT_DIR, "images")

    # ──────────────────────────────────────────────────────────
    # 行管理
    # ──────────────────────────────────────────────────────────

    def _refresh_indices(self):
        """刷新所有行的序号显示"""
        for i, row in enumerate(self.rows):
            row.index_label.setText(str(i + 1))

    def add_row(self, data=None):
        self.task_layout.takeAt(self.task_layout.count() - 1)
        row = TaskRow(self.task_layout, self.delete_row, self.get_image_dir)
        if data:
            row.set_data(data)
        self.rows.append(row)
        self.task_layout.addStretch()
        self._refresh_indices()

    def delete_row(self, row_widget):
        if row_widget in self.rows:
            self.rows.remove(row_widget)
            row_widget.deleteLater()
            self._refresh_indices()

    # ──────────────────────────────────────────────────────────
    # 配置存取
    # ──────────────────────────────────────────────────────────

    def _load_file(self, filepath: str, silent: bool = False):
        """内部加载逻辑，不弹成功提示（silent=True）。
        支持两种格式：
          旧格式: [task, ...]
          新格式: {"skip_enabled": bool, "skip_timeout_global": str, "tasks": [...]}
        """
        try:
            tasks, skip_enabled, skip_timeout_global = read_config(filepath)
            tasks = resolve_tasks(tasks, filepath)

            for row in self.rows:
                row.deleteLater()
            self.rows.clear()
            self.current_json_path = filepath

            # 同步跳过设置到 UI
            self.skip_btn.setChecked(skip_enabled)
            self._update_skip_btn_style()
            self.skip_timeout_global.setText(skip_timeout_global)

            for task in tasks:
                self.add_row(task)
            self.prefs["last_config"] = filepath
            save_prefs(self.prefs)
            self.setWindowTitle(
                f"不高兴就喝水 RPA — {os.path.basename(filepath)}"
            )
            if not silent:
                QMessageBox.information(self, "成功", f"成功导入 {len(tasks)} 条指令！")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"加载失败: {e}")

    def _build_config_dict(self) -> dict:
        """构建当前配置的完整字典（包含跳过设置）"""
        tasks = [row.get_data() for row in self.rows]
        tasks = relativize_tasks(tasks, self.current_json_path)
        return {
            "skip_enabled": self.skip_btn.isChecked(),
            "skip_timeout_global": self.skip_timeout_global.text() or "5",
            "tasks": tasks,
        }

    def _do_save(self):
        """静默保存到 current_json_path（已有路径时不弹对话框）"""
        if not self.current_json_path:
            self.save_config()
            return
        data = self._build_config_dict()
        try:
            with open(self.current_json_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存失败: {e}")

    def save_config(self):
        data = self._build_config_dict()
        if not data["tasks"]:
            QMessageBox.warning(self, "警告", "没有可保存的配置")
            return
        default_dir = self.prefs["configs_dir"]
        default_path = (
            self.current_json_path
            if self.current_json_path
            else os.path.join(default_dir, "新配置.json")
        )
        filename, _ = QFileDialog.getSaveFileName(
            self, "保存配置", default_path, "JSON Files (*.json);;Text Files (*.txt)"
        )
        if filename:
            try:
                with open(filename, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                self.current_json_path = filename
                self.prefs["last_config"] = filename
                save_prefs(self.prefs)
                self.setWindowTitle(
                    f"不高兴就喝水 RPA — {os.path.basename(filename)}"
                )
                if _same_path(os.path.dirname(filename), self.prefs["configs_dir"]):
                    self.scan_configs()
                else:
                    self._sync_config_tabs()
                QMessageBox.information(self, "成功", "配置已保存！")
            except Exception as e:
                QMessageBox.critical(self, "错误", f"保存失败: {e}")

    def load_config_any(self):
        """从任意位置导入 JSON（兼容旧的"导入配置"功能）"""
        if self._is_dirty():
            reply = QMessageBox.question(
                self, "未保存的改动",
                "当前配置有未保存的改动，是否先保存？",
                QMessageBox.StandardButton.Save |
                QMessageBox.StandardButton.Discard |
                QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                return
            if reply == QMessageBox.StandardButton.Save:
                self._do_save()

        filename, _ = QFileDialog.getOpenFileName(
            self, "导入配置", self.prefs["configs_dir"],
            "JSON Files (*.json);;Text Files (*.txt)"
        )
        if filename:
            dest = import_config_into_library(filename, self.prefs["configs_dir"])
            self._load_file(dest)
            self.scan_configs()

    def new_config(self):
        """新建空配置：询问保存 → 输入文件名 → 创建并切换"""
        if self._is_dirty():
            reply = QMessageBox.question(
                self, "未保存的改动",
                "当前配置有未保存的改动，是否先保存？",
                QMessageBox.StandardButton.Save |
                QMessageBox.StandardButton.Discard |
                QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                return
            if reply == QMessageBox.StandardButton.Save:
                self._do_save()

        configs_dir = self.prefs.get("configs_dir", _SCRIPT_DIR)
        name, ok = QInputDialog.getText(
            self, "新建配置", "请输入配置文件名（无需填写 .json 后缀）："
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        if not name.endswith(".json"):
            name += ".json"
        filepath = os.path.join(configs_dir, name)
        if os.path.exists(filepath):
            reply = QMessageBox.question(
                self, "文件已存在",
                f'"{name}" 已存在，是否覆盖（会清空内容）？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        # 写入空配置
        empty = {"skip_enabled": False, "skip_timeout_global": "5", "tasks": []}
        try:
            os.makedirs(configs_dir, exist_ok=True)
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(empty, f, indent=4, ensure_ascii=False)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"创建失败: {e}")
            return

        # 清空当前行、切换到新配置
        for row in self.rows:
            row.deleteLater()
        self.rows.clear()
        self.current_json_path = filepath
        self.skip_btn.setChecked(False)
        self._update_skip_btn_style()
        self.skip_timeout_global.setText("5")
        self.prefs["last_config"] = filepath
        save_prefs(self.prefs)
        self.setWindowTitle(f"不高兴就喝水 RPA — {name}")
        self.scan_configs()

    # ──────────────────────────────────────────────────────────
    # 任务执行
    # ──────────────────────────────────────────────────────────

    def start_task(self):
        if not self.start_btn.isEnabled():
            return
        tasks = []
        for row in self.rows:
            data = row.get_data()
            if not data["value"]:
                QMessageBox.warning(self, "警告", "请检查有空参数的指令！")
                return
            tasks.append(data)
        if not tasks:
            QMessageBox.warning(self, "警告", "请至少添加一条指令！")
            return

        self._start_tasks(tasks, self.skip_btn.isChecked(), self.skip_timeout_global.text())

    def _start_tasks(self, tasks, skip_enabled, skip_timeout, *, config_name=None):
        config_path = self.current_json_path
        if config_name:
            config_path = os.path.join(self.prefs["configs_dir"], config_name)
        tasks = resolve_tasks(tasks, config_path)
        try:
            finder = self._finder() if any(t.get("type") in IMAGE_TYPES for t in tasks) else None
        except (OSError, ValueError) as exc:
            self.log(f"⚠ 无法开始：{exc}")
            return
        self._hotkey_release_timer.stop()
        self._pending_hotkey = None
        self.log_area.clear()
        self.log(f"任务开始：{config_name}" if config_name else "任务开始...")
        if finder:
            self.log("找图范围：" + "、".join(s.label for s in finder.screens))
        self.start_btn.setEnabled(False)
        self.test_btn.setEnabled(False)
        self.key_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.add_btn.setEnabled(False)

        loop = self.loop_check.currentText() == "循环执行"
        try:
            default_skip_t = float(skip_timeout or "5")
        except ValueError:
            default_skip_t = 5.0
        self.worker = WorkerThread(self.engine, tasks, finder, loop,
                                   skip_enabled=skip_enabled,
                                   default_skip_timeout=default_skip_t)
        self.worker.log_signal.connect(self.log)
        self.worker.finished.connect(self.on_finished)
        if config_name is None or self.isActiveWindow():
            self.showMinimized()
        self.worker.start()

    def stop_task(self):
        self.engine.stop()
        self.log("正在停止...")

    def on_finished(self):
        self.start_btn.setEnabled(True)
        self.test_btn.setEnabled(True)
        self.key_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.add_btn.setEnabled(True)
        self.log("任务已结束")

    def log(self, msg):
        self.log_area.append(msg)

    def _on_skip_toggle(self):
        self._update_skip_btn_style()

    def _update_skip_btn_style(self):
        if self.skip_btn.isChecked():
            self.skip_btn.setText("⏭ 自动跳过: 开")
            self.skip_btn.setStyleSheet("background-color: #FF9800; color: white; font-weight: bold;")
        else:
            self.skip_btn.setText("⏭ 自动跳过: 关")
            self.skip_btn.setStyleSheet("")

    def _run_pending_hotkey(self):
        if self._pending_hotkey is None:
            self._hotkey_release_timer.stop()
            return
        filename, vk = self._pending_hotkey
        if any(ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000 for key in (0x10, 0x11, 0x12, vk)):
            return
        self._hotkey_release_timer.stop()
        self._pending_hotkey = None
        if not self.start_btn.isEnabled() or QApplication.activeModalWidget():
            return
        if filename == CURRENT:
            self.start_task()
            return
        try:
            filepath = os.path.join(self.prefs["configs_dir"], filename)
            tasks, skip_enabled, skip_timeout = read_config(filepath)
            if not tasks:
                raise ValueError("请至少添加一条指令")
            for index, task in enumerate(tasks, start=1):
                if task.get("type") not in CMD_TYPES_REV or task.get("value") in (None, ""):
                    raise ValueError(f"第 {index} 步的指令或参数无效")
        except (OSError, ValueError, TypeError) as e:
            self.log(f"⚠ 快捷键无法运行 {filename}：{e}")
            return
        self._start_tasks(tasks, skip_enabled, skip_timeout, config_name=filename)

    def nativeEvent(self, event_type, message):
        if event_type == b"windows_generic_MSG" and hasattr(self, "keys"):
            msg = ctypes.wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam in self.keys.active:
                if (self.start_btn.isEnabled() and self._pending_hotkey is None
                        and not QApplication.activeModalWidget()):
                    self._pending_hotkey = self.keys.active[msg.wParam]
                    self._hotkey_release_timer.start()
                return True, 0
        return super().nativeEvent(event_type, message)

    def closeEvent(self, event):
        self.test_timer.stop()
        self.keys.clear()
        self._hotkey_release_timer.stop()
        if self.worker and self.worker.isRunning():
            self.engine.stop()
            self.worker.quit()
            self.worker.wait()
        event.accept()


def main():
    # 让 Windows 任务栏使用自定义图标而非 python.exe 图标
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("waterRPA.app.1")

    app = QApplication(sys.argv)
    icon_path = os.path.join(_resource_dir(), "icon.svg")
    if not os.path.exists(icon_path):
        icon_path = os.path.join(_SCRIPT_DIR, "icon.svg")
    if os.path.exists(icon_path):
        from PySide6.QtGui import QIcon
        icon = QIcon(icon_path)
        app.setWindowIcon(icon)
    window = RPAWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
