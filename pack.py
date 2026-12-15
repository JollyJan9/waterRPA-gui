"""把 waterRPA 打包成单文件 exe。本地若有 configs 里的预设 JSON 才会一并复制。"""
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "waterRPA"
RELEASE_DIR = os.path.join(ROOT, "release", APP_NAME + "-lite")
DEFAULT_CONFIGS = ["比对.json", "比对2k.json", "盖章.json", "盖章 2k.json"]
IMAGE_TYPES = {1.0, 2.0, 3.0, 8.0}


def collect_presets():
    images = {}
    configs = {}
    for name in DEFAULT_CONFIGS:
        path = os.path.join(ROOT, "configs", name)
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        configs[name] = data
        for task in data.get("tasks", []):
            if task.get("type") not in IMAGE_TYPES:
                continue
            value = str(task.get("value", "")).replace("/", os.sep)
            if not value:
                continue
            full = value if os.path.isabs(value) else os.path.normpath(os.path.join(ROOT, "configs", value))
            if not os.path.isfile(full):
                raise FileNotFoundError(f"配置 {name} 引用的图片不存在: {full}")
            basename = os.path.basename(full)
            previous = images.setdefault(os.path.normcase(basename), full)
            if not os.path.samefile(previous, full):
                raise ValueError(f"不同的截图文件重名，请先改名：{basename}")
            task["value"] = "images/" + basename
    return configs, images.values()


def make_icon_ico():
    """把小青蛙 SVG 转成 Windows 能用的 .ico，供 exe 文件图标使用。"""
    svg_path = os.path.join(ROOT, "icon.svg")
    ico_path = os.path.join(ROOT, "icon.ico")
    if not os.path.exists(svg_path):
        return None
    from PySide6.QtWidgets import QApplication
    from PySide6.QtSvg import QSvgRenderer
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtCore import Qt, QBuffer, QByteArray, QIODevice
    from PIL import Image
    import io

    app = QApplication.instance() or QApplication([])
    renderer = QSvgRenderer(svg_path)
    sizes = [16, 32, 48, 64, 128, 256]
    pil_images = []
    for size in sizes:
        image = QImage(size, size, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        qbytes = QByteArray()
        buffer = QBuffer(qbytes)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        buffer.close()
        pil_images.append(Image.open(io.BytesIO(bytes(qbytes))).convert("RGBA"))
    pil_images[-1].save(
        ico_path,
        format="ICO",
        sizes=[(s, s) for s in sizes],
        append_images=pil_images[:-1],
    )
    print("已生成图标:", ico_path)
    return ico_path


def build_exe(release):
    svg_path = os.path.join(ROOT, "icon.svg")
    ico_path = make_icon_ico()
    add_data = f"{svg_path}{os.pathsep}." if os.path.exists(svg_path) else None
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", APP_NAME,
        "--distpath", release,
        # 让 PyInstaller 的 Qt hooks 按实际引用收集，不带 WebEngine、QML 等整套插件。
        "--hidden-import", "PySide6.QtSvg",
        "--log-level", "WARN",
        os.path.join(ROOT, "waterRPA_GUI.py"),
    ]
    if ico_path:
        cmd.extend(["--icon", ico_path])
    if add_data:
        cmd.extend(["--add-data", add_data])
    print("运行:", " ".join(cmd))
    subprocess.check_call(cmd, cwd=ROOT)


def export_presets(release, configs, images):
    images_dir = os.path.join(release, "configs", "images")
    os.makedirs(images_dir, exist_ok=True)

    for name, data in configs.items():
        with open(os.path.join(release, "configs", name), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
    for img in images:
        shutil.copy2(img, os.path.join(images_dir, os.path.basename(img)))


def make_release(release, configs, images):
    export_presets(release, configs, images)
    names = list(configs) if configs else []
    prefs = {
        "configs_dir": "configs",
        "last_config": names[0] if names else None,
        "config_order": names,
    }
    with open(os.path.join(release, "prefs.json"), "w", encoding="utf-8") as f:
        json.dump(prefs, f, indent=4, ensure_ascii=False)

    readme = os.path.join(release, "使用说明.txt")
    with open(readme, "w", encoding="utf-8") as f:
        f.write(
            "将 waterRPA.exe 放在有写权限的文件夹内，双击即可，无需安装 Python。\n"
            "只发 EXE 可自行建流程；要使用预设，请一起复制 configs（含 images）。\n"
            "升级前关闭旧版，只替换 EXE，保留自己的 prefs.json 和 configs。\n\n"
            "若发布目录带有 configs，可直接使用其中的预设；否则请自行新建或导入。\n"
            "Ctrl+Shift+F8 运行当前标签；Ctrl+Shift+G 运行「比对」，Ctrl+Alt+G 运行「盖章」。\n"
            "仅注册已有的配置。通过「快捷键设置」可为 2k 或其他标签录入、修改或清除全局快捷键。\n"
            "如果快捷键被占用，请检查旧版本是否仍在运行，或换一个组合键。\n\n"
            "默认比较所有屏幕的匹配度。多个屏幕有相似按钮时，建议指定目标屏，再用「测试找图」确认。\n"
            "仅图片点击和悬停按选屏定位，键盘输入仍发送到前台窗口。\n"
            "找不到按钮可启用「适应缩放」，尝试常见尺寸；可能更慢。仍不匹配请在目标机重新截图。\n"
        )
    print("发布目录:", release)


def main():
    configs, images = collect_presets()
    # 直接输出到新目录，避免覆盖运行中的 EXE 或清空用户配置。
    release = RELEASE_DIR
    index = 1
    while os.path.exists(release):
        index += 1
        release = f"{RELEASE_DIR}-{index}"
    build_exe(release)
    make_release(release, configs, images)
    print("完成")


if __name__ == "__main__":
    main()
