# -*- coding: utf-8 -*-
"""UI 3.0 主窗口（Fluent Design + 侧边导航）。

布局（FluentWindow）：
    左侧导航：分区表 / 常用操作 / GPT 重建 / 备份恢复（FluentWindow 侧栏）
    右侧常驻区（跨页可见）：
    连接控制条：状态点 + 端口/DA/preloader 选择 + 连接/刷新 + 主题
    设备概览卡片：芯片/HW code/模式/校验 等键值对 + 进度条
    内容区（堆叠的 4 个功能页）
    运行日志卡片（等宽，底部）
"""
import os
import subprocess
import sys
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QGridLayout, QHBoxLayout,
    QWidget,
    QVBoxLayout, QFrame, QSizePolicy, QSplitter, QHeaderView,
)
from PySide6.QtWidgets import (  # noqa: F401  (表格项仍用原生)
    QTableWidgetItem,
)

from . import config, theme, updater
from .fluent import (
    PushButton, PrimaryPushButton, ComboBox, LineEdit, ProgressBar, confirm,
    FluentWindow, FluentIcon, Card, FlowLayout, NavigationItemPosition,
    TransparentPushButton, SmoothScrollArea, TreeWidget, HintCard,
    BodyLabel, CaptionLabel, StrongBodyLabel, TableWidget, setStyleSheet,
    transparent_scroll, PlainTextEdit, CheckBox, ToolTipFilter, ToolTipPosition,
)
from .state import AppState, StateMachine
from .worker import MtkServerSession
from .pages.partitions import PartitionPage
from .pages.tools import ToolsPage, AdvancedRebootPage, AdvancedFeaturesPage
from .pages.gpt_page import GptPage
from .pages.backup_page import BackupPage
from .pages.super_page import SuperPage
from .pages.flash_page import FlashPage
from .pages.payload_page import PayloadPage


def _status_dot(color):
    """画一个实心圆点，用作连接状态指示（纯样式，不自绘 widget）。"""
    return f"background:{color};border-radius:6px;min-width:12px;max-width:12px;min-height:12px;"


# 设备概览字段：(键, 显示标签)。供 _build_body 建表 + on_device 回填共用。
_INFO_FIELDS = [
    ("port", "可用端口"),
    ("chip", "芯片"), ("hwcode", "HW Code"), ("mode", "模式"),
    ("hwver", "HW Ver"), ("swver", "SW Ver"), ("target", "Target CFG"),
    ("sbc", "SBC"), ("daa", "DAA"),
]


