# -*- coding: utf-8 -*-
"""scatter 固件包刷写页：解析 scatter → 勾选分区 → preflight → 按名 w 刷写。

与 Super 重组页互补：本页刷 scatter 固件包里的普通分区（boot/modem/tee/...），
super 动态分区容器不在本页（走 Super 重组页单独合成）。

核心流程：
    选固件包 → flash_plan.build_plan 解析出可刷分区 → 表格勾选 →
    （sparse 镜像先展开成 raw）→ preflight 校验 → 确认 → run_sequence 按名 w。

安全设计：
    - 危险分区（userdata/一机一码）默认不勾 + 危险标记 + 刷写前二次确认；
    - preloader 默认不勾（boot 区，刷错槽变砖），引导用户走分区表页的激活槽检测；
    - sparse 未展开时 preflight 报错拦下，不会把稀疏元数据刷进分区。
"""
import os
import tempfile

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QTableWidgetItem, QVBoxLayout,
    QWidget,
)
from ..fluent import (
    PushButton, PrimaryPushButton, LineEdit, TableWidget, ComboBox,
    confirm, notify_warning, notify_error, notify_success,
    Card, BodyLabel, HintCard, FlowLayout,
)

from .. import config, theme
from .. import flash_plan as fp
from .. import sparse
from .. import payload as pl
from .payload_page import PayloadWorker


def _hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%.0f %s" if u == "B" else "%.2f %s") % (n, u)
        n /= 1024
    return "%.2f GB" % n


