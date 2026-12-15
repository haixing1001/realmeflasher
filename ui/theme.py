# -*- coding: utf-8 -*-
"""UI 主题：QFluentWidgets（Fluent Design）+ 少量原生补充。

设计原则：
    - 控件用 QFluentWidgets（见 ui/fluent.py），观感由它内建管理。
    - 明暗主题用 qfluentwidgets.setTheme() 切换，不再靠自定义 QSS 配色。
    - 主/危险按钮改用 PrimaryPushButton / PushButton，不再注入 #primary QSS。
    - 仅保留少量 QSS：等宽字体（日志、路径输入）+ 弱化文字色。
    - 保留状态色常量（状态点、InfoBar 等少量代码内取色）。
"""
from PySide6.QtGui import QPalette, QColor  # 文件对话框不透明底用（见 _dialog_palette）
from PySide6.QtCore import QObject, QEvent  # 内部 popup 配色兜底用（见 _PopupPaletteFix）
from PySide6.QtWidgets import QApplication  # app 级事件过滤器安装（见 _PopupPaletteFix.install）

# ---------------- 状态色（状态点、少量代码内取色）----------------
# Fluent 主题下这些色主要用于状态点，取近似协调值。
ACCENT = "#0066cc"     # 强调蓝（进度/工作状态）
GREEN = "#2e8b57"      # 成功
RED = "#c0392b"        # 危险
YELLOW = "#b8860b"     # 警告
FAINT = "#808080"      # 禁用/空闲（灰）
MUTED = "#6b6b6b"      # 弱化文字

# UI 字体 / 等宽字体
FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

# 当前明暗模式（"light" / "dark"，默认遵循 Stitch Dark 工程工作台风格）
MODE = "dark"


def set_mode(mode):
    """切换明暗主题（交给 qfluentwidgets.setTheme，并统一 Fluent 蓝强调色）。"""
    global MODE
    from .fluent import setTheme, setThemeColor, Theme
    MODE = "dark" if mode == "dark" else "light"
    setTheme(Theme.DARK if MODE == "dark" else Theme.LIGHT)
    try:
        setThemeColor("#0078d4")
    except Exception:
        pass


def toggle():
    """在明暗间切换，返回切换后的模式名。"""
    new = "dark" if MODE == "light" else "light"
    set_mode(new)
    return new


def colors():
    """返回状态色字典（供状态点等少量代码内取色）。"""
    return dict(ACCENT=ACCENT, GREEN=GREEN, RED=RED, YELLOW=YELLOW,
                FAINT=FAINT, MUTED=MUTED)


def _dialog_palette():
    """文件对话框专用不透明 QPalette（亮/暗跟随当前 MODE）。

    只用于 QFileDialog 自身：它的 parent 是被 transparent_scroll 包住的页面，
    会沿 parent 链继承 `background: transparent`，导致非原生对话框渲染成
    黑底黑字（详见 file_dialog 文档）。这里给一套不透明配色，压过继承的
    透明 QSS；亮色浅底深字、暗色深底浅字，均保证可读。
    """
    dark = (MODE == "dark")
    p = QPalette()
    if dark:
        win_c, base_c, btn_c = "#272727", "#1f1f1f", "#2d2d2d"
        txt_c = "#ffffff"
    else:
        win_c, base_c, btn_c = "#eff0f1", "#ffffff", "#fcfcfc"
        txt_c = "#232629"
    for role in (QPalette.Window, QPalette.AlternateBase):
        p.setColor(role, QColor(win_c))
    p.setColor(QPalette.Base, QColor(base_c))
    p.setColor(QPalette.Button, QColor(btn_c))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(role, QColor(txt_c))
    p.setColor(QPalette.Highlight, QColor(ACCENT))
    p.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    return p


