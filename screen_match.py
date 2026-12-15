"""在 Windows 物理像素坐标中选屏和匹配，避免混用 Qt 逻辑坐标。"""
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import ImageGrab


@dataclass(frozen=True)
class Monitor:
    name: str
    rect: tuple[int, int, int, int]
    primary: bool

    @property
    def label(self):
        l, t, r, b = self.rect
        number = self.name.split("DISPLAY")[-1]
        role = " · 主屏" if self.primary else ""
        return f"屏幕 {number} · {r-l}×{b-t}{role}"


@dataclass(frozen=True)
class Match:
    monitor: Monitor
    x: int
    y: int
    score: float
    scale: float


class _MonitorInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("screen", wt.RECT), ("work", wt.RECT),
                ("flags", wt.DWORD), ("device", wt.WCHAR * 32)]


def monitors():
    result = []
    user32 = ct.windll.user32

    @ct.WINFUNCTYPE(wt.BOOL, wt.HANDLE, wt.HDC, ct.POINTER(wt.RECT), wt.LPARAM)
    def collect(handle, dc, rect, data):
        info = _MonitorInfo()
        info.size = ct.sizeof(info)
        if not user32.GetMonitorInfoW(wt.HANDLE(handle), ct.byref(info)):
            return False
        r = info.screen
        result.append(Monitor(info.device, (r.left, r.top, r.right, r.bottom),
                              bool(info.flags & 1)))
        return True

    if not user32.EnumDisplayMonitors(None, None, collect, 0) or not result:
        raise OSError("无法读取显示器列表，请检查 Windows 显示设置")
    return sorted(result, key=lambda screen: screen.name)


def virtual_bounds():
    x, y, w, h = (ct.windll.user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    return x, y, x + w, y + h


def cursor_position():
    pt = wt.POINT()
    if not ct.windll.user32.GetCursorPos(ct.byref(pt)):
        raise OSError("无法读取鼠标位置")
    return pt.x, pt.y


def selected_screens(screens, scope):
    if scope == "all":
        return screens
    if scope == "cursor":
        x, y = cursor_position()
        for screen in screens:
            l, t, r, b = screen.rect
            if l <= x < r and t <= y < b:
                return [screen]
    else:
        for screen in screens:
            if screen.name == scope or (scope == "primary" and screen.primary):
                return [screen]
    raise ValueError("指定屏幕不可用，请重新选择找图范围")


def load_template(path):
    from PIL import Image
    with Image.open(path) as image:
        template = np.asarray(image.convert("L"))
    if template.min() == template.max():
        raise ValueError("截图只有一种灰度，无法可靠定位，请包含按钮文字或图标")
    return template


# 兼顾从高缩放屏截取的图片与低缩放屏截取的图片。
_SCALES = (0.8, 1.25, 2/3, 1.5, 5/6, 1.2, 4/7, 1.75, 0.5, 2.0)


class ScreenFinder:
    def __init__(self, scope="all", adaptive=False):
        self.layout = monitors()
        # 一次任务只确定一次鼠标所在屏，后续鼠标移动不改变范围。
        self.screens = selected_screens(self.layout, scope)
        self.adaptive = adaptive
        self.bounds = virtual_bounds()

    def find(self, template, threshold=0.8):
        if self.layout != monitors() or self.bounds != virtual_bounds():
            raise RuntimeError("显示器布局已变化，请重新运行任务")
        x0, y0, x1, y1 = self.bounds
        with ImageGrab.grab(all_screens=True) as shot:
            if shot.size != (x1 - x0, y1 - y0):
                raise RuntimeError("截图尺寸与桌面不一致，已停止点击，请检查显示缩放")
            gray = np.asarray(shot.convert("L"))
        regions = []
        for screen in self.screens:
            l, t, r, b = screen.rect
            regions.append((screen, gray[t-y0:b-y0, l-x0:r-x0]))

        hit = self._best(template, regions, (1.0,), threshold)
        if hit is None and self.adaptive:
            hit = self._best(template, regions, _SCALES, threshold)
        return hit

    @staticmethod
    def _best(template, regions, scales, threshold):
        best = None
        h, w = template.shape
        seen = set()
        for scale in scales:
            size = round(w * scale), round(h * scale)
            if min(size) < 2 or size in seen:
                continue
            seen.add(size)
            sample = template
            if scale != 1:
                interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
                sample = cv2.resize(template, size, interpolation=interpolation)
                if sample.min() == sample.max():
                    continue
            for screen, region in regions:
                if size[0] > region.shape[1] or size[1] > region.shape[0]:
                    continue
                scores = cv2.matchTemplate(region, sample, cv2.TM_CCOEFF_NORMED)
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score >= threshold and (best is None or score > best.score):
                    best = Match(screen, screen.rect[0] + x + size[0] // 2,
                                 screen.rect[1] + y + size[1] // 2, score, scale)
        return best
