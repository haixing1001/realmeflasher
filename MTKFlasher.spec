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
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

ROOT = os.path.abspath(".")

# ---------- 只读资源：按 Windows 实际运行需求精确收集 ----------
# Loader   : 仅打包 OPPO 9300_2 预设所需 DA（OPPO_MT6989_DA_2025.bin，1.28 MB），
#            剔除 52+ MB 通用 V5/V6/旧 preloader
# payloads : exploit / DA payload 二进制
# Windows  : Windows 专用 DLL
# Filesystem/bin / Setup : 上游辅助
datas = []
oppo_da = os.path.join(ROOT, "mtkclient", "Loader", "OPPO_MT6989_DA_2025.bin")
if os.path.isfile(oppo_da):
    datas.append((oppo_da, "mtkclient/Loader"))

for sub in (
    "mtkclient/payloads",
    "mtkclient/Windows",
    "mtkclient/Library/Filesystem/bin",
    "mtkclient/Setup",
):
    src = os.path.join(ROOT, sub)
    if os.path.isdir(src):
        datas.append((src, sub))

# helper 包仅按目标平台收集：
#   Windows 下排除 24.88 MB 的 partition_tools_linux/
packer_root = os.path.join(ROOT, "oplus_super_packer")
if os.path.isdir(packer_root):
    for entry in os.listdir(packer_root):
        full = os.path.join(packer_root, entry)
        if os.path.isfile(full):
            datas.append((full, "oplus_super_packer"))
    tools_sub = "partition_tools" if sys.platform.startswith("win") else "partition_tools_linux"
    tools_dir = os.path.join(packer_root, tools_sub)
    if os.path.isdir(tools_dir):
        datas.append((tools_dir, f"oplus_super_packer/{tools_sub}"))

# payload_dumper / mtk_gpt 是被 import 的包，收它们声明的包数据（如有）
datas += collect_data_files("payload_dumper")
datas += collect_data_files("mtk_gpt")

# 前端资源（截图 / hero 等）；体积小，一起带上
assets_dir = os.path.join(ROOT, "assets")
if os.path.isdir(assets_dir):
    datas.append((assets_dir, "assets"))

# LK 补丁：vendored lkpatcher/liblk/pyasn1（ui.lk_patch 用 sys.path 动态加载，须显式打包）
vendor_dir = os.path.join(ROOT, "vendor")
if os.path.isdir(vendor_dir):
    datas.append((vendor_dir, "vendor"))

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
# 分区表导出（scatter）：方法内相对导入，显式声明确保打包收录
hiddenimports += ["ui.scatter_export", "ui.official_scatter", "ui.yaml_scatter_to_xml", "ui.lk_patch"]
# LK 补丁 vendored 包（sys.path 动态加载，静态分析覆盖不到）
hiddenimports += ["lkpatcher", "lkpatcher.patcher", "lkpatcher.config", "lkpatcher.exceptions",
                  "lkpatcher.cert_bypass",
                  "liblk", "liblk.image", "liblk.exceptions", "liblk.constants",
                  "liblk.structures", "liblk.structures.header", "liblk.structures.partition",
                  "liblk.structures.certificate",
                  "pyasn1", "pyasn1.codec", "pyasn1.codec.der", "pyasn1.codec.der.decoder",
                  "pyasn1.codec.der.encoder", "pyasn1.error", "pyasn1.type", "pyasn1.type.univ"]

a = Analysis(
    ["main.py"],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "Crypto",
        "pygments",
        "setuptools",
        "pkg_resources",
        "unittest",
        "tkinter",
        "pytest",
        "_pytest",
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
        "PySide6.QtTest",
        "PySide6.QtDesigner",
        "PySide6.QtHelp",
        "PySide6.QtPrintSupport",
        "PySide6.QtSql",
    ],
    cipher=block_cipher,
)

# ---------- 过滤 PySide6 插件带入的无用 C++ DLL / 多国语言包 ----------
_DROP_BINARY_FRAGMENTS = (
    "pyside6/opengl32sw.dll",
    "pyside6/qt6pdf",
    "pyside6/qt6quick",
    "pyside6/qt6qml",
    "pyside6/qt6virtualkeyboard",
    "pyside6/qt6opengl",
    "pyside6/qtopengl",
    "pyside6/qt6shadertools",
    "pyside6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
    "pyside6/plugins/imageformats/qpdf.dll",
    "pyside6/plugins/platforms/qdirect2d.dll",
    "pyside6/plugins/platforms/qminimal.dll",
    "pyside6/plugins/sqldrivers/",
    "pyside6/plugins/tls/",
)


def _keep_toc_entry(entry) -> bool:
    dest = entry[0].replace("\\", "/").lower()
    if any(frag in dest for frag in _DROP_BINARY_FRAGMENTS):
        return False
    if "pyside6/translations/" in dest:
        return dest.endswith(("_zh_cn.qm", "_en.qm"))
    return True


a.binaries = [item for item in a.binaries if _keep_toc_entry(item)]
a.datas = [item for item in a.datas if _keep_toc_entry(item)]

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
