# -*- coding: utf-8 -*-
"""Fluent 控件适配层（QFluentWidgets）。

作用：
    - 统一从这里导入 Fluent 控件，业务代码不直接 import qfluentwidgets，
      以后换控件库只改这一个文件。
    - 提供 confirm()（危险操作阻塞确认，替代 QMessageBox 确认框）和
      notify_*()（右上角非阻塞提示，替代 QMessageBox.warning/critical/information）。

控件 / 容器对应关系（三个阶段全部完成）：
    QPushButton      -> PushButton / PrimaryPushButton（主操作）
    QComboBox        -> ComboBox          addItem(text, userData=...) 签名变了
    QLineEdit        -> LineEdit（兼容封装，支持 LineEdit("文本") 位置写法）
    QCheckBox        -> CheckBox
    QRadioButton     -> RadioButton
    QTableWidget     -> TableWidget（兼容封装，支持 TableWidget(rows, cols)）
    QProgressBar     -> ProgressBar
    QMessageBox      -> confirm() / notify_*()
    QGroupBox        -> Card（阶段二，带标题卡片，内容走 .body）
    QMainWindow+QTabWidget -> FluentWindow（阶段三，侧边导航）

注意：
    - PushButton/LineEdit/CheckBox/RadioButton/TableWidget/ProgressBar 都是对应
      Qt 基类的子类，原属性/方法/信号基本可直接用（LineEdit/TableWidget 是本文件
      的兼容子类，补回位置参数写法）。
    - ComboBox 是重新实现（基于 QPushButton），addItem 第二个位置参数是 icon
      而非 userData，务必用 addItem(text, userData=data)。
    - FluentWindow 是无边框窗口，标题栏浮在顶部；主窗口对右侧区做了布局手术
      （见 main._wrap_right_area），让连接条/概览/日志跨页常驻。
"""
from qfluentwidgets import (
    # 按钮（三级层级：主操作 / 次操作 / 辅助操作）
    PushButton,
    PrimaryPushButton,
    TransparentPushButton,
    TransparentToolButton,
    # 输入 / 选择
    ComboBox,
    LineEdit as _LineEditBase,
    CheckBox,
    RadioButton,
    # 多行文本（日志区）。Fluent 原生适配明暗主题（自带 LINE_EDIT QSS +
    # updateDynamicStyle），替代原生 QPlainTextEdit 的白底黑字问题。
    PlainTextEdit,
    # 表格 / 进度
    TableWidget as _TableWidgetBase,
    TreeWidget,
    ProgressBar,
    setStyleSheet,
    # 卡片（替代 QGroupBox 面板）
    CardWidget,
    SubtitleLabel,
    # 图标 + 提示卡片
    IconWidget,
    # 流式布局（工具条响应式换行，避免窄宽度截断/重叠）
    FlowLayout,
    # 滚动容器（主内容区包裹，内容超高时滚动）
    SmoothScrollArea,
    # 提示 / 对话框
    InfoBar,
    InfoBarIcon,
    MessageBox,
    # Fluent 原生 tooltip（替代 setToolTip：自带正确配色，不受暗色渗入影响）
    ToolTipFilter,
    ToolTipPosition,
    # 文本标签（统一字号层级）
    BodyLabel,
    CaptionLabel,
    StrongBodyLabel,
    # 主题
    setTheme,
    setThemeColor,
    Theme,
    isDarkTheme,
    # 窗口骨架（FluentWindow 侧边导航）
    FluentWindow,
    FluentIcon,
    NavigationItemPosition,
)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget, QVBoxLayout


class LineEdit(_LineEditBase):
    """LineEdit 兼容封装。

    qfluentwidgets.LineEdit.__init__ 只接受 parent（文本须 setText()），
    这里重新支持 LineEdit("初始文本") 位置写法，业务代码无需改动。
    isinstance(x, LineEdit) 仍是 qfluentwidgets.LineEdit 的子类，行为一致。
    """

    def __init__(self, text="", parent=None):
        # 允许 LineEdit(parent) 形式：第一个位置参数是 QWidget 时视为 parent
        if isinstance(text, QWidget) and parent is None:
            text, parent = "", text
        super().__init__(parent)
        if text:
            self.setText(text)


class TableWidget(_TableWidgetBase):
    """TableWidget 兼容封装。

    qfluentwidgets.TableWidget.__init__ 只接受 parent，这里重新支持原生写法
    TableWidget(rows, cols)，内部转 setRowCount/setColumnCount。
    """

    def __init__(self, rows=0, cols=0, parent=None):
        # 允许 TableWidget(parent) 形式：首参是 QWidget 时视为 parent
        if isinstance(rows, QWidget) and parent is None:
            parent, rows, cols = rows, 0, 0
        super().__init__(parent)
        # 统一 objectName：全局 QSS 的透明背景规则只作用于 #dataView，
        # 避免覆盖到 QFileDialog 内部视图（否则其列表变透明、衬黑看不清）。
        self.setObjectName("dataView")
        if cols:
            self.setColumnCount(cols)
        if rows:
            self.setRowCount(rows)


