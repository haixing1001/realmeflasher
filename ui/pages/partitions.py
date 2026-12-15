# -*- coding: utf-8 -*-
"""分区表页：高信息密度 QTableWidget，支持搜索过滤、全选、勾选。

数据来自 Session 解析 mtk.py printgpt 的 GPT 输出。
"""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
    QTableWidgetItem, QVBoxLayout, QWidget, QDialog,
)
from ..fluent import (
    PushButton, PrimaryPushButton, ComboBox, LineEdit, CheckBox, TableWidget,
    confirm, notify_warning, notify_error, notify_success, FlowLayout, BodyLabel,
)
import os
import tempfile

from .. import config, theme
from .. import backup as bk
from .. import rawaddr
from .raw_dialog import RawAddressDialog


def _hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%.0f %s" if u == "B" else "%.2f %s") % (n, u)
        n /= 1024


# 危险分区名单（写入/擦除前需二次确认）
CRITICAL = {"preloader", "preloader_a", "preloader_b", "lk", "lk_a", "lk_b",
            "boot", "boot_a", "boot_b", "recovery", "recovery_a", "recovery_b",
            "tee1", "tee2", "md1img", "spmfw", "scp", "ssp", "mcupm", "gz"}


class PartitionPage(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self.meta = {}
        self._filter_text = ""   # 当前搜索词（小写）；重建表格后重新应用，避免过滤丢失
        self._active_slot = ""   # 当前激活槽 "_a"/"_b"，空 = 未检测或非 A/B 机型
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(8)

        # 工具区 A：搜索筛选、输出目录与读写/擦除主操作（卡片条）
        row_a = QFrame()
        row_a.setObjectName("toolbarStrip")
        va = QVBoxLayout(row_a)
        va.setContentsMargins(12, 10, 12, 10)
        va.setSpacing(8)

        line1 = FlowLayout()
        line1.setHorizontalSpacing(8)
        line1.setVerticalSpacing(6)
        self.search = LineEdit()
        self.search.setPlaceholderText("搜索分区名…")
        self.search.textChanged.connect(self._filter)
        self.search.setMinimumWidth(140)
        self.search.setMaximumWidth(175)
        line1.addWidget(self.search)

        self.chk_all = CheckBox("全选")
        self.chk_all.stateChanged.connect(self._toggle_all)
        line1.addWidget(self.chk_all)

        self.lbl_count = LineEdit("共 0 个分区")
        self.lbl_count.setReadOnly(True)
        self.lbl_count.setMaximumWidth(120)
        line1.addWidget(self.lbl_count)

        # 读取输出目录：用户可选，留空 = 默认 data/read
        line1.addWidget(BodyLabel("输出目录"))
        self.in_outdir = LineEdit()
        self.in_outdir.setPlaceholderText("默认 data/read")
        self.in_outdir.setMaximumWidth(155)
        line1.addWidget(self.in_outdir)
        self.btn_browse_out = PushButton("浏览…")
        self.btn_browse_out.clicked.connect(self._browse_outdir)
        line1.addWidget(self.btn_browse_out)
        va.addLayout(line1)

        line2 = FlowLayout()
        line2.setHorizontalSpacing(8)
        line2.setVerticalSpacing(6)
        # 快捷操作：直接对勾选的分区执行
        self.btn_read_sel = PrimaryPushButton("读取所选")
        self.btn_read_sel.clicked.connect(self._read_selected)
        line2.addWidget(self.btn_read_sel)

        self.btn_write_sel = PushButton("写入所选…")
        self.btn_write_sel.clicked.connect(self._write_selected)
        line2.addWidget(self.btn_write_sel)

        # 擦除深度：快速 / 完整（写零）
        line2.addWidget(BodyLabel("擦除"))
        self.cmb_erase = ComboBox()
        self.cmb_erase.addItem("快速", userData="quick")
        self.cmb_erase.addItem("完整（写零）", userData="full")
        self.cmb_erase.setMaximumWidth(120)
        line2.addWidget(self.cmb_erase)

        self.btn_erase_sel = PushButton("擦除所选")
        self.btn_erase_sel.setObjectName("danger")
        self.btn_erase_sel.clicked.connect(self._erase_selected)
        line2.addWidget(self.btn_erase_sel)

        self.btn_factory = PushButton("恢复出厂设置…")
        self.btn_factory.setObjectName("danger")
        self.btn_factory.clicked.connect(self._factory_reset)
        line2.addWidget(self.btn_factory)

        self.btn_reload = PushButton("重新读取分区表")
        self.btn_reload.clicked.connect(self._reload)
        line2.addWidget(self.btn_reload)
        va.addLayout(line2)
        v.addWidget(row_a)

        # 工具区 B：分区表/Scatter 导出 + A/B 槽位管理胶囊条
        row_b = QFrame()
        row_b.setObjectName("toolbarStrip")
        vb = FlowLayout(row_b)
        vb.setContentsMargins(12, 8, 12, 8)
        vb.setHorizontalSpacing(8)
        vb.setVerticalSpacing(6)

        self.btn_export_gpt = PushButton("导出 GPT")
        self.btn_export_gpt.clicked.connect(self._export_gpt)
        vb.addWidget(self.btn_export_gpt)

        self.btn_export_scatter = PushButton("导出 scatter")
        self.btn_export_scatter.clicked.connect(self._export_scatter)
        vb.addWidget(self.btn_export_scatter)

        # 官方 YAML 格式 scatter（SP Flash Tool 可直接用），基于内置官方模板改写
        self.btn_export_official = PushButton("导出官方 scatter")
        self.btn_export_official.clicked.connect(self._export_official_scatter)
        vb.addWidget(self.btn_export_official)

        # 自定义绝对地址读写（绕过 GPT，GPT 损坏时按物理偏移救数据/调试用）
        self.btn_raw = PushButton("自定义地址读写…")
        self.btn_raw.clicked.connect(self._raw_address)
        vb.addWidget(self.btn_raw)

        # —— 激活槽检测 + preloader 自动选槽写入 ——
        self.lbl_slot = BodyLabel("激活槽：未检测")
        self.lbl_slot.setObjectName("slotPill")
        vb.addWidget(self.lbl_slot)

        self.btn_detect_slot = PushButton("检测当前槽")
        self.btn_detect_slot.clicked.connect(self._detect_slot)
        vb.addWidget(self.btn_detect_slot)

        # —— 切槽：改 misc 偏移 0x800 的槽位标志（读 misc → 改字节 → 写回）——
        self.btn_slot_a = PushButton("设为 A 槽")
        self.btn_slot_a.setObjectName("danger")
        self.btn_slot_a.clicked.connect(lambda: self._switch_slot("_a"))
        vb.addWidget(self.btn_slot_a)

        self.btn_slot_b = PushButton("设为 B 槽")
        self.btn_slot_b.setObjectName("danger")
        self.btn_slot_b.clicked.connect(lambda: self._switch_slot("_b"))
        vb.addWidget(self.btn_slot_b)

        self.btn_write_pre = PushButton("写入 preloader 到激活槽…")
        self.btn_write_pre.clicked.connect(self._write_preloader_active)
        vb.addWidget(self.btn_write_pre)

        v.addWidget(row_b)

        # 表格
        self.table = TableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["", "分区名", "偏移", "大小", "类型/安全等级"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)  # 分区名自适应长名
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 36)
        # 允许横向滚动兜底：窗口再窄也能滚到被遮的列，绝不静默截断
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        v.addWidget(self.table, 1)

    # ---------- 数据填充
    def _set_row_cells(self, row, name, offset, size, ptype=""):
        mono = QFont(theme.FONT_MONO, 10)
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
        item.setCheckState(Qt.Unchecked)
        self.table.setItem(row, 0, item)
        self.table.setItem(row, 1, QTableWidgetItem(name))

        off_item = QTableWidgetItem("0x%x" % offset)
        off_item.setFont(mono)
        self.table.setItem(row, 2, off_item)

        sz_item = QTableWidgetItem(_hsize(size))
        sz_item.setFont(mono)
        self.table.setItem(row, 3, sz_item)

        low = name.lower()
        base_name = low[:-2] if low.endswith(("_a", "_b")) else low
        is_crit = (low in CRITICAL) or (base_name in CRITICAL)
        if is_crit:
            tag = "⚠ 关键分区 · %s" % ptype if ptype else "⚠ 关键分区"
            type_item = QTableWidgetItem(tag)
            type_item.setForeground(QColor("#f59e0b"))
        else:
            type_item = QTableWidgetItem(ptype or "常规分区")
        self.table.setItem(row, 4, type_item)

    def on_partition(self, ev):
        """worker 流式解析到单个分区时调用（实时）。"""
        name = ev["name"]
        if name in self.meta:
            return
        row = self.table.rowCount()
        self.table.insertRow(row)
        self._set_row_cells(row, name, ev.get("offset", 0), ev.get("size", 0), ev.get("type", ""))
        self.meta[name] = ev
        self.lbl_count.setText("共 %d 个分区" % self.table.rowCount())
        # 流式新增行后按当前搜索词过滤，避免搜索状态下新行破坏过滤视图
        self._apply_filter()

    def load_session(self, session):
        """任务结束后用 Session 的完整元数据刷新（带类型列）。"""
        self.meta = dict(session.partition_meta)
        self._rebuild()

    def _rebuild(self):
        self.table.setRowCount(0)
        for name, m in self.meta.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            self._set_row_cells(row, name, m.get("offset", 0), m.get("size", 0), m.get("type", ""))
        self.lbl_count.setText("共 %d 个分区" % self.table.rowCount())
        # 重建后重新应用搜索过滤，避免操作/刷新后过滤丢失（恢复成全部分区）
        self._apply_filter()

    # ---------- 交互
    def _filter(self, text):
        """搜索框输入变化：保存搜索词并应用到当前所有行。"""
        self._filter_text = text.strip().lower()
        self._apply_filter()

    def _apply_filter(self):
        """按当前搜索词过滤所有行（重建表格后调用，避免过滤丢失）。"""
        text = self._filter_text
        for row in range(self.table.rowCount()):
            name = self.table.item(row, 1).text().lower()
            self.table.setRowHidden(row, bool(text) and text not in name)

    def _toggle_all(self, state):
        # stateChanged 传的是 int（0=未选 / 2=选中）。PySide6 里 int 2 与
        # Qt.CheckState.Checked 枚举直接 `==` 不相等，导致全选失效。统一用
        # Qt.CheckState(state) 构造枚举再比较，兼容 int 与枚举两种传入。
        cs = Qt.CheckState.Checked if Qt.CheckState(state) == Qt.CheckState.Checked \
            else Qt.CheckState.Unchecked
        on = (cs == Qt.CheckState.Checked)
        for row in range(self.table.rowCount()):
            if self.table.isRowHidden(row):
                continue
            # 全选时跳过 userdata 类分区（userdata/cache/metadata）——动辄数 GB、
            # 属用户数据，误选后批量读取/擦除风险高。需单独手动勾选。
            if on and bk.is_factory_reset(self.table.item(row, 1).text()):
                continue
            self.table.item(row, 0).setCheckState(cs)

    def selected(self):
        """返回勾选的分区名列表。"""
        out = []
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).checkState() == Qt.Checked:
                out.append(self.table.item(row, 1).text())
        return out

    def _reload(self):
        self.main.toggle_connect()

    # ---------------- 分区表导出：GPT 二进制 / scatter XML
    def _export_dir(self):
        """导出目录：优先用"输出目录"输入框，否则默认 data/read。"""
        out = self.in_outdir.text().strip() or self._read_outdir()
        config.ensure_dirs()
        if not os.path.isdir(out):
            os.makedirs(out, exist_ok=True)
        return out

    def _export_gpt(self):
        """从设备导出 GPT：gpt <dir> 会写出 gpt.bin(主表) + gpt_backup.bin(备份表)。

        走持久 server 会话（与 printgpt 同一个 DA 会话），不需要重新握手。
        """
        if not self.meta:
            notify_warning(self, "提示", "请先连接设备读取分区表，再导出 GPT。")
            return
        out = self._export_dir()
        self.main.append_log("[export] 导出 GPT 到 %s\n" % out)
        self.main.run_command(["gpt", out], kind="read", label="导出 GPT")

    def _export_scatter(self):
        """从已读到的分区表生成标准 MTK scatter XML（纯本地，不碰设备）。

        数据来自 printgpt 解析结果 self.meta（含 name/offset/size/type）与
        main.device_meta（扇区大小/磁盘容量）。生成的 scatter 可被本工具
        「GPT 重建 / scatter 刷写」页重新读取，也可给 SP Flash Tool 参考。
        """
        if not self.meta:
            notify_warning(self, "提示", "请先连接设备读取分区表，再导出 scatter。")
            return
        from .. import scatter_export
        out = self._export_dir()
        dm = getattr(self.main, "device_meta", {}) or {}
        sector = int(dm.get("sector_size") or 4096)
        disk = int(dm.get("disk_size") or 0)
        # 存储类型：从设备元数据推断，默认 ufs（本机 OPPO9300_2 是 UFS）
        storage = dm.get("storage") or "ufs"
        parts = list(self.meta.values())
        path = os.path.join(out, "partition_table_scatter.xml")
        try:
            scatter_export.write_scatter(parts, path, storage, sector, disk)
        except Exception as e:
            notify_error(self, "导出 scatter 失败", str(e))
            self.main.append_log("[export] scatter 失败: %s\n" % e)
            return
        self.main.append_log("[export] scatter 已写出 %s（%d 分区）\n"
                             % (path, len(parts)))
        notify_success(self, "导出成功",
                       "scatter 已导出：\n%s\n共 %d 个分区。" % (path, len(parts)))

    def _export_official_scatter(self):
        """基于内置官方模板生成 YAML scatter（SP Flash Tool 可直接用）。

        保留官方全部字段语义（file_name/op_type/region/preloader_a,b...），
        只按真机容量改 userdata 大小 + 末尾 RESERVED 负偏移。
        """
        if not self.meta:
            notify_warning(self, "提示", "请先连接设备读取分区表，再导出官方 scatter。")
            return
        from .. import official_scatter
        tmpl = official_scatter.find_template()
        if not tmpl:
            notify_error(self, "缺少模板", "未找到内置官方 scatter 模板。")
            return
        dm = getattr(self.main, "device_meta", {}) or {}
        disk = int(dm.get("disk_size") or 0)
        storage = dm.get("storage") or "ufs"
        if not disk:
            notify_warning(self, "提示", "未读到磁盘容量，无法计算末尾分区偏移。请先重新读取分区表。")
            return
        out = self._export_dir()
        parts = list(self.meta.values())
        path = os.path.join(out, "%s_Android_scatter.txt" % (dm.get("chip") or "MT6989"))
        try:
            official_scatter.write_official_scatter(
                tmpl, path, parts, disk, storage,
                chip=dm.get("chip") or None, project=dm.get("project") or None)
        except Exception as e:
            notify_error(self, "导出官方 scatter 失败", str(e))
            self.main.append_log("[export] 官方 scatter 失败: %s\n" % e)
            return
        self.main.append_log("[export] 官方 scatter 已写出 %s\n" % path)
        notify_success(self, "导出成功",
                       "官方 YAML scatter 已导出（SP Flash Tool 可用）：\n%s" % path)

    # ---------------- 快捷操作：直接对勾选分区执行
    def _sel_or_warn(self):
        sel = self.selected()
        if not sel:
            notify_warning(self, "提示", "请先在表格左侧勾选要操作的分区。")
        return sel

    def _browse_outdir(self):
        """选择读取分区的保存目录（留空 = 默认 data/read）。"""
        cur = self.in_outdir.text().strip() or config.DIR_READ
        config.ensure_dirs()
        _ok, d = theme.file_dialog(self, "选择读取输出目录", cur, mode="dir")
        if d:
            self.in_outdir.setText(d)

    def _read_outdir(self):
        """返回读取输出目录：用户填的优先，否则默认 data/read。"""
        config.ensure_dirs()
        d = self.in_outdir.text().strip()
        return d if d else config.DIR_READ

    def _read_selected(self):
        sel = self._sel_or_warn()
        if not sel:
            return
        if not self._confirm_factory(sel):
            return
        out = self._read_outdir()
        # 逐分区构建序列（每分区一步），而非一条 r p1,p2 批量命令：
        # 批量命令是单步，进度条只能 0→100%（看不到整体）；改成序列后，
        # 整体进度 = (已完成分区 + 当前分区进度)/总分区数，多分区读取时
        # 进度条随分区一格格推进。持久 server 会话握手一次、命令排队复用，
        # 逐分区不会增加握手开销。
        # 注意：rl 只接受一个 directory（读全部），不接受分区名，不能用在这里。
        steps = [
            (["r", name, os.path.join(out, "%s.bin" % name)], name)
            for name in sel
        ]
        self.main.run_sequence(steps, "读取分区", kind="read")

    def _erase_mode(self):
        """返回选中的擦除深度："quick" 或 "full"。"""
        return self.cmb_erase.currentData() or "quick"

    def _erase_args(self, name, mode):
        """构造单分区擦除命令。

        quick → e（FORMAT：DA 清映射/元数据，秒级，不逐位清数据）。
        full  → es（逐扇区写零，慢但覆写全部数据）。

        es 的写零循环按传入的 sectors 从分区起点顺序写。引擎侧 da_es 已修为按
        分区真实扇区数裁剪（越界即中止），但那是最后一道闸；这里必须先用 GPT
        分区大小 ÷ 设备扇区大小算出**精确**扇区数，且在除不尽时拒绝——除不尽
        说明 device_meta 里的 sector_size 与解析分区表时用的不一致（过期/错存储
        类型），此时算出的扇区数不可信，宁可中止也不冒越界擦掉相邻分区的险。
        返回 None = 缺少必要信息或参数不可信，调用方应中止。
        """
        if mode == "quick":
            return ["e", name]
        sector_size = self.main.device_meta.get("sector_size", 0)
        size = self.meta.get(name, {}).get("size", 0)
        if not sector_size or not size:
            return None
        # 除不尽 = sector_size 可疑（分区大小在 GPT 里恒为扇区整数倍）。此时
        # 不能靠 floor 兜底——若 sector_size 偏小，floor 结果反而偏大、仍会越界。
        if size % sector_size != 0:
            notify_warning(
                self, "扇区参数不一致，已中止完整擦除",
                "分区「%s」大小 %d 字节不是设备扇区 %d 的整数倍，说明扇区参数"
                "可能与解析分区表时不一致。\n为避免越界擦除相邻分区，已中止完整"
                "擦除。请先「重新读取分区表」刷新扇区参数，或改用快速擦除。"
                % (name, size, sector_size))
            return None
        return ["es", name, str(max(1, size // sector_size))]

    def _erase_selected(self):
        sel = self._sel_or_warn()
        if not sel:
            return
        if not self._confirm_factory(sel):
            return
        mode = self._erase_mode()
        depth = ("完整擦除（逐扇区写零，耗时较长）" if mode == "full"
                 else "快速擦除（FORMAT，秒级）")
        crit = [p for p in sel if p.lower() in CRITICAL or "preloader" in p.lower()]
        if crit:
            if not self._confirm("危险：包含关键分区",
                                 "所选包含关键分区：%s\n擦除可能导致设备无法启动。\n"
                                 "擦除方式：%s\n\n"
                                 "全部 %d 个分区：%s\n\n确定继续吗？"
                                 % (", ".join(crit), depth, len(sel),
                                    ", ".join(sel[:6]) + ("…" if len(sel) > 6 else ""))):
                return
        else:
            if not self._confirm("危险：擦除分区",
                                 "将永久擦除 %d 个分区：%s\n擦除方式：%s\n"
                                 "此操作不可恢复。\n\n确定继续吗？"
                                 % (len(sel),
                                    ", ".join(sel[:6]) + ("…" if len(sel) > 6 else ""),
                                    depth)):
                return
        # 逐分区序列擦除：每分区一步，全部所选都会被擦除，整体进度随分区推进。
        steps = self._build_erase_steps(sel, mode)
        if steps is None:
            return
        label = "完整擦除分区" if mode == "full" else "擦除分区"
        self.main.run_sequence(steps, label, kind="erase")

    def _build_erase_steps(self, names, mode):
        """把分区名列表转成擦除命令序列。完整擦除缺扇区信息时弹提示并返回 None。"""
        steps = []
        for name in names:
            args = self._erase_args(name, mode)
            if args is None:
                notify_warning(self, "提示",
                               "缺少分区大小或设备扇区信息，无法执行完整擦除。\n"
                               "请先「重新读取分区表」拿到设备扇区参数后再试，"
                               "或改用快速擦除。")
                return None
            steps.append((args, name))
        return steps

    def _factory_reset(self):
        """恢复出厂设置：擦 userdata + cache + metadata。

        等价官方恢复出厂的「数据层」，但不碰系统/基带/关键分区，设备仍可启动。
        - metadata（FBE 加密元数据）必须一并格：清掉后下次开机强制重新加密，
          避免残留旧加密态导致无法正常初始化。这是与「格机救砖」场景的区别——
          那种 userdata 已丢、metadata 留着无用；主动恢复出厂则三者都要清。
        - persist 不在此列：MTK 上属基带/RF 一机一码，清了可能无信号，绝不作为
          出厂数据清除。
        """
        present = [n for n in ("userdata", "cache", "metadata")
                   if any(self.table.item(r, 1).text() == n
                          for r in range(self.table.rowCount()))]
        if not present:
            notify_warning(self, "提示", "分区表中没有 userdata/cache/metadata，无法恢复出厂。")
            return
        mode = self._erase_mode()
        depth = ("完整擦除（逐扇区写零， userdata 动辄数 GB，会非常慢）" if mode == "full"
                 else "快速擦除（FORMAT，秒级）")
        if not self._confirm(
                "恢复出厂设置",
                "将擦除以下用户数据分区，效果等同恢复出厂（不碰系统/基带）：\n\n"
                "    %s\n\n"
                "所有用户数据、已装应用、账号将被清除，且不可恢复。\n"
                "metadata 一并清除后，下次开机会重新初始化加密。\n"
                "擦除方式：%s\n\n确定继续吗？"
                % ("\n    ".join(present), depth)):
            return
        steps = self._build_erase_steps(present, mode)
        if steps is None:
            return
        label = "恢复出厂设置（完整擦除）" if mode == "full" else "恢复出厂设置"
        self.main.run_sequence(steps, label, kind="erase")

    def _write_selected(self):
        sel = self._sel_or_warn()
        if not sel:
            return
        if len(sel) != 1:
            notify_warning(self, "提示", "单次写入只支持一个分区，请只勾选一个目标分区。")
            return
        _ok, img, _filt = theme.file_dialog(
            self, "选择镜像文件（%s）" % sel[0], mode="open",
            name_filter="镜像 (*.bin *.img);;All (*)")
        if not img or not os.path.exists(img):
            return
        if not self._confirm_factory(sel):
            return
        part = sel[0]
        if part.lower() in CRITICAL or "preloader" in part.lower():
            if not self._confirm("危险：写入关键分区",
                                 "分区「%s」是关键分区，写错可能导致设备无法启动。\n"
                                 "镜像: %s\n\n确定继续吗？" % (part, os.path.basename(img))):
                return
        else:
            if not self._confirm("确认写入", "将把镜像写入分区「%s」，该操作不可撤销。\n"
                                            "确定继续吗？" % part):
                return
        self.main.run_command(["w", part, img], kind="write", label="写入 %s" % part)

    def _confirm(self, title, text):
        return confirm(self, title, text, yes="确认执行", cancel="取消")

    def _confirm_factory(self, sel):
        """userdata 类分区（恢复出厂会清、含用户数据）操作前的二次确认。

        读取也确认：userdata 动辄数 GB，误读耗时长且占满磁盘；擦除/写入则是
        不可逆的数据销毁。返回 True=继续，False=用户取消。
        """
        hit = [p for p in sel if bk.is_factory_reset(p)]
        if not hit:
            return True
        return self._confirm(
            "警告：包含用户数据分区",
            "所选包含 userdata 类分区：%s\n"
            "这类分区存用户数据，恢复出厂会清空；读取耗时占空间，擦除/写入不可恢复。\n\n"
            "确定继续吗？" % ", ".join(hit))

    def _raw_address(self):
        """自定义绝对地址读写：弹对话框收集参数，校验后按 ro/wo 执行。

        读取（≤16MB 单命令）直接 run_command(kind=read)；写入先做双重确认——
        绝对地址绕过 GPT 保护，写错位置可能损坏数据甚至变砖。
        """
        dlg = RawAddressDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        plan = dlg.plan()
        write = plan["args"][0] == "wo"
        desc = rawaddr.describe(plan["unit"], plan["start"], plan["size"])
        # 范围过大提示（不阻止）：超过 SOFT_LIMIT(16MB) 时提醒耗时，避免误填超大范围
        # 跑太久。读取/写入都提示；写入的并入下方确认框，读取单独确认一次。
        size_note = ""
        if plan["size"] > rawaddr.SOFT_LIMIT:
            size_note = ("\n范围较大（%s），读取/写入耗时较长，请耐心等待或缩小范围。"
                         % _hsize(plan["size"]))
        if write:
            if not confirm(
                    self, "确认按绝对地址写入",
                    "将按绝对地址写入：\n%s\n源文件：%s\n%s\n\n"
                    "绝对地址绕过 GPT 分区保护，起始地址或大小填错、写到错误位置"
                    "都可能损坏数据甚至变砖。\n\n确定继续？" % (desc, plan["file"], size_note)):
                return
            kind, label = "write", "裸写 %s @0x%x" % (plan["unit"], plan["start"])
        else:
            if size_note:
                if not confirm(self, "读取范围较大",
                               "读取范围较大：\n%s\n"
                               "耗时较长，请耐心等待或缩小范围。确定继续？" % desc):
                    return
            kind, label = "read", "裸读 %s @0x%x" % (plan["unit"], plan["start"])
        self.main.append_log("[raw] %s → %s\n" % (desc, plan["file"]))
        self.main.run_command(plan["args"], kind=kind, label=label)

    def set_enabled(self, allowed):
        op_ok = ("read" in allowed or "write" in allowed or "erase" in allowed)
        self.btn_reload.setEnabled("gpt" in allowed or "connect" in allowed)
        self.btn_read_sel.setEnabled(op_ok)
        self.btn_write_sel.setEnabled(op_ok)
        self.btn_erase_sel.setEnabled(op_ok)
        self.btn_factory.setEnabled("erase" in allowed)
        # 自定义绝对地址读写：读/写都需要设备在线
        self.btn_raw.setEnabled(op_ok)
        # 槽位检测只要能读设备即可；写入 preloader 还需设备空闲
        self.btn_detect_slot.setEnabled(op_ok)
        self.btn_write_pre.setEnabled(op_ok)
        # 切槽要读+写 misc，需设备可读写
        self.btn_slot_a.setEnabled(op_ok)
        self.btn_slot_b.setEnabled(op_ok)

    # ---------------- 激活槽检测 + preloader 自动选槽写入
    def _set_slot_label(self):
        if not self._active_slot:
            self.lbl_slot.setText("激活槽：未检测 / 非 A/B 机型")
        else:
            boot = bk.SLOT2BOOT.get(self._active_slot, "?")
            self.lbl_slot.setText("激活槽：%s → 写 boot%s"
                                  % (self._active_slot, boot[-1]))

    def _detect_slot(self):
        """读 misc（失败回退 para）判定当前激活槽，结果回填到 lbl_slot。"""
        config.ensure_dirs()
        misc_path = os.path.join(config.DIR_READ, "misc.bin")
        para_path = os.path.join(config.DIR_READ, "para.bin")
        # 先清掉旧文件，避免读到上一次的残留误判
        for p in (misc_path, para_path):
            try:
                os.remove(p)
            except OSError:
                pass
        steps = [
            (["r", "misc", misc_path], "读 misc"),
            (["r", "para", para_path], "读 para"),
        ]
        self.main.run_sequence(steps, "检测激活槽", kind="read",
                               done=self._slot_detected)

    def _slot_detected(self, results):
        """序列完成：优先用 misc，回退 para，解析槽位标志。"""
        config.ensure_dirs()
        slot = ""
        for name in ("misc.bin", "para.bin"):
            p = os.path.join(config.DIR_READ, name)
            if os.path.isfile(p) and os.path.getsize(p) > 0x802:
                slot = bk.active_slot_from_misc(p)
                if slot:
                    break
        self._active_slot = slot
        self._set_slot_label()
        if slot:
            notify_warning(self, "当前激活槽",
                           "设备当前激活槽：%s（写入 preloader 应写 %s）"
                           % (slot, bk.SLOT2BOOT.get(slot, "?")))
        else:
            notify_warning(self, "未识别到激活槽",
                           "misc/para 里没有读到 A/B 槽标志。\n"
                           "可能是非 A/B 机型，或槽位标志不在预期偏移。\n"
                           "请手动确认槽位后再刷 preloader。")

    def _write_preloader_active(self):
        """把 preloader 镜像刷到「当前激活槽」对应的 boot 区（自动选槽）。"""
        if not self._active_slot:
            notify_warning(self, "提示", "请先点「检测当前槽」判定激活槽。")
            return
        boot = bk.SLOT2BOOT.get(self._active_slot)
        if not boot:
            notify_warning(self, "提示", "激活槽 %s 无法映射到 boot 区。" % self._active_slot)
            return
        _ok, img, _f = theme.file_dialog(
            self, "选择 preloader 镜像", mode="open",
            name_filter="镜像 (*.bin *.img);;All (*)")
        if not img or not os.path.exists(img):
            return
        # 引导区容量硬校验：--parttype boot1/boot2 走裸写（从偏移 0 顺序写、不
        # clamp 到引导区实际容量），镜像超过引导区大小会溢出覆盖相邻存储 => 硬砖。
        # 引导区真实容量 4MB（实测，见 backup.PRELOADER_REGION_SIZE），与 scatter
        # 标的 partition_size（常写 5MB）无关。超限直接拒绝，不给确认机会。
        img_size = os.path.getsize(img)
        if img_size > bk.PRELOADER_REGION_SIZE:
            notify_error(self, "镜像超过引导区容量，已拒绝写入",
                         "所选镜像 %s 为 %d 字节，超过引导区 %s 的容量（%d 字节）。\n"
                         "裸写会溢出覆盖相邻存储导致硬砖，请确认镜像是本机 "
                         "preloader（正常约 1–2MB）。"
                         % (os.path.basename(img), img_size, boot,
                            bk.PRELOADER_REGION_SIZE))
            return
        if not self._confirm(
                "危险：写入 preloader（%s）" % boot,
                "将把 preloader 镜像写入当前激活槽 %s 对应的引导区 %s。\n\n"
                "镜像：%s（%d 字节）\n\n"
                "preloader 是 BootROM 加载的第一级，刷错或写错槽会导致设备无法启动。\n"
                "确定继续吗？" % (self._active_slot, boot, os.path.basename(img),
                                img_size)):
            return
        # parttype=boot1/boot2 时 mtkclient 走裸写路径（从偏移 0 顺序写），
        # 不查 GPT，故分区名占位用 "preloader" 即可，起作用的是 --parttype。
        self.main.run_command(
            ["w", "preloader", img, "--parttype", boot],
            kind="write", label="写入 preloader → %s（槽%s）" % (boot, self._active_slot))

    # ---------------- 切槽：改 misc@0x800 槽位标志
    def _switch_slot(self, slot):
        """切到指定槽（"_a"/"_b"）：读 misc → 改 0x800 两字节 → 写回。

        与「检测当前槽」共用 misc@0x800 约定。写错槽设备照样开不了机，故强确认。
        分两步（读、写各一条命令），中间在本地改字节，复用 main.run_command 的 cb。
        """
        if self.main.busy:
            notify_warning(self, "提示", "已有任务在运行，请稍候。")
            return
        if not self._confirm(
                "危险：切换激活槽到 %s" % slot.strip("_").upper(),
                "将把 misc 分区偏移 0x800 的槽位标志改为「%s」。\n\n"
                "切换激活槽会改变下次启动的 system/boot 等分区，写错槽或目标槽"
                "系统损坏会导致设备无法启动。\n确定继续吗？" % slot):
            return
        config.ensure_dirs()
        path = os.path.join(config.DIR_READ, "misc_switch.bin")
        try:
            os.remove(path)
        except OSError:
            pass
        self._slot_target = slot
        # 第一步：读 misc 镜像；完成回调里改字节并发起写回
        self.main.run_command(
            ["r", "misc", path], kind="read", label="读取 misc（切槽）",
            cb=lambda rc, to: self._slot_switch_write(path, rc))

    def _slot_switch_write(self, path, rc):
        """读 misc 完成后：改 0x800 两字节为目标槽，再发起写回。"""
        if rc != 0:
            notify_error(self, "切槽失败", "读取 misc 失败（退出码 %s）。" % rc)
            return
        try:
            data = bytearray(open(path, "rb").read())
            if len(data) < 0x802:
                raise ValueError("misc 长度不足（<0x802），定位不到槽位标志。")
            data[0x800:0x802] = self._slot_target.encode("ascii")
            with open(path, "wb") as f:
                f.write(data)
        except Exception as e:
            notify_error(self, "切槽失败", str(e))
            return
        self.main.run_command(
            ["w", "misc", path], kind="write",
            label="写入槽位 %s" % self._slot_target,
            cb=lambda rc2, to: self._slot_switch_done(rc2))

    def _slot_switch_done(self, rc):
        """写回完成：刷新槽位标签并提示结果。"""
        if rc == 0:
            self._active_slot = self._slot_target
            self._set_slot_label()
            notify_success(self, "切槽完成",
                           "已切换到 %s 槽。重启设备后生效。" % self._slot_target)
        else:
            notify_error(self, "切槽失败", "写入 misc 失败（退出码 %s）。" % rc)
