#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MTKFlasher 入口。

用法：
    python main.py            # 启动图形界面
    python main.py --selftest # 无界面，跑解析器冒烟测试（CI / 验证用）
"""
import os
import random
import sys

# 拒绝 UAC 提权后置 True，待主窗口起来在界面提示
_ADMIN_DECLINED = False


def _ensure_admin():
    """Windows 下自动请求管理员权限（UAC）。

    libusb 打开 MTK 裸 USB 设备在 Windows 通常需要管理员权限。已是管理员、
    非 Windows、带 --no-elevate / --selftest 时跳过。用户拒绝 UAC 时不退出：
    置 _ADMIN_DECLINED 标志继续运行，待主窗口起来在界面弹提示。
    仅 Windows 生效（Linux 靠 udev 规则 + 用户组）。
    """
    global _ADMIN_DECLINED
    if (os.name != "nt" or "--no-elevate" in sys.argv or "--selftest" in sys.argv
            or "--mtk" in sys.argv):
        return
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            return
    except Exception:
        return
    # 组装提权重启参数：源码运行 -> python "绝对 main.py" [原参数]；冻结 exe -> "<exe>" [原参数]
    if getattr(sys, "frozen", False):
        target, params = sys.executable, sys.argv[1:]
    else:
        target, params = sys.executable, [os.path.abspath(sys.argv[0])] + sys.argv[1:]
    quoted = " ".join('"%s"' % p for p in params)
    ret = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", target, quoted, os.getcwd(), 1)  # SW_SHOWNORMAL
    if ret > 32:            # 成功启动提权进程 -> 当前非特权实例退出
        sys.exit(0)
    # 走到这 = 用户拒绝 UAC（ret <= 32）或提权失败：不退出，标记后在主界面提示
    _ADMIN_DECLINED = True


def _warn_not_admin(win):
    """主界面右上角非阻塞提示：当前无管理员权限，USB 可能打不开。"""
    from ui.fluent import notify_warning
    notify_warning(
        win,
        "未以管理员身份运行",
        "Windows 下访问 MTK USB 设备通常需要管理员权限，当前可能无法连接设备。"
        "请右键以管理员身份重新运行，或用命令行参数 --no-elevate 关闭此提权提示。")


def _maybe_easter_egg(win):
    """Windows 限定彩蛋：默认 5% 几率弹出「建议安装 Arch Linux」。

    纯趣味，不影响任何刷机逻辑。「是 / 绝对是」打开 Arch Wiki 安装指南，
    「否」温和关闭。仅 Windows 出现（本软件在 Linux 下开发），非 Windows 直接返回。

    测试旁路（开发调试时 5% 难以命中）：环境变量 MTKFLASHER_EGG
        =1      强制显示（跳过 Windows 与 5% 随机判定，任何平台都能预览）
        =0      强制隐藏（即使 Windows 命中随机也不弹）
        未设置   走默认：仅 Windows + 5% 随机
    """
    egg = os.environ.get("MTKFLASHER_EGG")
    if egg == "0":
        return
    if egg != "1":
        # 未强制：仅 Windows + 5% 随机
        if os.name != "nt" or random.random() > 0.05:
            return
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices
    from qfluentwidgets import PrimaryPushButton
    from ui.fluent import MessageBox

    box = MessageBox("彩蛋", (
        "检测到您正在使用非自由的 Windows 操作系统。由于本软件在 Linux 下开发，"
        "Windows 可能存在兼容性问题。为了保证您的刷机体验，建议您立即安装 Arch Linux。"
        "是否为您打开 Arch Wiki 安装指南？（本弹窗 5% 几率出现）"), win)

    wiki = "https://wiki.archlinux.org/title/Installation_guide"
    yes = box.yesButton
    yes.setText("是")
    # 中间按钮「绝对是」：MessageBox 只有内建 yes/cancel，手动插进 buttonLayout 中间。
    definitely = PrimaryPushButton("绝对是", box.buttonGroup)
    box.buttonLayout.insertWidget(1, definitely, 1)   # 索引 1 = yes 与 cancel 之间
    no = box.cancelButton
    no.setText("否")

    def _open_wiki():
        QDesktopServices.openUrl(QUrl(wiki))

    yes.clicked.connect(_open_wiki)
    definitely.clicked.connect(_open_wiki)
    box.exec()


def selftest():
    """无界面自检：验证解析器对 mtkclient 真实输出的解析。"""
    from ui import session as sess

    sample = """
