# waterRPA-GUI

Windows 桌面可视化 RPA：用截图匹配按钮，再按步骤点击、输入、等待。

本仓库是在 [unfiled0/waterRPA](https://github.com/unfiled0/waterRPA) 上继续改的图形界面版，**继续使用 MIT 许可证**。请保留 `LICENSE` 里的原作者版权声明。

## 功能

- 步骤列表：单击 / 双击 / 右键 / 输入 / 等待 / 滚轮 / 组合键 / 悬停 / 截图
- 快速切换栏：配置保存在程序旁边的 `configs` 后，下次打开仍在标签上
- 导入任意 JSON 时，会连同用到的截图复制进 `configs`
- 全局快捷键（窗口最小化后仍可用），可在「快捷键设置」里自定义
- 多屏找图：默认比较所有屏幕的最高匹配度；也可只搜主屏、指定屏或启动时鼠标所在屏
- 可选「适应缩放」：原图找不到时再试常见缩放比例
- `python pack.py` 可打成单文件 exe（约 100MB 量级，不含业务配置）

## 运行

需要 Windows，以及 Python 3.11+。

```bat
pip install -r requirements.txt
启动waterRPA.bat
```

或：

```bat
python waterRPA_GUI.py
```

配置和截图请放在程序目录下的 `configs/`（截图一般在 `configs/images/`）。本仓库**不包含**任何个人业务流程或截图。

## 快捷键默认值

| 作用 | 组合键 |
| --- | --- |
| 运行当前标签 | Ctrl+Shift+F8 |
| 运行 `比对.json`（文件存在时） | Ctrl+Shift+G |
| 运行 `盖章.json`（文件存在时） | Ctrl+Alt+G |

没有对应文件就不会注册该键。可在界面里改键、清除或恢复默认。

## 双屏

默认搜全部屏幕并点匹配度最高的位置。两块屏上有相似按钮时，请改成指定目标屏，并用「测试找图」先确认（只报告位置，不点击）。

若分辨率或 Windows 缩放和截图时不一致，可打开「适应缩放」；仍对不上请在目标机器上重新截图。

## 打包

```bat
pip install pyinstaller
python pack.py
```

生成单文件 exe。不要把正在运行的 exe 覆盖掉。业务 JSON 不会打进仓库；本地若有 `configs` 里的预设，打包脚本才会复制到发布目录。

## 协议

MIT。原作版权归 [unfiled0](https://github.com/unfiled0/waterRPA)，后续修改版权见 `LICENSE`。