class FlashPage(QWidget):
    """scatter / payload 固件刷写页。

    两种来源，共用同一张勾选表 + 刷写链路：
      - scatter 固件包目录：build_plan 解析，按名 w（地址由设备 GPT 定位）。
      - 含 payload.bin 的 ZIP：payload.scan 列出分区，只解包勾选项再按名 w；
        super 逻辑分区置灰排除（写了会毁 super 容器）。
    """

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._items = []          # list[flash_plan.FlashItem]
        self._expand_dir = None   # sparse 展开的临时目录（刷写时创建，用完清理）
        self._backup_names = set()  # 用户备份 manifest.json 里已有的分区名
        # payload（ZIP 含 payload.bin）来源状态：非空 = 当前清单来自 payload。
        self._payload_source = ""
        self._payload_dir = None  # payload 解包的临时目录
        self._extract_worker = None
        self._allowed = set()     # 最近一次 set_enabled 传入的可用操作集
        self._name_map = {}       # payload A/B：原分区名 → 设备 GPT 实际名（boot→boot_a）
        self._build()

    # ---------------- UI
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            "解析 scatter 固件包，勾选要刷的分区，按分区名写入（地址由设备 GPT 定位）。"
            "危险分区（userdata/一机一码）默认不勾；sparse 镜像会自动展开；"
            "preloader 走分区表页的激活槽检测更安全。\n"
            "选含 payload.bin 的 ZIP：本页列出其分区，只解包你勾选的分区再刷入。"
            "其中 super 逻辑分区（system/vendor/product…）不能按名刷，会置灰排除。",
            level="info"))

        # ---- 固件包（scatter 目录，或含 payload.bin 的 ZIP——后者引导去 payload 页）
        gin = Card("固件包")
        g = gin.body
        r1 = QHBoxLayout()
        r1.addWidget(BodyLabel("固件包"))
        self.in_pkg = LineEdit()
        self.in_pkg.setPlaceholderText(
            "选 scatter 固件包目录（含 IMAGES/...scatter.xml），或含 payload.bin 的 .zip")
        r1.addWidget(self.in_pkg, 1)
        self.b_pkg = PushButton("浏览目录…")
        self.b_pkg.clicked.connect(self._browse_pkg)
        r1.addWidget(self.b_pkg)
        self.b_zip = PushButton("选 ZIP…")
        self.b_zip.clicked.connect(self._browse_zip)
        r1.addWidget(self.b_zip)
        g.addLayout(r1)

        bar = FlowLayout()
        bar.setHorizontalSpacing(15)
        bar.setVerticalSpacing(8)
        self.btn_parse = PushButton("解析固件包")
        self.btn_parse.clicked.connect(self._parse)
        bar.addWidget(self.btn_parse)
        self.btn_sel_rec = PushButton("选推荐（非危险）")
        self.btn_sel_rec.clicked.connect(self._select_recommended)
        bar.addWidget(self.btn_sel_rec)
        self.btn_sel_all = PushButton("全选")
        self.btn_sel_all.clicked.connect(lambda: self._set_all(True))
        bar.addWidget(self.btn_sel_all)
        self.btn_sel_none = PushButton("全不选")
        self.btn_sel_none.clicked.connect(lambda: self._set_all(False))
        bar.addWidget(self.btn_sel_none)
        g.addLayout(bar)

        self.lbl_detect = BodyLabel("未解析。")
        self.lbl_detect.setWordWrap(True)
        g.addWidget(self.lbl_detect)
        v.addWidget(gin)

        # ---- 备份联动（可选）：选用户备份，自动取消勾选备份里已有的分区
        # 一机一码/nvram 等应从用户备份恢复，不该用固件包版本覆盖——这是防变砖关键。
        gb = Card("备份联动（推荐）")
        gb_body = gb.body
        rb = QHBoxLayout()
        rb.addWidget(BodyLabel("备份目录"))
        self.in_backup = LineEdit()
        self.in_backup.setPlaceholderText("选择备份目录（含 manifest.json），自动跳过其中已有分区")
        rb.addWidget(self.in_backup, 1)
        b_bak = PushButton("浏览…")
        b_bak.clicked.connect(self._browse_backup)
        rb.addWidget(b_bak)
        self.btn_apply_backup = PushButton("取消勾选备份已有分区")
        self.btn_apply_backup.clicked.connect(self._apply_backup)
        rb.addWidget(self.btn_apply_backup)
        gb_body.addLayout(rb)
        self.lbl_backup = BodyLabel("未选择备份。选好后点右侧按钮，自动跳过备份里已有的分区。")
        self.lbl_backup.setWordWrap(True)
        gb_body.addWidget(self.lbl_backup)
        v.addWidget(gb)

        # ---- 分区表
        self.table = TableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["", "分区", "分组", "大小", "镜像 / 说明"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setColumnWidth(0, 36)      # Windows 复选框更宽，30px 会裁对号
        self.table.setColumnWidth(1, 250)     # 分区名（含标记后缀），加宽防截断
        self.table.setColumnWidth(2, 110)
        self.table.setColumnWidth(3, 90)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setMinimumHeight(320)
        # 勾选变化 → 回写 _items[].selected + 更新计数（填充期间由 _populating 屏蔽）
        self.table.itemChanged.connect(self._on_item_changed)
        v.addWidget(self.table, 1)

        # ---- 刷写
        gout = Card("刷写")
        g = gout.body
        # 目标槽位（payload A/B 设备用）：payload 用无后缀名（boot），A/B 设备 GPT 是
        # boot_a/boot_b，需按用户所选槽补后缀才能 `w` 定位。自动检测不可靠，故让用户选。
        row_slot = QHBoxLayout()
        row_slot.setSpacing(15)
        row_slot.addWidget(BodyLabel("目标槽位"))
        self.cmb_slot = ComboBox()
        self.cmb_slot.addItems(["A", "B"])
        self.cmb_slot.setCurrentText("A")
        self.cmb_slot.setMaximumWidth(90)
        row_slot.addWidget(self.cmb_slot)
        self.lbl_slot = BodyLabel(
            "payload 刷写用：A/B 设备把 boot 等无后缀分区刷到你选的槽（boot_A/boot_B）。"
            "scatter 包名字本就带槽位，此项忽略。")
        self.lbl_slot.setWordWrap(True)
        row_slot.addWidget(self.lbl_slot, 1)
        g.addLayout(row_slot)

        btns = QHBoxLayout()
        btns.setSpacing(15)
        self.btn_flash = PrimaryPushButton("刷写所选分区")
        self.btn_flash.setObjectName("danger")
        self.btn_flash.clicked.connect(self._start_flash)
        btns.addWidget(self.btn_flash)
        self.btn_abort = PushButton("中止解包")
        self.btn_abort.clicked.connect(self._abort_extract)
        self.btn_abort.setEnabled(False)
        btns.addWidget(self.btn_abort)
        self.lbl_count = BodyLabel("先解析固件包")
        self.lbl_count.setWordWrap(True)
        btns.addWidget(self.lbl_count, 1)
        g.addLayout(btns)
        self.lbl_status = BodyLabel("就绪。")
        self.lbl_status.setWordWrap(True)
        g.addWidget(self.lbl_status, 1)
        v.addWidget(gout)

    # ---------------- 浏览 / 解析
    def _browse_pkg(self):
        cur = self.in_pkg.text().strip() or config.WORK
        _ok, d = theme.file_dialog(self, "选择固件包目录", cur, mode="dir")
        if d:
            self.in_pkg.setText(d)
            self._parse()

    def _browse_zip(self):
        """选含 payload.bin 的 .zip（不解压，仅识别后引导到 payload 解包页）。"""
        cur = os.path.dirname(self.in_pkg.text().strip()) or config.WORK
        # mode="open" 时 file_dialog 返回 (exec, 路径, 过滤器) 三个值
        _ok, f, _filt = theme.file_dialog(
            self, "选择含 payload.bin 的 ZIP", cur, mode="open",
            name_filter="固件包 (*.zip);;All (*)")
        if f:
            self.in_pkg.setText(f)
            self._parse()

    def _browse_backup(self):
        cur = self.in_backup.text().strip() or os.path.dirname(config.WORK)
        _ok, d = theme.file_dialog(self, "选择备份目录（含 manifest.json）", cur, mode="dir")
        if d:
            self.in_backup.setText(d)

    def _apply_backup(self):
        """解析备份 manifest.json，取消勾选备份里已有的分区（这些应从备份恢复）。

        一机一码/nvram/persist 等不该用固件包版本覆盖——用用户自己的备份恢复才安全。
        需先解析固件包（_items 非空）。
        """
        if not self._items:
            notify_warning(self, "提示", "请先解析固件包，再应用备份联动。")
            return
        bak = self.in_backup.text().strip()
        manifest = os.path.join(bak, "manifest.json") if bak else ""
        if not bak or not os.path.isfile(manifest):
            notify_warning(self, "提示", "备份目录里没找到 manifest.json。")
            return
        try:
            self._backup_names = fp.load_backup_names(manifest)
        except Exception as e:
            notify_error(self, "解析备份失败", "%s" % e)
            return
        # 取消勾选备份里已有的分区（槽位后缀感知：boot ↔ 备份里的 boot_a/boot_b）
        skipped = []
        matched = []
        self._populating = True
        for r, it in enumerate(self._items):
            if fp.backup_covers(it.name, self._backup_names):
                matched.append(it.name)
                if it.selected and not it.logical:
                    it.selected = False
                    self.table.item(r, 0).setCheckState(Qt.Unchecked)
                    skipped.append(it.name)
        self._populating = False
        self._update_count()
        if skipped:
            head = ("备份含 %d 个分区，已取消勾选 %d 个（本次刷写不覆盖它们；"
                    "如需还原请到「备份恢复」页手动恢复）：" % (
                len(self._backup_names), len(skipped)))
        elif matched:
            head = ("备份含 %d 个分区，覆盖当前列表 %d 个，但这些本就未勾选"
                    "（逻辑/危险分区），无需取消。" % (len(self._backup_names), len(matched)))
        else:
            head = ("备份含 %d 个分区，但与当前列表的分区名没有对应（含槽位后缀比对），"
                    "无可取消项。" % len(self._backup_names))
        self.lbl_backup.setText(
            head + ("\n" + "、".join(skipped[:10]) + ("…" if len(skipped) > 10 else "")
                    if skipped else ""))
        notify_success(self, "备份联动",
                       "备份 %d 个分区，本次取消勾选 %d 个。" % (len(self._backup_names), len(skipped)))

    def _parse(self):
        pkg = self.in_pkg.text().strip()
        if not pkg:
            notify_warning(self, "提示", "请先选择固件包目录或 ZIP。")
            return
        # ZIP：本工具不解压。含 payload.bin → 内联列出分区；否则不支持。
        if pkg.lower().endswith(".zip"):
            self._handle_zip(pkg)
            return
        if not os.path.isdir(pkg):
            notify_warning(self, "提示", "请先选择有效的固件包目录。")
            return
        try:
            items, warns = fp.build_plan(pkg, "ufs")
        except Exception as e:
            notify_error(self, "解析失败", "%s" % e)
            return
        # 切回 scatter 来源：清掉可能残留的 payload 状态（两来源互斥）。
        self._payload_source = ""
        self._name_map = {}
        self._items = items
        self._fill_table()
        dl = sum(1 for i in items if i.selected)
        self.lbl_detect.setText(
            "解析出 %d 个可刷分区，默认勾选 %d 个，%d 条提示。"
            % (len(items), dl, len(warns)))
        self._update_count()
        for w in warns:
            self.main.append_log("[scatter] %s\n" % w)

    def _handle_zip(self, zip_path):
        """ZIP 固件包：本工具**不解压**。

        含 payload.bin → 内联列出其分区（payload.scan 按 offset 直读、不落盘），
        用户勾选后只解包选中项再刷入。不含 payload.bin（如 scatter-in-zip）→ 不支持，
        提示用户自行解压出 scatter 目录后再用本页。
        """
        try:
            has = fp.zip_has_payload(zip_path)
        except Exception as e:
            notify_error(self, "读取 ZIP 失败", "%s" % e)
            return
        if not has:
            notify_warning(
                self, "该 ZIP 里没有 payload.bin",
                "本工具不对 ZIP 做解压（不处理 scatter-in-zip）。\n\n"
                "请先自行解压出 scatter 固件包目录，再用「浏览目录…」选择它；\n"
                "或改用含 payload.bin 的 OTA ZIP。")
            return
        try:
            parts = pl.scan(zip_path)
        except pl.PayloadError as e:
            notify_error(self, "解析 payload 失败", "%s" % e)
            return
        if not parts:
            notify_warning(self, "提示", "payload 里没有解析到分区。")
            return
        self._payload_source = zip_path
        self._items = fp.payload_items(parts)
        self._fill_table()
        n_logical = sum(1 for i in self._items if i.logical)
        n_sel = sum(1 for i in self._items if i.selected)
        self.lbl_detect.setText(
            "payload 含 %d 个分区：可刷 %d 个（已默认勾选），"
            "super 逻辑分区 %d 个（已置灰排除）。勾选后点「刷写所选分区」，"
            "只解包勾选项再刷入。" % (len(self._items), n_sel, n_logical))
        self._update_count()
        self.main.append_log("[payload] %s：共 %d 分区（可刷 %d，逻辑 %d）\n"
                             % (os.path.basename(zip_path), len(self._items),
                                n_sel, n_logical))

    def _fill_table(self):
        self._populating = True
        self.table.setRowCount(0)
        for i, it in enumerate(self._items):
            row = self.table.rowCount()
            self.table.insertRow(row)
            chk = QTableWidgetItem()
            if it.logical:
                # super 逻辑分区：置灰不可勾（防误选，写了会毁 super 容器）
                chk.setFlags(Qt.ItemIsEnabled)
                chk.setCheckState(Qt.Unchecked)
            else:
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                chk.setCheckState(Qt.Checked if it.selected else Qt.Unchecked)
            self.table.setItem(row, 0, chk)
            # 危险/逻辑/sparse/preloader/super/pending 在分区名后加标记
            tag = ""
            if it.logical:
                tag = "逻辑"
            elif it.danger:
                tag = "危险"
            elif it.name == fp.SUPER_NAME:
                tag = "需合成" if it.needs_synth else "super"
            elif it.pending:
                tag = "待解包"
            elif it.sparse:
                tag = "sparse"
            elif it.parttype:
                tag = "boot区"
            self.table.setItem(row, 1, QTableWidgetItem(
                it.name + ("（%s）" % tag if tag else "")))
            self.table.setItem(row, 2, QTableWidgetItem(it.group))
            self.table.setItem(row, 3, QTableWidgetItem(_hsize(it.size)))
            desc = os.path.basename(it.image) if it.image else ""
            if it.logical:
                desc = it.danger
            elif it.name == fp.SUPER_NAME:
                # super：已合成则显示镜像，未合成则提示去 Super 重组页生成
                desc = ("已合成 super.img，可勾选刷写" if not it.needs_synth
                        else "未合成 super.img —— 请先到「Super 重组」页生成")
            elif it.danger:
                desc = it.danger
            elif it.pending:
                desc = "勾选后从 payload 解包再刷入"
            elif it.sparse:
                desc = "sparse 镜像（刷写时自动展开）"
            elif it.parttype:
                desc = "boot 区（--parttype %s）" % it.parttype
            self.table.setItem(row, 4, QTableWidgetItem(desc))
        self._populating = False

    # ---------------- 勾选
    def _on_item_changed(self, item):
        if getattr(self, "_populating", False):
            return
        if item.column() == 0:
            row = item.row()
            if row < len(self._items):
                self._items[row].selected = (
                    self.table.item(row, 0).checkState() == Qt.Checked)
            self._update_count()

    def _set_all(self, on):
        self._populating = True
        for r in range(self.table.rowCount()):
            self.table.item(r, 0).setCheckState(
                Qt.Checked if on else Qt.Unchecked)
        self._populating = False
        for it in self._items:
            it.selected = on
        self._update_count()

    def _select_recommended(self):
        """选推荐集：排除危险分区（userdata/一机一码）。sparse/preloader 仍可勾。"""
        self._populating = True
        for r, it in enumerate(self._items):
            it.selected = not it.danger
            self.table.item(r, 0).setCheckState(
                Qt.Checked if it.selected else Qt.Unchecked)
        self._populating = False
        self._update_count()

    def _selected(self):
        return [it for it in self._items if it.selected]

    def _update_count(self):
        sel = len(self._selected())
        total = len(self._items)
        self.lbl_count.setText("已选 %d / 共 %d 个分区" % (sel, total)
                               if total else "先解析固件包")

    # ---------------- 刷写
    def _start_flash(self):
        # payload 来源：只解包勾选项再刷入（与 scatter 流分派）
        if self._payload_source:
            self._flash_payload()
            return
        sel = self._selected()
        if not sel:
            notify_warning(self, "提示", "请先勾选要刷写的分区。")
            return
        # 勾了 super 但尚未合成 super.img → 拦下，引导去 Super 重组页生成
        sup_pending = [it for it in sel if it.name == fp.SUPER_NAME and it.needs_synth]
        if sup_pending:
            notify_warning(
                self, "super 尚未合成",
                "你勾选了 super，但固件包里没有已合成的 super.img。\n\n"
                "请先到「Super 重组」页用 oplus_super_packer 合成 super.img，"
                "再回来勾选刷写；或取消勾选 super 只刷其它分区。")
            return
        if not self.main.device_meta.get("sector_size"):
            notify_warning(self, "提示", "请先连接设备并读取分区表。")
            return

        # sparse 需先展开成 raw（preflight 会拦未展开的）
        expand_map = {}
        sparse_items = [it for it in sel if it.sparse]
        if sparse_items:
            if not confirm(self, "展开 sparse 镜像",
                           "所选含 %d 个 sparse 镜像，需先展开成 raw（占用临时磁盘空间）"
                           "再刷写。确定继续？" % len(sparse_items)):
                return
            try:
                expand_map = self._expand_sparse(sparse_items)
            except Exception as e:
                notify_error(self, "sparse 展开失败", "%s" % e)
                return

        errors, warns = fp.preflight(self._items)
        # 只关心勾选项的 preflight 结果（build_commands 也只取勾选项）
        if errors:
            notify_error(self, "preflight 未通过", "\n".join(errors))
            return

        names = [it.name for it in sel]
        danger = [it.name for it in sel if it.danger]
        msg = ("将按分区名写入 %d 个分区：\n%s\n\n" % (len(sel),
              "、".join(names[:8]) + ("…" if len(names) > 8 else "")))
        if danger:
            msg += "含危险分区：%s（不可恢复）\n\n" % "、".join(danger)
        msg += "该操作会覆盖设备分区数据，不可撤销。确定继续？"
        if not confirm(self, "确认刷写固件包", msg):
            return

        steps = fp.build_commands(self._items, expand_map=expand_map)
        if not steps:
            notify_warning(self, "提示", "没有可刷写的分区。")
            return
        self.main.run_sequence(steps, "scatter 刷写固件包", kind="write")

    def _expand_sparse(self, sparse_items):
        """把 sparse 镜像串行展开到临时目录（避免并发放大磁盘峰值），返回 {分区名: raw路径}。"""
        expand_map = {}
        self._expand_dir = tempfile.mkdtemp(prefix="mtkflash_sparse_")
        for it in sparse_items:
            dst = os.path.join(self._expand_dir, "raw_%s.img" % it.name)
            self.main.append_log("[scatter] 展开 sparse：%s → %s\n"
                                 % (os.path.basename(it.image), it.name))
            sparse.expand(it.image, dst)
            expand_map[it.name] = dst
        return expand_map

    def _device_gpt_names(self):
        """取设备 GPT 分区名集合（连接/读取分区表后由 session 解析得到）。

        返回 set[str]；尚未读取到 GPT 时返回 None（调用方提示先读分区表）。
        """
        p = getattr(self.main, "_active_parser", None)
        meta = getattr(p, "partition_meta", None) if p is not None else None
        if not meta:
            return None
        return set(meta.keys())

    # ---------------- payload：只解包勾选项 → 刷入
    def _flash_payload(self):
        """payload 来源刷写：只解包勾选的非逻辑分区，再按名 w 刷入。

        逻辑分区已在建项时置灰 + build_commands 硬排除，这里再兜底过滤一次。
        解包走 PayloadWorker（后台、带进度、可取消），解出后进现有 sparse 展开/
        preflight/build_commands/run_sequence 链路。
        """
        if self._extract_worker is not None:
            notify_warning(self, "提示", "已有解包任务在运行。")
            return
        sel = [it for it in self._selected() if not it.logical]
        if not sel:
            notify_warning(self, "提示", "请先勾选要刷写的分区（super 逻辑分区不可刷）。")
            return
        if not self.main.device_meta.get("sector_size"):
            notify_warning(self, "提示", "请先连接设备并读取分区表。")
            return
        # 槽位解析：payload 用无后缀名（boot），A/B 设备 GPT 是 boot_a/boot_b，
        # mtkclient `w` 精确匹配 GPT、无自动槽位逻辑，故按用户所选槽补后缀。
        # 自动检测槽位不可靠，这里完全交给用户在下拉框里选 A/B。
        gpt = self._device_gpt_names()
        if not gpt:
            notify_warning(self, "提示", "请先连接设备并读取分区表（需 GPT 才能解析槽位）。")
            return
        slot = self.cmb_slot.currentText()
        name_map = {}
        unresolved = []
        for it in sel:
            resolved = fp.resolve_flash_name(it.name, gpt, slot)
            if resolved is None:
                unresolved.append(it.name)
            else:
                name_map[it.name] = resolved
        if unresolved:
            notify_error(
                self, "分区在设备 GPT 中找不到",
                "以下分区在设备 GPT（含 %s 槽）里都找不到：\n%s\n\n"
                "请确认目标槽位（A/B）选对了，或这些分区名对本机是否成立。"
                % (slot.upper(), "、".join(unresolved)))
            return
        self._name_map = name_map
        names = [it.name for it in sel]
        total = sum(it.size for it in sel)
        size_note = ("合计约 %.1f GB" % (total / 1024 ** 3) if total >= 1024 ** 3
                     else "合计约 %.0f MB" % (total / 1024 ** 2) if total >= 1024 ** 2
                     else "合计约 %.0f KB" % (total / 1024) if total else "体积未知")
        if not confirm(
                self, "解包并刷入 payload 分区",
                "将从 payload 只解包你勾选的 %d 个分区（%s）到临时目录，\n"
                "再按分区名写入设备。\n\n%s\n\n确定继续？"
                % (len(names), "、".join(names[:8]) + ("…" if len(names) > 8 else ""),
                   size_note)):
            return
        self._payload_dir = tempfile.mkdtemp(prefix="mtkflash_payload_")
        self.lbl_status.setText("正在解包勾选的 %d 个分区…" % len(names))
        self.main.append_log("[payload] 解包 %d 个分区 → %s\n"
                             % (len(names), self._payload_dir))
        self._set_busy(True)
        self.btn_abort.setEnabled(True)
        self._extract_worker = PayloadWorker(
            self._payload_source, self._payload_dir, names, 2)
        self._extract_worker.progress.connect(self._on_extract_progress)
        self._extract_worker.done.connect(self._on_extract_done)
        self._extract_worker.start()

    def _on_extract_progress(self, done, total, name):
        pct = (done * 100 // total) if total else 0
        self.lbl_status.setText("正在解包 %s…（%d/%d ops，%d%%）" % (name, done, total, pct))

    def _abort_extract(self):
        if self._extract_worker is not None:
            self._extract_worker.cancel()
            self.lbl_status.setText("正在中止解包…")
            self.btn_abort.setEnabled(False)

    def _set_busy(self, busy):
        """解包期间禁用刷写/解析/选择类按钮，防并发；中止按钮单独控制。"""
        self.btn_flash.setEnabled(not busy and "write" in self._allowed)
        self.btn_parse.setEnabled(not busy)
        for b in (self.btn_sel_rec, self.btn_sel_all, self.btn_sel_none,
                  self.btn_apply_backup, self.b_pkg, self.b_zip):
            b.setEnabled(not busy)

    def _on_extract_done(self, rc, message, files):
        """解包完成：把解出的镜像回填到对应项，进 sparse 展开/preflight/刷写链路。"""
        self._extract_worker = None
        self.btn_abort.setEnabled(False)
        if rc != 0:
            self._set_busy(False)
            self.lbl_status.setText("解包失败：%s" % message)
            if message != "已中止":
                notify_error(self, "解包失败", message)
            return
        by_name = {}
        for f in files or []:
            by_name[os.path.splitext(os.path.basename(f))[0]] = f
        missing = []
        for it in self._selected():
            if it.logical:
                continue
            p = by_name.get(it.name)
            if not p or not os.path.isfile(p):
                missing.append(it.name)
                continue
            it.image = p
            it.pending = False
            it.sparse = sparse.is_sparse(p)   # payload 解出的可能是 sparse
        if missing:
            self._set_busy(False)
            notify_error(self, "解包不完整", "以下分区未解出：%s" % "、".join(missing))
            return
        self.main.append_log("[payload] 解出 %d 个镜像，开始刷写\n" % len(files))
        self._do_flash(label="payload 刷写")

    def _do_flash(self, label="scatter 刷写固件包"):
        """解包/来源就绪后的公共刷写链路：sparse 展开 → preflight → 确认 → run_sequence。"""
        sel = self._selected()
        expand_map = {}
        sparse_items = [it for it in sel if it.sparse]
        if sparse_items:
            if not confirm(self, "展开 sparse 镜像",
                           "所选含 %d 个 sparse 镜像，需先展开成 raw（占用临时磁盘空间）"
                           "再刷写。确定继续？" % len(sparse_items)):
                self._set_busy(False)
                return
            try:
                expand_map = self._expand_sparse(sparse_items)
            except Exception as e:
                notify_error(self, "sparse 展开失败", "%s" % e)
                self._set_busy(False)
                return

        errors, warns = fp.preflight(self._items)
        if errors:
            notify_error(self, "preflight 未通过", "\n".join(errors))
            self._set_busy(False)
            return

        names = [it.name for it in sel]
        danger = [it.name for it in sel if it.danger]
        msg = ("将按分区名写入 %d 个分区：\n%s\n\n" % (len(sel),
              "、".join(names[:8]) + ("…" if len(names) > 8 else "")))
        # payload A/B：显示解析后的实际 GPT 名，让用户看清每个分区刷到哪个槽
        if self._payload_source and self._name_map:
            targets = ["%s→%s" % (it.name, self._name_map.get(it.name, it.name))
                       for it in sel]
            msg += "目标槽位 %s，实际写入：%s\n\n" % (
                self.cmb_slot.currentText().upper(),
                "、".join(targets[:8]) + ("…" if len(targets) > 8 else ""))
        if danger:
            msg += "含危险分区：%s（不可恢复）\n\n" % "、".join(danger)
        msg += "该操作会覆盖设备分区数据，不可撤销。确定继续？"
        if not confirm(self, "确认刷写固件包", msg):
            self._set_busy(False)
            return

        steps = fp.build_commands(self._items, expand_map=expand_map,
                                  name_map=self._name_map)
        if not steps:
            notify_warning(self, "提示", "没有可刷写的分区。")
            self._set_busy(False)
            return
        self.lbl_status.setText("已提交刷写：%d 个分区。" % len(steps))
        self._set_busy(False)
        self.main.run_sequence(steps, label, kind="write")

    def set_enabled(self, allowed):
        """连接状态变化时由主窗口统一调用：仅刷写按钮需要设备在线（write 权限）。"""
        self._allowed = set(allowed)
        # 复用 _set_busy：既应用新的 write 权限，又保持"解包中"的禁用态一致。
        self._set_busy(self._extract_worker is not None)