class MainWindow(FluentWindow):
    # COM 模式监听新端口的超时（秒）。preloader 窗口短，但用户可能没及时插线/
    # 进 Preloader 模式，给足 5 分钟。日志文案按此值换算成分钟显示。
    WATCH_TIMEOUT_S = 300

    def __init__(self):
        super().__init__()
        self.setWindowTitle("iMTKFlasher %s" % updater.local_version_display())
        self.resize(1240, 820)
        self.setMinimumSize(980, 640)
        # 导航栏收窄到 210px 并在宽窗口保持并排展开（必须在 resize 之后调用，
        # 否则窗口默认宽 640 < minimumExpandWidth 会误入浮层 MENU 模式遮挡正文）。
        try:
            self.navigationInterface.panel.setExpandWidth(210)
            self.navigationInterface.setMinimumExpandWidth(900)
            self.navigationInterface.expand(useAni=False)
        except Exception:
            pass
        # 首次打开默认屏幕居中（按可用工作区，避开任务栏）
        self._center_on_screen()

        self.sm = StateMachine()
        self.worker = None
        self._active_parser = None   # 当前活跃解析器（MtkWorker 或 server 会话的 sess.Session）
        self._srv_session = None     # 持久 server 会话（懒创建）
        self._srv_cb = None
        self._aborting = False       # 中止中：忽略会话收尾的 done，避免覆盖"已中止"
        self._cur_kind = None        # 当前操作类型（read/write/erase/connect），供 abort() 判断是否写/擦
        self.device_meta = {}   # 最近一次连接的 {sector_size,total_sectors,disk_size}
        self.busy = False
        self.port = ""
        self._connected_port = ""
        self.da_loader = ""
        self.preloader = ""
        self.auth = ""
        # 多步序列状态（顺序刷写等）
        self._seq = None
        self._seq_index = 0
        self._seq_total = 0   # 序列总步数，用于计算整体进度百分比
        self._seq_label = ""
        self._seq_done = None
        self._seq_timeout = 14400
        self._seq_kind = "write"
        self._seq_results = []

        self._build_body()
        self._wire_state()
        self.apply_theme()
        self._autodetect_resources()
        self.refresh_ports()
        self._setup_port_monitor()   # 端口监听：COM 模式下自动跟进口号变化

    def _center_on_screen(self):
        """把窗口居中到当前屏幕的可用工作区（避开任务栏），仅首次打开时调用。"""
        try:
            from PySide6.QtGui import QGuiApplication
            screen = QGuiApplication.primaryScreen()
            if screen is None:
                return
            avail = screen.availableGeometry()   # 不含任务栏的工作区
            g = self.frameGeometry()
            g.moveCenter(avail.center())
            # 保证左上角不越界（多屏 / 任务栏场景）
            x = max(avail.left(), min(g.left(), avail.right() - g.width()))
            y = max(avail.top(), min(g.top(), avail.bottom() - g.height()))
            self.move(x, y)
        except Exception:
            pass

    # ---------------- 启动时自动探测 DA / Auth
    def _autodetect_resources(self):
        """启动时默认应用 OPPO 9300_2 预设（自动填入 DA、切至 COM 自动探测并清空 Auth）。"""
        preset_id = self.cmb_preset.currentData() if hasattr(self, "cmb_preset") else ""
        preset = config.resolve_preset(preset_id)
        if preset and preset["da"]:
            self._on_preset_changed()
            return
        da = config.autodetect_da()
        if da:
            self._set_da(da, log=True)
        auth = config.autodetect_auth()
        if auth:
            self._set_auth(auth, log=True)

    # ---------------- 主题
    def apply_theme(self):
        # Qt 原生主题在 app 级别应用（见 theme.apply_theme）；窗口级无需额外 QSS
        pass

    def toggle_theme(self):
        # 切换 Fluent 明暗主题（qfluentwidgets.setTheme），并更新按钮文案
        mode = theme.toggle()
        from PySide6.QtWidgets import QApplication
        theme.apply_theme(QApplication.instance(), mode)
        if hasattr(self, "btn_theme"):
            self.btn_theme.setText("切换亮色" if mode == "dark" else "切换暗色")
        self.append_log("[主题] 已切换到%s主题\n" % ("暗色" if mode == "dark" else "亮色"))

    # ---------------- ① 顶部命令与进度条（跨页常驻）
    def _build_conn_bar(self):
        """构建常驻命令状态条：状态胶囊 + 版本徽章 + 进度条 + 日志折叠 + 主操作按钮。"""
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(10)

        # 状态指示胶囊
        self.status_pill = QFrame()
        self.status_pill.setObjectName("statusPill")
        sp = QHBoxLayout(self.status_pill)
        sp.setContentsMargins(12, 5, 12, 5)
        sp.setSpacing(8)
        self.dot = QWidget()
        self.dot.setFixedSize(10, 10)
        self.dot.setStyleSheet(_status_dot(theme.FAINT))
        sp.addWidget(self.dot)
        self.lbl_state = BodyLabel("空闲")
        sp.addWidget(self.lbl_state)
        h.addWidget(self.status_pill)

        self.lbl_version = CaptionLabel("当前版本：" + updater.local_version_display())
        self.lbl_version.setObjectName("versionBadge")
        h.addWidget(self.lbl_version)

        # 内联全局进度（与 Stitch 顶部命令条对齐，节省纵向空间）
        self.lbl_op = CaptionLabel("就绪")
        self.lbl_op.setMinimumWidth(80)
        self.progress = ProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.lbl_pct = CaptionLabel("0%")
        self.lbl_pct.setFont(QFont(theme.FONT_MONO, 10))
        h.addSpacing(4)
        h.addWidget(self.lbl_op)
        h.addWidget(self.progress, 1)
        h.addWidget(self.lbl_pct)

        # 日志折叠 / 主操作按钮
        self.btn_log = TransparentPushButton("隐藏日志")
        self.btn_log.clicked.connect(self._toggle_log_panel)
        h.addWidget(self.btn_log)

        self.btn_connect = PrimaryPushButton("读取分区表")
        self.btn_connect.clicked.connect(self.toggle_connect)
        h.addWidget(self.btn_connect)
        return bar

    def check_updates(self):
        """手动检查在线更新（刷机进行中阻止检查/应用）。"""
        if self.sm.state is AppState.WORKING:
            from .fluent import notify_warning
            notify_warning(self, "任务进行中", "设备操作期间请勿检查或应用更新。")
            return
        updater.check_for_updates_manual(self)

    # ---------------- ①b 连接设置卡片（在"设备连接"页，非常驻）
    def _build_conn_settings(self):
        """连接设置卡片：连接模式 + 端口 + DA/Preloader/Auth 选择 + 刷新。

        用 QGridLayout：标签右对齐、输入左对齐、宽度统一（列拉伸使输入框等宽）。
        主操作"刷新端口"用 PushButton（次操作层级）。
        这些是低频配置项，从常驻区移到"设备连接"页，减少常驻区占用。
        """
        card = Card("联机预设与引导配置")
        gl = QGridLayout()
        card.body.addLayout(gl)
        gl.setContentsMargins(4, 4, 4, 4)
        gl.setHorizontalSpacing(14)
        gl.setVerticalSpacing(12)
        gl.setColumnStretch(1, 1)
        gl.setColumnStretch(3, 1)

        def lbl(text):
            lab = BodyLabel(text)
            lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            return lab

        def fixed(w):
            w.setMinimumWidth(130)
            w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            w.setFixedHeight(34)
            return w

        def file_picker_row(btn, clear_tip, on_clear):
            wrap = QWidget()
            wrap.setMinimumWidth(130)
            wrap.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            wrap.setFixedHeight(34)
            hb = QHBoxLayout(wrap)
            hb.setContentsMargins(0, 0, 0, 0)
            hb.setSpacing(6)
            btn.setFixedHeight(34)
            clr = TransparentPushButton("清空")
            clr.setFixedHeight(34)
            clr.setToolTip(clear_tip)
            clr.clicked.connect(on_clear)
            hb.addWidget(btn, 1)
            hb.addWidget(clr, 0)
            return wrap

        # 行 0：机型预设（跨 3 列，一键切换 MT6991 / OPPO MT6989 天玑 9300 联机方案）
        gl.addWidget(lbl("机型预设"), 0, 0)
        self.cmb_preset = ComboBox()
        self.cmb_preset.setFixedHeight(32)
        for preset in config.CONNECTION_PRESETS:
            self.cmb_preset.addItem(preset["label"], userData=preset["id"])
        self.cmb_preset.currentIndexChanged.connect(self._on_preset_changed)
        gl.addWidget(self.cmb_preset, 0, 1, 1, 3)

        # 行 1：连接模式 | 可用端口（只读显示，完全自动识别）
        gl.addWidget(lbl("连接模式"), 1, 0)
        self.cmb_mode = fixed(ComboBox())
        # WinUSB 是 Windows 专有驱动模型；Linux 走 libusb/usbfs，同一代码路径
        # 但不叫 WinUSB。按平台显示正确标签。
        self._usb_label = "WinUSB" if os.name == "nt" else "USB(libusb)"
        # 默认 WinUSB：走 libusb 自动握手，不受 COM 口号漂移影响，
        # 对 preloader 极短的握手窗口（~0.3s）更稳。COM 作为可选备选。
        self.cmb_mode.addItem(self._usb_label + "（默认）", userData="usb")
        self.cmb_mode.addItem("COM 串口（自动探测）", userData="com")
        self.cmb_mode.currentIndexChanged.connect(self._on_mode_changed)
        gl.addWidget(self.cmb_mode, 1, 1)
        gl.addWidget(lbl("可用端口"), 1, 2)
        self.txt_port = fixed(LineEdit())
        self.txt_port.setReadOnly(True)
        self.txt_port.setPlaceholderText("自动探测中…")
        gl.addWidget(self.txt_port, 1, 3)

        # 行 2：DA | Preloader（次操作 PushButton，文件名回填到按钮文本）
        gl.addWidget(lbl("DA 引导"), 2, 0)
        self.btn_da = PushButton("选择 DA…")
        self.btn_da.setFixedHeight(32)
        self.btn_da.clicked.connect(self.pick_da)
        gl.addWidget(self.btn_da, 2, 1)
        gl.addWidget(lbl("Preloader"), 2, 2)
        self.btn_pl = PushButton("选择 Preloader…")
        self.btn_pl.clicked.connect(self.pick_preloader)
        gl.addWidget(file_picker_row(
            self.btn_pl, "清除已选 Preloader",
            lambda: self._set_preloader("", log=True)), 2, 3)

        # 行 3：Auth（可选，支持清空）
        gl.addWidget(lbl("Auth"), 3, 0)
        self.btn_auth = PushButton("选择 Auth…")
        self.btn_auth.clicked.connect(self.pick_auth)
        gl.addWidget(file_picker_row(
            self.btn_auth, "清除已选 Auth（Preloader 模式通常无需 Auth）",
            lambda: self._set_auth("", log=True)), 3, 1)

        # 行 4：ME_ID(0xE1) 跳过开关（跨 4 列）。目标机型普遍禁用 0xE1，默认勾选
        # 让 get_meid() 直接返回 None，避免连接时在 "SW Ver" 后卡死等待。
        # 取消勾选则正常请求 ME_ID（传 --no-skip-meid），供支持 0xE1 的设备使用。
        self.chk_skip_meid = CheckBox("设备不支持 ME_ID（0xE1）跳过读取")
        self.chk_skip_meid.setChecked(True)
        self.chk_skip_meid.setToolTip(
            "勾选：跳过 ME_ID(0xE1) 读取，get_meid() 直接返回 None。\n"
            "适用于 preloader 禁用了 0xE1 命令的设备（否则连接会卡在 SW Ver 后）。\n"
            "取消勾选：正常请求 ME_ID（需设备支持 0xE1）。")
        # Fluent 原生 tooltip 渲染器：弹在复选框【上方】(TOP)，避免向下弹被下方
        # "设备概览"卡片遮挡裁切；配色正确（暗色下不会黑底浅字）。
        self.chk_skip_meid.installEventFilter(
            ToolTipFilter(self.chk_skip_meid, showDelay=300,
                          position=ToolTipPosition.TOP))
        gl.addWidget(self.chk_skip_meid, 4, 0, 1, 4)
        return card

    # ---------------- ② 设备连接页 + ③ 功能页
    def _build_body(self):
        # ---- 设备概览（3×3 工程遥测 KPI 卡片网格，取代平铺双列表格）
        self.overview_card = Card("设备概览")
        pv = self.overview_card.body
        pv.setContentsMargins(2, 2, 2, 2)
        pv.setSpacing(10)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        self.kv = {}
        for idx, (key, label) in enumerate(_INFO_FIELDS):
            tile = QFrame()
            tile.setObjectName("telemetryTile")
            tv = QVBoxLayout(tile)
            tv.setContentsMargins(12, 9, 12, 9)
            tv.setSpacing(4)
            cap = CaptionLabel(label)
            cap.setWordWrap(True)
            val = BodyLabel("—")
            val.setFont(QFont(theme.FONT_MONO, 10))
            val.setWordWrap(True)
            val.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            val.setTextInteractionFlags(Qt.TextSelectableByMouse)
            tv.addWidget(cap)
            tv.addWidget(val)
            r, c = divmod(idx, 3)
            grid.addWidget(tile, r, c)
            grid.setColumnStretch(c, 1)
            self.kv[key] = val
        pv.addLayout(grid)

        # ---- 日志面板（右侧，可折叠）
        self.log_panel = self._build_log_card()

        # ---- 常驻连接状态条（状态胶囊 + 版本 + 进度条 + 日志开关 + 主按钮）
        conn_bar = self._build_conn_bar()

        # ---- "设备连接"页：精简提示横幅 + 联机预设与引导配置 + 设备概览
        self.tab_device = QWidget()
        dv = QVBoxLayout(self.tab_device)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.setSpacing(14)
        self._usb_label = "WinUSB" if os.name == "nt" else "USB(libusb)"
        dv.addWidget(HintCard(
            "全自动捕获端口（15ms 高频轮询 DETECT），无需手动指定 COM 口；救砖 exploit 请选 %s 模式。"
            % self._usb_label,
            level="info"))
        dv.addWidget(self._build_conn_settings())
        dv.addWidget(self.overview_card)
        dv.addStretch(1)
        dev_scroll = transparent_scroll(SmoothScrollArea())
        dev_scroll.setWidget(self.tab_device)
        dev_scroll.setWidgetResizable(True)
        dev_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        dev_page = QWidget()
        dp = QVBoxLayout(dev_page)
        dp.setContentsMargins(16, 12, 16, 16)
        dp.addWidget(dev_scroll)
        self._add_page(dev_page, FluentIcon.POWER_BUTTON, "设备连接")

        # ---- 功能页：加入 FluentWindow 侧边导航（stackedWidget）
        self.tab_part = PartitionPage(self)
        self.tab_tools = ToolsPage(self)
        self.tab_reboot = AdvancedRebootPage(self)
        self.tab_features = AdvancedFeaturesPage(self)
        self.tab_gpt = GptPage(self)
        self.tab_backup = BackupPage(self)
        self.tab_super = SuperPage(self)
        self.tab_flash = FlashPage(self)
        self._add_page(self.tab_part, FluentIcon.GLOBE, "分区表")
        self._add_page(self.tab_tools, FluentIcon.DEVELOPER_TOOLS, "常用操作")
        self._add_page(self.tab_reboot, FluentIcon.SEND, "高级重启")
        self._add_page(self.tab_features, FluentIcon.SETTING, "高级功能")
        self._add_page(self.tab_gpt, FluentIcon.EDIT, "GPT 重建")
        self._add_page(self.tab_backup, FluentIcon.SYNC, "备份恢复")
        self._add_page(self.tab_super, FluentIcon.LABEL, "Super 重组")
        self._add_page(self.tab_flash, FluentIcon.APPLICATION, "scatter/payload 刷写")
        self.tab_payload = PayloadPage(self)
        self._add_page(self.tab_payload, FluentIcon.DOWNLOAD, "payload 解包")

        # 侧栏页脚：主题切换 + 手动检查更新（对齐 Stitch 侧栏底部）
        self.btn_theme = self.navigationInterface.addItem(
            "theme_toggle",
            FluentIcon.BRUSH,
            "切换亮色" if theme.MODE == "dark" else "切换暗色",
            onClick=self.toggle_theme,
            selectable=False,
            position=NavigationItemPosition.BOTTOM,
        )
        self.btn_update = self.navigationInterface.addItem(
            "check_update",
            FluentIcon.UPDATE,
            "检查更新",
            onClick=self.check_updates,
            selectable=False,
            position=NavigationItemPosition.BOTTOM,
        )

        # ---- 布局手术：右侧区 = [状态条, 分屏(页面区 | 日志面板)]
        self._wrap_right_area(conn_bar)

    def _add_page(self, page, icon, title):
        """把功能页加入侧边导航。objectName 作为路由键，须先设好。"""
        page.setObjectName(title)
        self.addSubInterface(page, icon, title)

    def _wrap_right_area(self, conn_bar):
        """对 FluentWindow 右侧区做布局手术。

        FluentWindow 根布局 = QHBoxLayout[侧栏, 右区]；右区默认只放 stackedWidget，
        标题栏浮在顶部。这里把 stackedWidget 取出，外包成
        QVBoxLayout[状态条, 分屏(页面区 | 日志面板)]，顶部留边距避开浮层标题栏。

        概览/连接设置已移入"设备连接"页，常驻区只剩纤细状态条。
        日志面板放右侧（QSplitter 横向分屏），不挤占页面区垂直空间；
        可通过状态条"隐藏/显示日志"按钮折叠，折叠后页面区独占宽度。
        """
        root = self.layout()
        right = root.itemAt(1).layout()
        right.removeWidget(self.stackedWidget)

        # 页面区包 SmoothScrollArea：内容超高时滚动，不压扁控件
        # transparent_scroll 让视口/内容透明，避免暗色模式下白块浮在暗背景上
        self.page_scroll = transparent_scroll(SmoothScrollArea())
        self.page_scroll.setWidget(self.stackedWidget)
        self.page_scroll.setWidgetResizable(True)
        self.page_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        # 页面区 | 日志面板 横向分屏
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self.page_scroll)
        self.splitter.addWidget(self.log_panel)
        self.splitter.setStretchFactor(0, 1)   # 页面区优先伸展
        self.splitter.setStretchFactor(1, 0)
        # 允许日志面板折叠到 0 宽（配合 _toggle_log_panel 用 setSizes 收起）
        self.splitter.setChildrenCollapsible(True)
        self._log_open = True

        content = QVBoxLayout()
        content.setContentsMargins(16, 50, 16, 16)   # top 避开浮层标题栏
        content.setSpacing(12)
        content.addWidget(conn_bar)
        content.addWidget(self.splitter, 1)
        right.addLayout(content)

        # 日志默认展开（实时可见连接/读写过程）；用户可点"隐藏日志"折叠
        self._set_log_open(True)

    def _set_log_open(self, show):
        """按目标状态展开/收起日志面板（用 setSizes 控制宽度）。"""
        self._log_open = show
        self.log_panel.setVisible(True)   # 始终可见，靠宽度 0 折叠
        if show:
            self.splitter.setSizes([740, 290])
        else:
            self.splitter.setSizes([1030, 0])
        self.btn_log.setText("隐藏日志" if show else "显示日志")

    def _toggle_log_panel(self):
        """折叠 / 展开右侧日志面板。折叠后页面区独占分屏宽度。"""
        self._set_log_open(not self._log_open)

    # ---------------- ④ 运行日志面板（右侧，可折叠，默认展开）
    def _build_log_card(self):
        dock = Card("运行日志")
        dv = dock.body
        dv.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addStretch(1)
        # 辅助操作：TransparentPushButton（弱化视觉，不抢主操作焦点）
        btn_opendir = TransparentPushButton("打开日志目录")
        btn_opendir.clicked.connect(self.open_log_dir)
        head.addWidget(btn_opendir)
        btn_clear = TransparentPushButton("清空")
        btn_clear.clicked.connect(lambda: self.log.clear())
        head.addWidget(btn_clear)
        dv.addLayout(head)
        self.log = PlainTextEdit()
        self.log.setObjectName("log")
        self.log.setReadOnly(True)
        self.log.setFont(QFont(theme.FONT_MONO, 10))
        self.log.setMinimumHeight(240)
        dv.addWidget(self.log)
        return dock

    # ---------------- 状态机 → 按钮/状态点
    def _wire_state(self):
        self.sm.subscribe(self._on_state)

    def _on_state(self, state):
        # 状态点 + 文案：只有 空闲 / 操作中（不再有"已连接"持久状态）
        color = {AppState.IDLE: theme.FAINT,
                 AppState.WORKING: theme.ACCENT}[state]
        self.dot.setStyleSheet(_status_dot(color))
        self.lbl_state.setText(state.label)
        # lbl_state 是 BodyLabel（Fluent 样式），只覆盖文字色，不覆盖字重/内边距
        self.lbl_state.setStyleSheet("color:%s;" % color)
        # 按钮可用性
        allowed = self.sm.allowed({"connect", "refresh", "gpt", "read",
                                   "write", "erase", "reset"})
        self.btn_connect.setText("停止" if state is AppState.WORKING else "读取分区表")
        self.btn_connect.setEnabled(True)
        for page in (self.tab_part, self.tab_tools, self.tab_reboot,
                     self.tab_features, self.tab_gpt,
                     self.tab_backup, self.tab_super, self.tab_flash,
                     self.tab_payload):
            page.set_enabled(allowed)

    # ---------------- 动作：全自动端口探测与状态显示
    def _detect_mtk_ports(self):
        """只返回匹配 MTK/OPPO 指纹的可用串口 [(设备名, 描述), ...]，排除主板 COM1 等无关口。"""
        out = []
        try:
            import serial.tools.list_ports
            from mtkclient.config.usb_ids import default_ids
            for p in sorted(serial.tools.list_ports.comports(),
                            key=lambda x: x.device):
                desc = p.description or p.device
                low = desc.lower()
                vid_pid_ok = (p.vid in default_ids and p.pid in default_ids[p.vid])
                if vid_pid_ok or p.vid in (0x0E8D, 0x22D9) or "mediatek" in low or "preloader" in low:
                    out.append((p.device, desc))
        except Exception as e:
            self.append_log("[端口] 探测失败: %s\n" % e)
        return out

    def _on_mode_changed(self):
        self._connected_port = ""
        self.refresh_ports()

    def refresh_ports(self):
        """更新只读“可用端口”显示，不向引擎写死任何端口。"""
        mode = self.cmb_mode.currentData() if hasattr(self, "cmb_mode") else "usb"
        if self._connected_port:
            self.txt_port.setText("已获取：%s" % self._connected_port)
            return
        if mode == "usb":
            self.txt_port.setText("自动识别（%s，无需指定端口）" % self._usb_label)
            return
        ports = self._detect_mtk_ports()
        if ports:
            dev, desc = ports[0]
            self.txt_port.setText("可用：%s  %s" % (dev, desc))
        else:
            self.txt_port.setText("自动探测中（未发现 MTK 可用 COM 口）")

    def _setup_port_monitor(self):
        """周期扫描当前可用的 MTK 串口，仅用于界面只读状态提示。"""
        self._port_timer = QTimer(self)
        self._port_timer.setInterval(1000)
        self._port_timer.timeout.connect(self._port_monitor_tick)
        self._port_timer.start()

    def _port_monitor_tick(self):
        if self.busy or self._connected_port:
            return
        mode = self.cmb_mode.currentData() if hasattr(self, "cmb_mode") else "usb"
        if mode != "com":
            return
        ports = self._detect_mtk_ports()
        names = [d for d, _x in ports]
        if getattr(self, "_last_port_names", None) == names:
            return
        self._last_port_names = names
        self.refresh_ports()
        if ports:
            self.append_log("[端口] 自动发现可用 MTK 口：%s（%s）\n" % ports[0])

    def _effective_port(self):
        """按连接模式决定是否传 --serialport（不指定具体口号，COM 固定走 DETECT）。"""
        mode = self.cmb_mode.currentData() if hasattr(self, "cmb_mode") else "usb"
        if mode == "usb":
            return ""
        return "DETECT"

    def _set_da(self, path, log=False):
        self.da_loader = path or ""
        self.btn_da.setText(os.path.basename(self.da_loader) if self.da_loader else "选择 DA…")
        if log:
            self.append_log("[DA] %s\n" % (self.da_loader or "已清空"))

    def _set_preloader(self, path, log=False):
        self.preloader = path or ""
        self.btn_pl.setText(os.path.basename(self.preloader) if self.preloader else "选择 Preloader…")
        if log:
            self.append_log("[Preloader] %s\n" % (self.preloader or "已清空"))

    def _set_auth(self, path, log=False):
        self.auth = path or ""
        self.btn_auth.setText(os.path.basename(self.auth) if self.auth else "选择 Auth…")
        if log:
            self.append_log("[Auth] %s\n" % (self.auth or "已清空"))

    def _on_preset_changed(self):
        """切换机型预设：自动填充 DA / Auth、连接模式与 ME_ID 开关。"""
        preset_id = self.cmb_preset.currentData() if hasattr(self, "cmb_preset") else ""
        preset = config.resolve_preset(preset_id)
        if not preset:
            return
        self._set_da(preset["da"])
        self._set_auth(preset["auth"])
        idx = self.cmb_mode.findData(preset["mode"])
        if idx >= 0:
            self.cmb_mode.setCurrentIndex(idx)
        if hasattr(self, "chk_skip_meid"):
            self.chk_skip_meid.setChecked(preset["skip_meid"])
        self.append_log(
            "[预设] 已切换：%s（模式=%s，DA=%s，Auth=%s）\n"
            % (
                preset["label"],
                preset["mode"].upper(),
                os.path.basename(preset["da"]) or "无",
                os.path.basename(preset["auth"]) or "无",
            )
        )

    def pick_da(self):
        _ok, f, _filt = theme.file_dialog(self, "选择 DA 文件", mode="open",
                                          name_filter="DA (*.bin);;All (*)")
        if f:
            self._set_da(f, log=True)

    def pick_preloader(self):
        _ok, f, _filt = theme.file_dialog(self, "选择 Preloader", mode="open",
                                          name_filter="Preloader (*.bin);;All (*)")
        if f:
            self._set_preloader(f, log=True)

    def pick_auth(self):
        """选择 SLA/DAA 认证文件。mt6991 等机型握手必须带 --auth，
        否则 DA 认证过不去、握手失败（官方 CLI 正常正是因为它带了 auth）。"""
        _ok, f, _filt = theme.file_dialog(self, "选择 Auth 文件", mode="open",
                                          name_filter="Auth (*.auth);;All (*)")
        if f:
            self._set_auth(f, log=True)

    def toggle_connect(self):
        st = self.sm.state
        if st is AppState.WORKING:
            self.abort()
            return
        self._connected_port = ""
        mode = self.cmb_mode.currentData() if hasattr(self, "cmb_mode") else "usb"
        if mode == "usb":
            self.txt_port.setText("正在自动探测 %s 设备…" % self._usb_label)
            self.run_command(["printgpt"], kind="connect", label="读取分区表")
            return
        # COM 模式：不指定具体端口，始终用 DETECT 预启动并在 15ms 高频轮询中自动抢抓
        self.txt_port.setText("正在自动探测可用 MTK COM 口…")
        self.append_log("[端口] COM 模式：已启动全自动端口探测（DETECT），请插线进入 Preloader/BROM…\n")
        self.run_command(["printgpt"], kind="connect", label="自动识别端口并读取分区表", port_override="DETECT")

    def abort(self):
        """停止当前操作。命令全走持久 server 会话，这里必须停掉 server 子进程。

        杀掉 server 子进程会让 run() 收到 EOF → break 退出线程，但该命令不会
        正常发 done(END)，因此这里手动复位忙碌状态，并用 _aborting 忽略随后
        可能触发的收尾 done（EOF 路径的 _flush_current）。
        """
        # 写/擦进行中强杀 server 会让该分区数据不完整（M3-B）：taskkill /F 掐断
        # DA 会话，正在写的分区停在未完成态。读/连接操作中止无害，但写/擦要让
        # 用户明确知道后果再决定。设备侧最终影响（是否只需重刷该分区）待真机
        # 验证，故这里只给匹配风险等级的二次确认，不臆断可逆性。
        if getattr(self, "_cur_kind", None) in ("write", "erase"):
            if not confirm(self, "危险：正在写入/擦除",
                           "当前正在写/擦分区，中途停止会掐断 DA 会话，让该分区"
                           "数据处于不完整状态。\n\n"
                           "确定停止吗？停止后请重新刷写受影响的分区。",
                           yes="停止", cancel="继续刷完"):
                return
        self._aborting = True
        self._seq = None          # 清空待执行序列，避免停止后继续跑下一步
        self._seq_done = None
        self._srv_cb = None       # 丢弃挂起的回调
        # 停掉持久 server 会话（现代码全部走它）
        srv = getattr(self, "_srv_session", None)
        if srv is not None and srv.isRunning():
            srv.stop()
            srv._kill_tree()      # 立即杀子进程，让线程快速收尾
        # 兼容旧的 MtkWorker 路径（已停用，保留兜底）
        if self.worker is not None:
            self.worker.stop()
            try:
                self.worker._kill_tree()
            except Exception:
                pass
        # 复位忙碌状态与 UI（server 被杀不会走正常 done 收尾）
        self.busy = False
        self._connected_port = ""
        self.refresh_ports()
        self.sm.state = AppState.IDLE
        self.lbl_op.setText("已中止")
        self.append_log("[中止] 已停止当前任务\n")

    # ---------------- 退出清理：避免 QThread 在运行中被销毁导致 abort
    def closeEvent(self, event):
        # 兼容旧的 MtkWorker 路径（已停用）
        w = self.worker
        if w is not None and w.isRunning():
            w.stop()
            if not w.wait(8000):
                try:
                    w._kill_tree()
                except Exception:
                    pass
                w.wait(3000)
        # 停掉持久 server 会话（若有）：先杀子进程再等线程，避免
        # "QThread: Destroyed while thread is still running" 与遗留孤儿进程。
        # 注意：持久会话空闲时 isRunning() 也为 True（线程在等命令），所以
        # "是否有任务"要判 self.busy，不能判 isRunning()——否则空闲关窗也弹确认框。
        srv = getattr(self, "_srv_session", None)
        if srv is not None and srv.isRunning():
            if self.busy:
                ok = confirm(self, "任务正在运行",
                             "有任务正在进行（如正在等待设备/读写分区）。\n"
                             "关闭窗口会中止该任务，确定退出吗？",
                             yes="中止任务并退出", cancel="取消")
                if not ok:
                    event.ignore()
                    return
            srv.stop()
            try:
                srv._kill_tree()
            except Exception:
                pass
            if not srv.wait(8000):
                try:
                    srv._kill_tree()
                except Exception:
                    pass
                srv.wait(3000)
        event.accept()

    # ---------------- 命令执行入口
    def _ensure_srv_session(self, port_override=None):
        """懒创建持久 server 会话（握手一次），并连接其信号。

        会话一旦创建即复用（同一 DA，不再握手）；base_args（auth/loader/
        preloader/serialport）在启动时固定，端口变化需重连才会生效。
        返回 True=会话已就绪可提交；False=启动失败。
        """
        srv = getattr(self, "_srv_session", None)
        if srv is not None and srv.isRunning():
            # 线程存活：只有子进程也活着才复用。子进程已死（超时/中止后 run() 已
            # break、正在收尾）时，复用会让 submit() 的命令进 _cmdq 却无人消费、
            # done 永不发出，busy 永久卡死（M2）。故等待线程真正结束（收尾窗口
            # 毫秒级），再走下方"断开信号+重建"分支拿到一个全新会话。
            if srv.proc is not None and srv.proc.poll() is None:
                return True
            srv.wait(300)   # 收尾窗口毫秒级，300ms 足够；超时也继续往下重建
        # 旧会话已停止（中止/异常结束）：断开信号并安排回收，避免重复连接与泄漏
        if srv is not None:
            try:
                srv.disconnect()
            except Exception:
                pass
            srv.deleteLater()
            self._srv_session = None
        base = self._build_base_args(port_override)
        srv = MtkServerSession(base, kind="connect", parent=self)
        self._srv_session = srv
        self._active_parser = srv.session
        srv.line.connect(self.append_log)
        srv.line.connect(self.tab_gpt.on_log_line)
        srv.storage.connect(self.tab_gpt.on_storage_detected)   # DA 探测的存储类型回填
        srv.progress.connect(self.on_progress)
        srv.device.connect(self.on_device)
        srv.partition.connect(self.tab_part.on_partition)
        srv.done.connect(self._on_srv_done)
        srv.start()
        return True

    def _on_srv_done(self, rc, text, timed_out):
        """server 会话单条命令完成：走与 on_done 相同的收尾逻辑。"""
        # 中止导致的收尾（EOF 触发 _flush_current）不覆盖"已中止"状态，也不复位
        # busy（abort() 已自行复位）。但本次已解析到的分区表/设备元数据仍要回填
        # （M3-A）：否则中止一次"读取分区表"后，即便设备已成功吐出 GPT，分区表页
        # 仍停在旧数据、device_meta 仍为空。这里只做无副作用的回填，不改状态机。
        if self._aborting:
            p = self._active_parser
            if p is not None and p.partition_meta:
                self.tab_part.load_session(p)
                self.tab_backup.refresh()
            if p is not None and p.sector_size:
                self.device_meta = {
                    "sector_size": p.sector_size,
                    "total_sectors": p.total_sectors,
                    "disk_size": p.disk_size,
                }
                if p.disk_size:
                    self.tab_gpt.on_disk_detected(p.disk_size)
            return
        self.busy = False
        self._after_command(rc, timed_out, parser=self._active_parser)
        cb = getattr(self, "_srv_cb", None)
        self._srv_cb = None
        if cb is not None:
            cb(rc, timed_out)

    def _build_base_args(self, port_override=None):
        """组装 server 会话的基础参数（auth/loader/preloader/serialport 前缀）。

        这些参数对整个会话固定，server 进程只在启动时用一次（握手一次）。
        """
        full = []
        if self.da_loader:
            full = ["--loader", self.da_loader] + full
        if self.auth:
            full = ["--auth", self.auth] + full
        if self.preloader:
            full = ["--preloader", self.preloader] + full
        port = port_override if port_override else self._effective_port()
        if port:
            full = ["--serialport", port] + full
        # ME_ID(0xE1) 跳过开关：勾选=默认（config 已 True，不传参）；取消勾选=显式
        # 传 --no-skip-meid 覆盖 config 默认，正常请求 ME_ID。在握手时读取，
        # 故改勾选后下次连接生效。
        try:
            if not self.chk_skip_meid.isChecked():
                full.append("--no-skip-meid")
        except AttributeError:
            pass
        return full

    def run_command(self, args, kind, label, cb=None, port_override=None):
        if self.busy:
            self.append_log("[忙] 已有任务在运行\n")
            return
        # 走持久 server 会话：握手一次，命令复用同一 DA（不再每步重新握手）。
        # base_args（auth/loader/preloader/serialport）在会话启动时固定；
        # 此处只提交命令本身。
        #
        # 顺序关键（M2）：先确认会话真的可用（_ensure_srv_session 内部已区分
        # "线程+子进程都活着"与"正在收尾的死会话"），再置 busy。若先 busy=True
        # 再发现会话建不起来，UI 会永久卡在"操作中"且不回滚。这里失败即返回、
        # 不置 busy，保持界面可用。
        if not self._ensure_srv_session(port_override):
            self.append_log("[错误] 无法建立设备会话，命令未提交\n")
            self.sm.state = AppState.IDLE
            return
        self.busy = True
        self._aborting = False   # 新命令清除上次的中止标志
        self._cur_kind = kind    # 记录当前操作类型，供 abort() 判断是否写/擦（M3-B）
        self.sm.state = AppState.WORKING
        self.lbl_op.setText(label)
        self._render_progress(0)
        self.append_log("[server] %s\n" % " ".join(args))

        self._active_parser = self._srv_session.session
        self._srv_cb = cb
        self._srv_session.submit(args, 14400)

    def _render_progress(self, pct):
        """把当前步百分比渲染到进度条；多步序列时换算成整体进度。

        单命令：直接显示 pct。
        序列：overall = (已完成步数 + 当前步 pct/100) / 总步数 × 100，
        让"提取/备份/刷入多个分区"时进度条反映整体而非单步（单步会反复 0→100）。
        pct 夹到 0..100。
        """
        pct = max(0, min(100, int(pct)))
        if self._seq and self._seq_total > 0:
            completed = max(0, self._seq_index - 1)   # 当前步之前已完成的步数
            pct = int((completed + pct / 100.0) / self._seq_total * 100)
            pct = max(0, min(100, pct))
        self.progress.setValue(pct)
        self.lbl_pct.setText("%d%%" % pct)

    def on_progress(self, pct):
        self._render_progress(pct)

    def on_device(self, ev):
        key = ev["field"]
        val = str(ev["value"])
        if key == "port":
            self._connected_port = val
            if hasattr(self, "txt_port"):
                self.txt_port.setText("已获取：%s" % val)
        if key in self.kv:
            lbl = self.kv[key]
            lbl.setText(val)
            low = val.lower()
            if key == "port" and val and val != "—":
                lbl.setStyleSheet("color: #34d399; font-weight: 600;")
            elif key in ("sbc", "daa"):
                if "disabled" in low or "false" in low or "bypassed" in low or "off" in low:
                    lbl.setStyleSheet("color: #34d399; font-weight: 600;")
                elif "enabled" in low or "true" in low:
                    lbl.setStyleSheet("color: #f59e0b; font-weight: 600;")

    def on_done(self, rc, timed_out, cb=None):
        self.busy = False
        self._after_command(rc, timed_out,
                            parser=(self.worker.session if self.worker else None),
                            log_path=(getattr(self.worker, "log_path", "")
                                      if self.worker else ""))
        self.worker = None
        # 若本命令属于一个多步序列，通知控制器推进下一步
        if cb is not None:
            cb(rc, timed_out)

    def _after_command(self, rc, timed_out, parser=None, log_path=""):
        """命令收尾共用逻辑（MtkWorker 路径与 server 会话路径共用）。

        parser: 当前活跃的 sess.Session 解析器（含 partition_meta/sector_size）。
        """
        if rc == 0 and not timed_out:
            self.append_log("[完成] 退出码 0\n")
            # 序列进行中不强制打满 100：整体进度由各步 on_progress 推进，
            # 否则每步收尾都会跳到 100% 再回落，整体进度条反复横跳。
            if not self._seq:
                self.lbl_op.setText("操作完成")
                self._render_progress(100)
        else:
            reason = "超时" if timed_out else ("退出码 %s" % rc)
            self.append_log("[失败] %s\n" % reason)
            self.lbl_op.setText("失败：%s" % reason)
            if not self._connected_port:
                self.refresh_ports()
        # 无论成败，操作结束即回到空闲（不维护持久连接状态）
        self.sm.state = AppState.IDLE
        # 回填分区表（若本次解析到 GPT）
        if parser and parser.partition_meta:
            self.tab_part.load_session(parser)
            self.tab_backup.refresh()
        # 持久化设备元数据（备份/恢复的目标匹配校验要用：扇区/容量）
        if parser and parser.sector_size:
            self.device_meta = {
                "sector_size": parser.sector_size,
                "total_sectors": parser.total_sectors,
                "disk_size": parser.disk_size,
            }
        # 回填 GPT 页磁盘容量（来自 "Total disk size"，供生成 GPT 镜像用实际容量）
        if parser and parser.disk_size:
            self.tab_gpt.on_disk_detected(parser.disk_size)
        # 提示日志文件位置（界面滚动快，文件里是完整原始输出）
        if log_path:
            self.append_log("[日志] 完整输出已存：%s\n" % log_path)

    # ---------------- 多步顺序执行（顺序刷写等）
    def run_sequence(self, steps, label, done=None, timeout=14400, kind="write"):
        """顺序执行多条 mtkclient 命令，每步完成后再启动下一步。

        steps:  [(args_list, step_label), ...]
        done:   全部完成后的回调 done(results)，results 为 [(rc, step_label), ...]
        任一步失败（rc!=0）即中止整个序列并回调。
        """
        if self.busy:
            self.append_log("[忙] 已有任务在运行，无法开始序列\n")
            return
        self._seq = list(steps)
        self._seq_index = 0
        self._seq_total = len(self._seq)   # 总步数，供整体进度换算
        self._seq_label = label
        self._seq_done = done
        self._seq_timeout = timeout
        self._seq_kind = kind
        self._seq_results = []
        self._seq_best_effort = False   # 当前步是否尽力而为（失败不中止序列）
        self.append_log("[序列] %s，共 %d 步\n" % (label, len(self._seq)))
        self._render_progress(0)   # 序列起点，进度条归零
        self._run_seq_next()

    def _run_seq_next(self):
        if not self._seq:
            return
        if self._seq_index >= len(self._seq):
            # 全部完成
            results = self._seq_results
            label = self._seq_label
            done = self._seq_done
            self._seq = None
            self._seq_done = None
            self.append_log("[序列] %s 全部完成（%d/%d）\n" % (label, len(results), len(results)))
            # 序列收尾：进度条打满 + 文案标明整个序列完成（而非最后一步完成）
            self.lbl_op.setText("%s 完成（%d/%d）" % (label, len(results), len(results)))
            self._render_progress(100)
            if done is not None:
                done(results)
            return
        step = self._seq[self._seq_index]
        # 步骤支持三元素 (args, label, best_effort)；两元素视为 best_effort=False。
        # best_effort=True 的步骤失败不中止序列（如 SGPT 盘尾写入，部分 UFS 越界
        # 必然失败，但 primary 才是启动关键，不应因此中断后续分区恢复）。
        args, step_label = step[0], step[1]
        self._seq_best_effort = len(step) > 2 and bool(step[2])
        self._seq_index += 1
        seq_label = "%s %d/%d · %s" % (self._seq_label, self._seq_index,
                                       len(self._seq), step_label)
        self.append_log("[序列] → %s\n" % seq_label)
        self.run_command(args, self._seq_kind, seq_label, cb=self._on_seq_step_done)

    def _on_seq_step_done(self, rc, timed_out):
        step_label = self._seq[self._seq_index - 1][1] if self._seq else ""
        self._seq_results.append((rc, step_label))
        if (rc != 0 or timed_out) and not getattr(self, "_seq_best_effort", False):
            # 非尽力而为的步骤失败才中止整个序列；best_effort 步骤（如 SGPT 盘尾）
            # 失败只记录，继续后续步骤
            reason = "超时" if timed_out else "退出码 %s" % rc
            self.append_log("[序列] 第 %d 步失败（%s），中止后续步骤\n"
                            % (self._seq_index, reason))
            results = self._seq_results
            done = self._seq_done
            self._seq = None
            self._seq_done = None
            if done is not None:
                done(results)
            return
        self._run_seq_next()

    # ---------------- 日志
    def open_log_dir(self):
        """打开日志目录（界面日志滚动快，完整原始输出在文件里）。"""
        config.ensure_dirs()
        path = config.DIR_LOG
        try:
            if os.name == "nt":
                os.startfile(path)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            self.append_log("[日志] 打开目录失败: %s\n目录: %s\n" % (e, path))

    def append_log(self, text):
        if not text:
            return
        try:
            cur = self.log.textCursor()
            cur.movePosition(QTextCursor.End)
            for line in text.splitlines(keepends=True):
                fmt = QTextCharFormat()
                if any(k in line for k in ("[错误]", "[失败]", "[中止]", "[LIB]", "ERROR", "Error", "NAK")):
                    fmt.setForeground(QColor("#f87171"))
                elif any(k in line for k in ("[OK]", "[完成]", "[SELFTEST]", "Successfully", "accepted")):
                    fmt.setForeground(QColor("#34d399"))
                elif any(k in line for k in ("[USB]", "[DAXML]", "[server]", "DAXML")):
                    fmt.setForeground(QColor("#f59e0b"))
                elif any(k in line for k in ("[INFO]", "[端口]", "[预设]", "[主题]")):
                    fmt.setForeground(QColor("#60a5fa"))
                cur.insertText(line, fmt)
            self.log.setTextCursor(cur)
            self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())
        except Exception:
            pass