def _dialog_qss():
    """文件对话框内部子件的兜底 QSS（亮/暗跟随当前 MODE）。

    光设 dlg 的 QPalette 不够：对话框**内部**的表头(QHeaderView)、文件列表
    (QTreeView/QListView) 仍会沿 parent 链继承 viewport 的
    `background: transparent`（渲染成"表头黑条"），而标签/按钮文字会被
    qfluentwidgets 暗色 QSS 盖成深色（暗色下"深灰字压深灰底"看不清）。
    这里在 dlg 自身再钉一层底色 + 文字色，两种模式都保证可读。
    """
    if MODE == "dark":
        win_c, base_c, hdr_c, txt_c = "#272727", "#1f1f1f", "#2d2d2d", "#ffffff"
    else:
        win_c, base_c, hdr_c, txt_c = "#eff0f1", "#ffffff", "#e6e6e6", "#232629"
    return (
        "QFileDialog{background:%s;}"
        "QTreeView,QListView{background:%s;color:%s;}"
        "QHeaderView::section{background:%s;color:%s;}"
        "QLineEdit,QComboBox{background:%s;color:%s;}"
        "QPushButton{color:%s;}"
        % (win_c, base_c, txt_c, hdr_c, txt_c, base_c, txt_c, txt_c)
    )


def _popup_qss(kind):
    """内部 popup（QMessageBox/QMenu/QInputDialog）的不透明背景 QSS。

    实测（真机，加载 MainWindow 后）：这些 popup 的 palette 会被染成黑，
    且**光 setPalette 治不好 QMessageBox/QMenu**（它们不自动用 palette 填充
    背景，仍渲染成黑底）——必须补一条不透明背景 QSS 才变浅；QInputDialog 则
    palette 就够。这里按 popup 类型给最小的一组不透明背景+文字色，跟随明暗。
    """
    if MODE == "dark":
        win_c, base_c, txt_c = "#272727", "#1f1f1f", "#ffffff"
    else:
        win_c, base_c, txt_c = "#eff0f1", "#ffffff", "#232629"
    if kind == "QMenu":
        return "QMenu{background:%s;color:%s;}" % (base_c, txt_c)
    if kind == "QMessageBox":
        return ("QMessageBox{background:%s;}"
                "QLabel{color:%s;}"
                "QPushButton{background:%s;color:%s;}"
                % (win_c, txt_c, base_c, txt_c))
    if kind == "QInputDialog":
        return "QInputDialog{background:%s;color:%s;}" % (win_c, txt_c)
    return ""


class _PopupPaletteFix(QObject):
    """兜住 QFileDialog 运行时弹出的内部 popup（删除确认/右键菜单/重命名）。

    背景：给 dlg 设 palette+QSS 能治好对话框**本体**和它的直接子件（表头/列表），
    但 QFileDialog **运行时**弹出的独立 popup 窗口——内置删除确认(QMessageBox)、
    右键菜单(QMenu)、重命名(QInputDialog)——是另一条渲染路径，未必可靠继承到
    dlg 的配色，仍可能黑底黑字（真机截图复现）。

    关键坑：事件过滤器**不能装在 dlg 上**——`dlg.installEventFilter()` 只拦发给
    dlg 本身的事件，拦不到它运行时弹出的**子 popup** 的 Show 事件（实测过滤器
    从不触发）。所以这里装到 **QApplication(app 级)**，才能拦到所有 popup 的显示。

    做法：app 级过滤 Show/ShowToParent，命中 popup 类型且确认属于某个文件对话框
    （沿 parent 链能回到被登记的 dlg），就在显示瞬间套用同一套不透明配色 +
    清掉可能继承的透明 QSS，保证可读。只作用于文件对话框内部的 popup，不影响
    app 其它窗口/弹窗。亮/暗跟随当前 MODE。
    """

    _POPUPS = ("QMessageBox", "QMenu", "QInputDialog")
    _active = []  # 当前存活的文件对话框（弱引用，避免阻止 GC）

    def install(self, dlg):
        self._dlg = dlg
        type(self)._active.append(dlg)
        app = dlg.window().windowHandle()  # 仅用于确保 Qt 已初始化窗口
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Show, QEvent.ShowToParent):
            kind = type(obj).__name__
            if kind in self._POPUPS and self._is_internal(obj):
                obj.setPalette(_dialog_palette())
                # QMessageBox/QMenu 光设 palette 仍黑，必须补不透明背景 QSS（见 _popup_qss）
                obj.setStyleSheet(_popup_qss(kind))
        return False

    def _is_internal(self, popup):
        """只认被登记的文件对话框的子 popup，避免误伤 app 其它窗口/弹窗。"""
        active = [d for d in type(self)._active if d is not None]
        p = popup.parentWidget()
        while p is not None:
            if any(p is d for d in active):
                return True
            p = p.parentWidget()
        return False