class HintCard(CardWidget):
    """持久提示卡片（IconWidget + BodyLabel），替代散落的长说明/警告 QLabel。

    InfoBar 是自动消失的非阻塞提示，不适合常驻说明文字；本卡片用于
    需要一直可见的 Info / Warning 长文本，统一图标 + 正文样式 + 自动换行。
    level: "info" | "warning"
    """

    def __init__(self, text, level="info", parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QHBoxLayout
        from PySide6.QtGui import QColor
        h = QHBoxLayout(self)
        h.setContentsMargins(16, 12, 16, 12)
        h.setSpacing(10)

        # 图标 + 主题色：info 蓝 / warning 橙
        if level == "warning":
            icon = FluentIcon.INFO if hasattr(FluentIcon, "INFO") else FluentIcon.QUESTION
            bar_color = "#e8a33d"
        else:
            icon = FluentIcon.INFO
            bar_color = "#0078d4"
        self._icon = IconWidget(icon, self)
        self._icon.setFixedSize(18, 18)
        h.addWidget(self._icon, 0, Qt.AlignTop)

        self._label = BodyLabel(text, self)
        self._label.setWordWrap(True)
        self._label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        h.addWidget(self._label, 1)

        # 左侧细色条标识级别（纯样式）
        self.setStyleSheet(
            "HintCard{border-left:3px solid %s;}" % bar_color
        )


class Card(CardWidget):
    """带标题的 Fluent 卡片，近似 QGroupBox 用法（阶段二替代 QGroupBox）。

    QGroupBox 的内容布局由调用方 `Q___Layout(groupbox)` 设定；CardWidget 已自带
    布局，无法再 setLayout。这里改为暴露 `.body`（内容布局）：
        card = Card("标题")
        gl = QGridLayout(); card.body.addLayout(gl)   # 原来 gl = QGridLayout(card)
    标题用 SubtitleLabel，内容统一走 .body。
    """

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 16, 20, 20)   # 卡片内边距统一 ~20px
        v.setSpacing(12)                        # 标题与内容间距 12px
        if title:
            self._title = SubtitleLabel(title)
            v.addWidget(self._title)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(12)                # 卡片内控件间距 12px
        v.addLayout(self.body)

# InfoBar 位置/时长约定：刷机工具日志区在下，提示统一挂右上角，不打断看日志。
_TOP_RIGHT = None  # 延迟到调用时由 InfoBar 默认 TOP_RIGHT，无需显式传
_DUR_SHORT = 3000   # 普通提示
_DUR_LONG = 6000    # 错误/重要提示（多留时间读）


def transparent_scroll(scroll):
    """让 SmoothScrollArea / QScrollArea 的视口与内容透明。

    根因：SmoothScrollArea 的 viewport 和内部内容 QWidget 默认是不透明浅底，
    会盖住 FluentWindow 的主题背景——暗色模式下就是"白块浮在暗背景上"。
    设为透明后，主题背景（暗/亮）得以透出。所有滚动容器创建后调用本函数。
    """
    vp = scroll.viewport()
    vp.setStyleSheet("background: transparent;")
    if scroll.widget() is not None:
        scroll.widget().setStyleSheet("background: transparent;")
    scroll.setFrameShape(scroll.Shape.NoFrame)
    return scroll


# ---------------- 非阻塞提示（替代 QMessageBox.warning/critical/information）----------------
def _float_parent(parent):
    """提示/弹窗统一挂到顶层窗口，而非滚动区里的页面控件。

    InfoBar 和 MessageBox 一样按 parent 的可视几何定位（右上角）。若 parent 是
    SmoothScrollArea 里的页面，页面滚下去后可视区上移，挂在上面的提示会被裁掉。
    重挂到 parent.window()（顶层窗口）后按窗口定位，始终可见。
    """
    win = parent.window() if parent is not None else None
    return win if win is not None else parent


def notify_info(parent, title, content, duration=_DUR_SHORT):
    InfoBar.info(title=title, content=content, duration=duration, parent=_float_parent(parent))


def notify_success(parent, title, content, duration=_DUR_SHORT):
    InfoBar.success(title=title, content=content, duration=duration, parent=_float_parent(parent))


def notify_warning(parent, title, content, duration=_DUR_LONG):
    InfoBar.warning(title=title, content=content, duration=duration, parent=_float_parent(parent))


def notify_error(parent, title, content, duration=_DUR_LONG):
    InfoBar.error(title=title, content=content, duration=duration, parent=_float_parent(parent))


# ---------------- 阻塞确认（替代手搓 QMessageBox + addButton + exec_）----------------
def confirm(parent, title, content, yes="确认", cancel="取消"):
    """弹出 Fluent 确认框，返回 True（用户点确认）/ False（取消）。

    MessageBox 内建 yes/cancel 按钮，exec_() 走 QDialog 语义：
    点确认 -> Accepted（真值），点取消/关窗 -> Rejected（假值）。
    用法：if confirm(self, "危险", "确定写入？"): ...
    """
    box = MessageBox(title, content, parent)
    # 关键：parent 常是包在 SmoothScrollArea 里的页面（如 GPT/备份页）。MessageBox
    # (MaskDialogBase) 构造时会 setGeometry(0,0,parent.width(),parent.height())——按
    # parent 尺寸铺满自己（遮罩=弹窗尺寸）。若 parent 是页面，弹窗就停在页面几何；
    # 重挂顶层窗口后虽会触发 Resize，但 Wayland 下 move() 不保证立即生效（窗口定位由
    # 合成器管），弹窗便停留在旧位置 => 整体偏移、被窗口边裁掉。
    # 这里重挂到顶层窗口后，显示前显式按主窗口 frame 重设几何：遮罩精确铺满主窗口，
    # 内容框由内建 QHBoxLayout 居中，不依赖合成器的自动 move。
    box.setParent(_float_parent(parent))
    win = box.parent()
    if win is not None and win is not box:
        box.resize(win.size())
        box.move(win.mapToGlobal(win.rect().topLeft()))
    box.yesButton.setText(yes)
    box.cancelButton.setText(cancel)
    return bool(box.exec_())
