# -*- coding: utf-8 -*-
"""MTKFlasher 运行环境常量：路径、进程窗口标志。

分层结构：
    ROOT   项目根 MTKFlasher/（含 mtk.py、mtkclient/、data/、ui/）
    WORK   子进程工作目录 / 输出目录（ROOT/data）
"""
import os
import subprocess
import sys

_FROZEN = getattr(sys, "frozen", False)

if _FROZEN:
    # 打包运行（PyInstaller）：exe 本身就是入口（main.py 的逻辑也编进 exe），
    # data 作为 exe 的同级目录 —— 稳定、可写、绝不在 _MEIPASS 临时缓存里。
    # onefile 会让每个 mtk 子进程重新解压到临时目录（data 会被清），故打包用 onedir。
    BASE = os.path.dirname(sys.executable)
    ROOT = BASE
    # 只读资源（Loader/payloads 等）由 PyInstaller 解压到 _MEIPASS（onedir 下是稳定的 _internal/）
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ROOT = BASE
    RES = ROOT

MTK_PY = os.path.join(RES, "mtk.py")

# super_page 用 `[<python>, oplus_super_packer.py, ...]` 起子进程。源码下用当前解释器；
# 冻结下 sys.executable 是 MTKFlasher.exe（跑不了 .py），改用 PyInstaller onedir 打包时
# 附带的 python.exe（位于 _MEIPASS 根，与 _internal 同级）。
if _FROZEN:
    PYTHON_EXE = os.path.join(RES, "python.exe") if os.name == "nt" else os.path.join(RES, "python")
else:
    PYTHON_EXE = sys.executable

# 数据输出目录（读出的分区/日志落这里，不污染程序目录；打包时定位到 exe 旁）
WORK = os.path.join(BASE, "data")
DIR_READ = os.path.join(WORK, "read")
DIR_LOG = os.path.join(WORK, "logs")

# Windows 下隐藏子进程控制台窗口；非 Windows 传空即可
if os.name == "nt":
    CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW
    STARTUPINFO = subprocess.STARTUPINFO()
    STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
else:
    CREATE_NO_WINDOW = 0
    STARTUPINFO = None


def ensure_dirs():
    for d in (WORK, DIR_READ, DIR_LOG):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


# DA / Auth 资源目录：mtkclient 把自带 loader 放在 <RES>/mtkclient/Loader/
LOADER_DIR = os.path.join(RES, "mtkclient", "Loader")


def _find_one(patterns):
    """在 Loader 目录按文件名关键字模糊匹配，返回第一个命中的绝对路径。"""
    try:
        if not os.path.isdir(LOADER_DIR):
            return ""
        names = os.listdir(LOADER_DIR)
        for pat in patterns:
            for n in names:
                if pat.lower() in n.lower():
                    p = os.path.join(LOADER_DIR, n)
                    if os.path.isfile(p):
                        return p
    except Exception:
        pass
    return ""


def autodetect_da():
    """自动探测 DA loader：优先 OPLUS/机型专用 DA，其次 AllInOne 通用 DA。"""
    return _find_one(["OPLUS_DA", "oplus_da", "AllInOne_DA", "allinone_da"])


def autodetect_auth():
    """自动探测 SLA/DAA 认证文件（mt6991 等机型握手必需）。"""
    return _find_one(["OPLUS_mt6991.auth", ".auth"])


# 机型连接预设：(id, 显示名称, DA 文件名, Auth 文件名, 连接模式 usb/com, 跳过 ME_ID)
CONNECTION_PRESETS = (
    {
        "id": "oplus_mt6991",
        "label": "OPLUS MT6991 / 天玑 9400（默认 WinUSB）",
        "da": "OPLUS_DA_mt6991.bin",
        "auth": "OPLUS_mt6991.auth",
        "mode": "usb",
        "skip_meid": True,
    },
    {
        "id": "oppo_mt6989_pl_2023",
        "label": "OPPO MT6989 / 天玑 9300（Preloader COM · 2023 DA / 支持 HeapBait）",
        "da": "OPPO_MT6989_DA_2023.bin",
        "auth": "",
        "mode": "com",
        "skip_meid": True,
    },
    {
        "id": "oppo_mt6989_pl_2025",
        "label": "OPPO MT6989 / 天玑 9300（Preloader COM · 2025 新版 DA）",
        "da": "OPPO_MT6989_DA_2025.bin",
        "auth": "",
        "mode": "com",
        "skip_meid": True,
    },
    {
        "id": "oppo_mt6989_brom",
        "label": "OPPO MT6989 / 天玑 9300（BROM COM · 2023 DA + Auth）",
        "da": "OPPO_MT6989_DA_2023.bin",
        "auth": "OPPO_MT6989_BROM.auth",
        "mode": "com",
        "skip_meid": True,
    },
)


def _resolve_loader_file(filename):
    """把 Loader 目录下的文件名解析成存在的绝对路径；未提供或不存在时返回空串。"""
    if not filename or not os.path.isdir(LOADER_DIR):
        return ""
    path = os.path.join(LOADER_DIR, filename)
    return path if os.path.isfile(path) else ""


def resolve_preset(preset_id):
    """根据预设 id 解析出完整连接参数（不存在的引导文件返回空串）。"""
    for item in CONNECTION_PRESETS:
        if item["id"] == preset_id:
            return {
                "id": item["id"],
                "label": item["label"],
                "da": _resolve_loader_file(item["da"]),
                "auth": _resolve_loader_file(item["auth"]),
                "mode": item["mode"],
                "skip_meid": bool(item["skip_meid"]),
            }
    return None