def apply_theme(app, mode="dark"):
    """应用 Fluent 主题。

    QFluentWidgets 的控件样式是内建的，app 级只需设定明暗 + 极少量补充 QSS
    （等宽字体，作用于仍为原生的 QPlainTextEdit 日志区/路径输入）。

    注意：这里**不设 QPalette**。QFluentWidgets 暗色只走 QSS；若再叠加一套深色
    QPalette，会干扰对话框/原生控件配色。文件选择框走桌面原生对话框
    （KDE→KDE、Windows→Windows，见 file_dialog），完全跟随系统配色，不分暗亮。
    """
    set_mode(mode)
    app.setStyleSheet(qss())


def _wants_native_dialog():
    """是否走桌面原生框（Windows/macOS 总是；Linux 由 main.py 配好 KDE/portal 主题）。

    Linux 能否弹原生框，取决于 main.py 启动时 `_setup_native_dialog_platformtheme()`
    是否给 Qt 配好了 platformtheme（优先系统 KDEPlasmaPlatformTheme6，兜底
    xdgdesktopportal）。配好之后 Qt 就会弹桌面原生框；这里只负责"是否强制退回
    Qt 自带框"。环境变量：
      MTKFLASH_NONATIVE_DIALOG=1  强制非原生（Qt 框 + 可读性补丁）
    """
    import os
    import sys
    if os.environ.get("MTKFLASH_NONATIVE_DIALOG", "") == "1":
        return False
    if sys.platform in ("win32", "darwin"):
        return True
    # Linux：main.py 已配好 KDE/portal platformtheme => 走原生框
    return True


def file_dialog(parent, title, cur="", mode="dir", name_filter=""):
    """创建文件/目录选择对话框（替代 QFileDialog 静态方法，统一入口）。

    默认走**桌面原生对话框**（Windows→IFileDialog、KDE→KDE 原生、macOS→NSOpenPanel），
    由 main.py 的 `AA_DontUseNativeDialogs=False` 放行；Linux 的 KDE 原生框由
    main.py `_setup_native_dialog_platformtheme()` 加载系统 KDE platformtheme 实现
    （pip PySide6 自带 Qt 无 KDE 插件，需显式指向系统插件目录）。原生框不参与 Qt
    widget 渲染、不吃 Qt QSS，不会继承 parent 链上 transparent_scroll() 的透明背景
    （黑底黑字的根源），故**不打任何补丁**、完全跟随系统配色。

    设 `MTKFLASH_NONATIVE_DIALOG=1` 可强制退回 Qt 自带框（少数平台排查用），此时
    打不透明 palette + QSS + popup 修正，压住 parent 链透明 QSS 避免黑框。

    mode: "dir" 选目录 / "open" 选文件 / "save" 另存。
    返回 (exec结果, 选中路径)；选文件时再带过滤器 (exec, 路径, 过滤器)。
    """
    from PySide6.QtWidgets import QFileDialog
    dlg = QFileDialog(parent, title, cur or "", name_filter)
    if not _wants_native_dialog():
        # 强制非原生：Qt 自带框会沿 parent 链继承 transparent_scroll 的透明 QSS
        # => 纯黑底 + 深灰字。用不透明 palette + QSS + popup 修正压住。
        dlg.setOption(QFileDialog.DontUseNativeDialog, True)
        dlg.setPalette(_dialog_palette())
        dlg.setStyleSheet(_dialog_qss())
        _PopupPaletteFix(dlg).install(dlg)
    # 原生路径：不设 DontUseNativeDialog（继承 app 级 False => 原生），不打补丁。

    if mode == "dir":
        dlg.setFileMode(QFileDialog.Directory)
        dlg.setOption(QFileDialog.ShowDirsOnly, True)
        ok = dlg.exec()
        files = dlg.selectedFiles()
        return ok, (files[0] if files else "")
    if mode == "save":
        ok = dlg.exec()
        files = dlg.selectedFiles()
        return ok, (files[0] if files else "")
    # open
    ok = dlg.exec()
    files = dlg.selectedFiles()
    return ok, (files[0] if files else ""), dlg.selectedNameFilter()