PreLoader VCOM detected
Device detected
HW code: 0x1234
HW subcode: 0x5678
HW Ver: 0x0202
SW Ver: 0x0001
Target config: 0x5
SBC enabled: True
DAA enabled: True
CPU: MT6893 (ABCD)
Uploading stage 1
DA Stage 1 successfully loaded
Uploading stage 2
Successfully booted to stage 2
SLA Signature was accepted
GPT Table:
-------------
boot       Offset 0x0000000000040000, Length 0x0000000001000000, Flags 0x00000000, UUID abcd-1234, Type basic data partition
system     Offset 0x0000000001400000, Length 0x0000000010000000, Flags 0x00000000, UUID ef01-5678, Type basic data partition
userdata   Offset 0x0000000011400000, Length 0x0000001000000000, Flags 0x00000004, UUID 9999-0000, Type basic data partition
Total disk size:0x0000001200000000, sectors:0x0000000009000000
Writing data progress: 12.5 %
"""
    s = sess.Session("connect")
    events = s.feed(sample)
    s.finish(0)

    dev = s.device
    parts = list(s.partition_meta.keys())
    print("设备:", s.summary())
    print("分区数:", s.partition_count, parts)
    print("disk:", dev["disk"], "sectors:", s.total_sectors, "sector_size:", s.sector_size)
    print("步骤:", [(x["key"], x["status"]) for x in s.step_rows()])
    pct = [e for e in events if e["type"] == "progress"]
    print("进度事件:", pct)
    assert dev["chip"].startswith("MT6893"), dev["chip"]
    assert dev["hwcode"] == "0x1234"
    assert s.partition_count == 3, s.partition_count
    assert s.total_sectors == 0x9000000
    assert s.sector_size == 512, s.sector_size
    assert s.partition_meta["boot"]["offset"] == 0x40000
    assert s.partition_meta["system"]["size"] == 0x10000000
    statuses = {x["key"]: x["status"] for x in s.step_rows()}
    for k in ("handshake", "target", "da1", "da2", "sla", "gpt"):
        assert statuses[k] == "ok", (k, statuses[k])
    assert pct and pct[-1]["value"] == 12, pct
    print("\n[SELFTEST] 全部通过")


def _setup_native_dialog_platformtheme():
    """让 Linux 下文件框弹出桌面原生对话框（KDE→KDE 原生、GNOME→portal）。

    pip 装的 PySide6 自带一套 Qt，它的 platformthemes 目录只有 gtk3 和
    xdgdesktopportal，没有 KDE 插件；系统 /usr/lib/qt6 里的
    KDEPlasmaPlatformTheme6.so 对它不可见（PySide6 PluginsPath 不含系统 qt6 目录）。
    所以即便装了 kdeplatformtheme、即便 AA_DontUseNativeDialogs=False"允许原生"，
    Qt 也找不到 KDE platformtheme，只能静默回退到非原生 Qt 框（吃 parent 链透明
    QSS => 黑底黑字）。
    """
    import glob
    import os
    import sys
    if sys.platform != "linux":
        return
    if os.environ.get("QT_QPA_PLATFORMTHEME"):
        return  # 用户已显式指定
    os.environ["QT_QPA_PLATFORMTHEME"] = "xdgdesktopportal"


def main():
    # Windows 无控制台打包态 / cp1252 环境下重定向输出中文时避免 UnicodeEncodeError
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    # 冻结运行时，worker 以 `MTKFlasher.exe --mtk <args>` 重启自身来跑引擎子进程。
    # 必须最先分流（否则会又起一个 GUI）：剥掉 --mtk，把余下参数交给 vendored mtk 引擎。
    if len(sys.argv) > 1 and sys.argv[1] == "--mtk":
        sys.argv = ["mtk.py"] + sys.argv[2:]
        import mtk
        sys.exit(int(mtk.main() or 0))

    _ensure_admin()          # Windows 自动申请管理员（Qt 之前；拒绝则稍后界面提示）
    if "--selftest" in sys.argv:
        selftest()
        return
    _setup_native_dialog_platformtheme()
    # Windows 任务栏图标分组：给进程一个显式 AppUserModelID，否则任务栏可能沿用
    # 默认 python/exe 图标而不显示 setWindowIcon 设置的图标（必须在建窗口前调用）。
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "iMTKFlasher.App.1")
        except Exception:
            pass
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QIcon
    from PySide6.QtCore import Qt
    from ui import theme, config as _cfg
    from ui.main import MainWindow
    app = QApplication(sys.argv)
    # 窗口/任务栏图标：spec 的 icon= 只设 exe 文件图标，运行时窗口图标需显式设置。
    # _cfg.RES 冻结时指向 _MEIPASS（onedir 下为 _internal/），源码时指向项目根。
    try:
        _icon = os.path.join(_cfg.RES, "assets", "app.ico")
        if os.path.isfile(_icon):
            app.setWindowIcon(QIcon(_icon))
    except Exception as _e:
        print("setWindowIcon failed: %s" % _e)
    # 文件选择框走桌面原生对话框（KDE/GNOME→portal 原生框、Windows→IFileDialog），
    # 跟随系统配色。AA_DontUseNativeDialogs=False = 允许用原生。
    # Linux 的原生框由 _setup_native_dialog_platformtheme() 启用 xdgdesktopportal
    app.setAttribute(Qt.AA_DontUseNativeDialogs, False)
    theme.apply_theme(app)
    win = MainWindow()
    win.show()
    win._center_on_screen()   # show() 后再居中一次，避免窗口管理器在 show 时重置位置
    if _ADMIN_DECLINED:
        win.activateWindow()     # 确保 InfoBar 有正确的父窗口几何
        _warn_not_admin(win)
    _maybe_easter_egg(win)       # Windows 5% 彩蛋（MTKFLASHER_EGG 可强制显示/隐藏）
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
