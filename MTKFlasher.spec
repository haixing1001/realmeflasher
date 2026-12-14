# -*- mode: python ; coding: utf-8 -*-
"""MTKFlasher 打包配置（PyInstaller onedir）。

为什么用 onedir 而不是 onefile：
    worker.py 冻结时以 `[exe, --mtk, ...]` 重启自身跑引擎子进程。onefile 会让
    每个子进程都重新解压一遍整个包到 _MEIPASS 临时缓存（慢、且缓存会被清）。
    onedir 只解压一次到固定的 _internal/，exe 旁边再放一个可写的 data/。

data/ 绝不 add-data：
    data/ 是运行时由 ui.config.ensure_dirs() 创建的可写目录（读出的分区、日志），
    config.py 冻结分支把它定位到 exe 旁边，所以它天然不在缓存里、也不会被覆盖。
    这里只打包【只读资源】。
"""
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

ROOT = os.path.abspath(".")

# ---------- 只读资源：mtkclient 运行时按相对路径读取的目录 ----------
# Loader   : DA / Auth / preloader（autodetect_da / autodetect_auth 按文件名扫描）
# payloads : exploit / DA payload 二进制
# Windows  : Windows 专用 DLL
# Filesystem/bin : FUSE 挂载辅助
# Setup    : 上游附带
datas = []
for sub in (
    "mtkclient/Loader",
    "mtkclient/payloads",
    "mtkclient/Windows",
    "mtkclient/Library/Filesystem/bin",
    "mtkclient/Setup",
):
    src = os.path.join(ROOT, sub)
    if os.path.isdir(src):
        datas.append((src, sub))

# helper 包整体作为数据目录打包：
#   oplus_super_packer  无 __init__.py，super_page 以「python oplus_super_packer.py」
#                       起子进程跑，必须整目录（含 .py + partition_tools*）落盘
datas.append((os.path.join(ROOT, "oplus_super_packer"), "oplus_super_packer"))

# payload_dumper / mtk_gpt 是被 import 的包，收它们声明的包数据（如有）
datas += collect_data_files("payload_dumper")
datas += collect_data_files("mtk_gpt")

# 前端资源（截图 / hero 等）；体积小，一起带上
assets_dir = os.path.join(ROOT, "assets")
if os.path.isdir(assets_dir):
    datas.append((assets_dir, "assets"))

# CI 生成的版本与依赖指纹文件（运行期位于 _internal/version.json）
version_json = os.path.join(ROOT, "version.json")
if os.path.isfile(version_json):
    datas.append((version_json, "."))

hiddenimports = []
# helper 包的子模块（动态 import / 子进程脚本，PyInstaller 静态分析可能漏）
hiddenimports += collect_submodules("payload_dumper")
hiddenimports += collect_submodules("mtk_gpt")
hiddenimports += collect_submodules("mtkclient")
# GUI 侧动态 import
hiddenimports += ["mtk"]

a = Analysis(
    ["main.py"],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineQuick",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DExtras",
        "PySide6.Qt3DAnimation",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtQuick",
        "PySide6.QtQuickWidgets",
        "PySide6.QtQuick3D",
        "PySide6.QtQuickControls2",
        "PySide6.QtQml",
    ],
    cipher=block_cipher,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,          # onedir：二进制/资源进 _internal，不塞进 exe
    name="MTKFlasher",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                      # 关 UPX：避免误压 libusb/pywin32 等被报毒/损坏
    console=False,                  # GUI 程序，不弹控制台
    icon=os.path.join(ROOT, "mtkclient", "icon.ico") if os.path.exists(
        os.path.join(ROOT, "mtkclient", "icon.ico")) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="MTKFlasher",
)