def qss():
    """作用域限定的补充 QSS：等宽字体、工程卡片边框、状态胶囊、终端日志配色。

    PushButton 继承自 QPushButton，故 QPushButton#danger 选择器仍能命中，
    用于给"擦除/恢复出厂"等危险按钮保留警示色。

    注意：所有容器/标签样式均严格按 `#objectName` 限定，绝不添加全局
    `QTreeView/QTableView/TableWidget { background: transparent }`，避免渗入
    QFileDialog 内部视图导致黑底黑字。
    """
    if MODE == "dark":
        return """
QLineEdit#mono, QPlainTextEdit#mono { font-family: "Consolas"; }
QPlainTextEdit#log {
    font-family: "Consolas";
    font-size: 12px;
    background: #111318;
    color: #dbe3ee;
    border: 1px solid #2e3440;
    border-radius: 8px;
    padding: 8px;
}
QPushButton#danger { color: #f87171; border-color: rgba(248, 113, 113, 0.45); }
QFrame#statusPill {
    background: #191c22;
    border: 1px solid #2e3440;
    border-radius: 14px;
}
QFrame#telemetryTile {
    background: #191c22;
    border: 1px solid #2e3440;
    border-radius: 8px;
}
QFrame#toolbarStrip {
    background: #1f232b;
    border: 1px solid #2e3440;
    border-radius: 10px;
}
QLabel#versionBadge {
    background: #252a34;
    color: #9fb3c8;
    border: 1px solid #2e3440;
    border-radius: 6px;
    padding: 2px 8px;
    font-family: "Consolas";
}
QLabel#slotPill {
    background: rgba(16, 185, 129, 0.14);
    color: #34d399;
    border: 1px solid rgba(16, 185, 129, 0.35);
    border-radius: 6px;
    padding: 3px 10px;
}
"""
    return """
QLineEdit#mono, QPlainTextEdit#mono { font-family: "Consolas"; }
QPlainTextEdit#log {
    font-family: "Consolas";
    font-size: 12px;
    background: #f6f8fa;
    color: #1f2328;
    border: 1px solid #d0d7de;
    border-radius: 8px;
    padding: 8px;
}
QPushButton#danger { color: #c0392b; border-color: rgba(192, 57, 43, 0.40); }
QFrame#statusPill {
    background: #f3f5f8;
    border: 1px solid #d0d7de;
    border-radius: 14px;
}
QFrame#telemetryTile {
    background: #f8fafc;
    border: 1px solid #d8dee6;
    border-radius: 8px;
}
QFrame#toolbarStrip {
    background: #f6f8fa;
    border: 1px solid #d8dee6;
    border-radius: 10px;
}
QLabel#versionBadge {
    background: #eef2f6;
    color: #475569;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 2px 8px;
    font-family: "Consolas";
}
QLabel#slotPill {
    background: rgba(46, 139, 87, 0.12);
    color: #1e7e48;
    border: 1px solid rgba(46, 139, 87, 0.32);
    border-radius: 6px;
    padding: 3px 10px;
}
"""