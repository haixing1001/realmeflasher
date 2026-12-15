# -*- coding: utf-8 -*-
"""GPT 重建页：从 scatter XML 生成 PGPT/SGPT 镜像，并刷写到设备。

两个阶段：
    生成（纯本地，进程内调 vendored mtk_gpt，不碰设备，可离线验证）
    刷写（走 mtkclient 子进程，两种模式）
        规范 w gpt —— mtkclient 把 gpt 当关键字，裸写 user 区 0x0，不解析现有
                    GPT；分区表还在或没了都能用（推荐）。
        按地址   —— 主 GPT 损坏时兜底：先用 wo 把 PGPT raw 写到 user 区起始(0x0)
                    恢复出可读的 GPT，再按名字补写 SGPT。mtkclient 读 GPT 只认
                    主表、不回退备份表，主表一坏按名字全失效，须先恢复主表。
"""
import os
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView,
    QTableWidgetItem, QVBoxLayout, QWidget, QFrame,
)
from ..fluent import (
    PushButton, PrimaryPushButton, ComboBox, LineEdit, RadioButton, TableWidget,
    confirm, notify_warning, notify_error, Card,
    BodyLabel, HintCard,
)

from .. import config
from .. import theme


def _hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%.0f %s" if u == "B" else "%.2f %s") % (n, u)
        n /= 1024
    return "%.2f GB" % n


# 备份 GPT 区域占用的 LBA 数（与 mtk_gpt assemble_images 的默认一致：
# back_reserved = entries_sectors + 1）。raw 写 SGPT 时用它定位盘尾偏移。
def _back_reserved_lba(num_entries=128, sector_size=4096):
    from mtk_gpt.gpt import ENTRY_SIZE
    entries_sectors = -(-(num_entries * ENTRY_SIZE) // sector_size)
    return entries_sectors + 1


# mtkclient 连接时会打印存储探测信息，据此判定 UFS / EMMC 及扇区大小：
#   UFS → "UFS Blocksize: 0x1000"（0x1000 = 4096）
#   EMMC → "EMMC Boot1 Size: ..." / "EMMC USER Size: ..."（扇区固定 512）
RE_ANSI = re.compile(r"\x1b\[[0-9;]*m")
RE_UFS_BLOCK = re.compile(r"UFS Blocksize:\s*(0x[0-9A-Fa-f]+)")
RE_EMMC_MARK = re.compile(r"EMMC (?:Boot1|USER) Size:")


def _detect_storage_from_log(text):
    """从一行 mtkclient 日志里判定 (存储类型, 扇区大小)；未识别返回 None。"""
    clean = RE_ANSI.sub("", text)
    m = RE_UFS_BLOCK.search(clean)
    if m:
        # UFS blocksize 即扇区大小；非 512/4096 的异常值仍按 UFS 默认 4096
        blk = int(m.group(1), 16)
        sector = blk if blk in (512, 4096) else 4096
        return "ufs", sector
    if RE_EMMC_MARK.search(clean):
        return "emmc", 512
    return None


def _validate_pgpt_entries(entries, total_lba):
    """校验从 PGPT.img 读出的分区条目，返回错误字符串列表（空 = 通过）。

    与 mtk_gpt.scatter._validate_layout 同一套不变量（负 LBA / 重叠 / 越界），
    但作用于「已有 PGPT.img」文件里读出的条目——这些条目不经过 resolve_layout，
    是用户从别处拿来的镜像，几何完全固化在文件里，刷错就是不可逆的分区表损坏。
    entries: dict[name -> (guid, first_lba, last_lba)]；total_lba: 盘总 LBA。
    """
    errs = []
    ordered = sorted(entries.items(), key=lambda kv: kv[1][1])
    for name, (_g, first, last) in ordered:
        if first < 0 or last < 0:
            errs.append("分区 %s 的 LBA 为负（first=%d, last=%d）" % (name, first, last))
        if total_lba and last >= total_lba:
            errs.append("分区 %s 越界（last_lba=%d ≥ 总 LBA %d）" % (name, last, total_lba))
    for (na, _ga, fa, la), (nb, _gb, fb, _lb) in zip(
            [(n, g, f, l) for n, (g, f, l) in ordered],
            [(n, g, f, l) for n, (g, f, l) in ordered[1:]]):
        if la >= fb:
            errs.append("分区 %s（last=%d）与 %s（first=%d）重叠" % (na, la, nb, fb))
    return errs


def _validate_pgpt_image(pgpt_path, sector):
    """读取 PGPT.img 并校验其分区条目，返回 (错误列表, 分区数)。

    读取/签名失败抛异常由调用方处理；校验失败返回非空错误列表。
    """
    import struct
    from mtk_gpt import read_existing_entries
    existing, hdr = read_existing_entries(pgpt_path, sector)
    total_lba = struct.unpack_from("<Q", hdr, 32)[0] + 1
    return _validate_pgpt_entries(existing, total_lba), len(existing)


class GptPage(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self._resolved = None   # resolve_layout 结果
        self._sector = 4096
        self._det_storage = None   # 已检测存储类型（"ufs"/"emmc"），用于组合提示标签
        self._det_disk = None      # 已检测磁盘容量（字节），用于组合提示标签
        self._disk_auto = None     # 上次自动回填的容量文本（判断用户是否手动改过）
        self._build()

    # ---------------- UI
    def _build(self):
        # 不再包内层 SmoothScrollArea：外层 main.py 的 page_scroll 已负责整页滚动。
        # 之前这里又包一层 => 双重竖直滚动条（外层页面 + 内层 GPT），右侧两条杂乱。
        # 现在预览表也改成按行数长开、不自己滚，整页高度交给外层 page_scroll，
        # 只保留一条滚动条。
        # GPT 镜像工作目录提前初始化：_flash 里无论走"生成镜像"还是"刷自己的
        # PGPT.img"都要引用它，不能只在生成/patch 流程里赋值（否则直接选自己的
        # 镜像时 self._gpt_dir 不存在 => AttributeError）。
        self._gpt_dir = os.path.join(config.WORK, "gpt")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(16)   # 卡片间距 16px

        outer.addWidget(self._build_gen_group())
        outer.addWidget(self._build_pgpt_group())
        outer.addWidget(self._build_flash_group())
        outer.addStretch(1)   # 内容不足一屏时上对齐，不留大片空白

    def _build_gen_group(self):
        g = Card("生成镜像（纯本地计算，不连接设备）")
        gb = g.body
        gb.setSpacing(12)

        hint = BodyLabel("解析 scatter XML 生成分区表镜像，用于 GPT 损坏后重建。")
        hint.setWordWrap(True)
        gb.addWidget(hint)

        # 行 1：scatter XML 选择（输入框弹性填充 + 浏览按钮）
        r1 = QHBoxLayout()
        r1.setSpacing(15)
        r1.addWidget(BodyLabel("scatter XML"))
        self.in_xml = LineEdit()
        self.in_xml.setPlaceholderText("选择 MTxxxx_Android_scatter.xml 或官方 .txt")
        self.in_xml.setFixedHeight(32)
        r1.addWidget(self.in_xml, 1)
        b_xml = PushButton("浏览…")
        b_xml.setFixedHeight(32)
        b_xml.clicked.connect(self._browse_xml)
        r1.addWidget(b_xml)
        gb.addLayout(r1)

        # 行 2：存储类型 + 磁盘容量（并排，各弹性一半）
        r2 = QHBoxLayout()
        r2.setSpacing(15)
        r2.addWidget(BodyLabel("存储类型"))
        self.cmb_storage = ComboBox()
        self.cmb_storage.addItems(["ufs", "emmc"])
        self.cmb_storage.setFixedHeight(32)
        r2.addWidget(self.cmb_storage, 1)
        r2.addWidget(BodyLabel("磁盘容量"))
        self.in_disk = LineEdit("512GB")
        self.in_disk.setFixedHeight(32)
        self._disk_default = self.in_disk.text().strip()   # 记录默认值，自动回填时判断是否被手动改过
        r2.addWidget(self.in_disk, 1)
        gb.addLayout(r2)

        # 存储类型自动检测提示：设备连上后从 mtkclient 日志抓 UFS/EMMC 标识回填
        self.lbl_detect = BodyLabel("存储类型未检测（可手选，或连接设备自动识别）")
        self.lbl_detect.setWordWrap(True)
        gb.addWidget(self.lbl_detect)

        # 行 3：生成按钮 + 状态文案
        r3 = QHBoxLayout()
        r3.setSpacing(15)
        self.btn_generate = PrimaryPushButton("生成并预览")
        self.btn_generate.clicked.connect(self._generate)
        r3.addWidget(self.btn_generate)
        self.lbl_gen = BodyLabel("")
        self.lbl_gen.setWordWrap(True)
        r3.addWidget(self.lbl_gen, 1)
        gb.addLayout(r3)

        # 预览表独占一行。表格**不自己滚**：高度按行数撑到自然高，滚动交给外层
        # 页面 SmoothScrollArea（否则表格 97 行压在矮视口里自己出竖/横滚动条，
        # 叠加外层页面滚动条 => 右侧一片滚动条，杂乱）。
        self.table = TableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["分区", "起始 LBA", "结束 LBA", "大小"])
        self.table.setBorderVisible(False)
        self.table.setBorderRadius(0)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        # 关掉表格自身滚动条：高度随行数长开，滚动只发生在最外层页面
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 列宽自适应：4 列均分填满表格宽度，不右侧留空
        hh = self.table.horizontalHeader()
        for c in range(4):
            hh.setSectionResizeMode(c, QHeaderView.Stretch)
        gb.addWidget(self.table)
        return g

    MAX_TABLE_H = 520   # 预览表最大高度：97 行也不至于把页面拉得过长，超出由外层页面滚

    def _size_table_to_content(self):
        """把预览表高度撑到自然高（表头 + 行数 × 行高），让它不自己滚。

        表格关掉了自身滚动条，高度必须随行数长开，滚动交给最外层页面
        SmoothScrollArea。设固定高度而非 minimumHeight，避免残留视口滚动条。
        上限 MAX_TABLE_H：行数极多（97 行）时也不至于把页面拉得过长，超出部分
        仍由外层页面滚动条接管。
        """
        rows = self.table.rowCount()
        if rows <= 0:
            self.table.setFixedHeight(40)   # 表头 + 少量留白
            return
        h = (self.table.horizontalHeader().height()
             + rows * self.table.verticalHeader().defaultSectionSize() + 8)
        h = max(60, min(h, self.MAX_TABLE_H))
        self.table.setFixedHeight(h)

    def _build_pgpt_group(self):
        """已有 PGPT.img（分析布局 / Patch 保留原 GUID）分组。"""
        g = Card("已有 PGPT.img（分析 / Patch 保留 GUID）")
        gb = g.body
        gb.setSpacing(12)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.in_pgpt = LineEdit()
        self.in_pgpt.setPlaceholderText("选择已有 PGPT.img（用于分析或 Patch 保留原 GUID）")
        row.addWidget(self.in_pgpt, 1)
        b_pgpt = PushButton("浏览…")
        b_pgpt.clicked.connect(self._browse_pgpt)
        row.addWidget(b_pgpt)
        gb.addLayout(row)

        btns = QHBoxLayout()
        btns.setSpacing(10)
        self.btn_inspect = PushButton("分析布局")
        self.btn_inspect.clicked.connect(self._inspect_pgpt)
        btns.addWidget(self.btn_inspect)
        self.btn_patch = PushButton("Patch 生成（保留原 GUID）")
        self.btn_patch.clicked.connect(self._patch_generate)
        btns.addWidget(self.btn_patch)
        btns.addStretch(1)
        gb.addLayout(btns)

        self.lbl_pgpt = BodyLabel(
            "分析：读取该 PGPT.img 的分区布局填入上表；"
            "Patch：按上方 scatter 重建布局、但保留此 PGPT 里各分区的原 GUID。")
        self.lbl_pgpt.setWordWrap(True)
        gb.addWidget(self.lbl_pgpt)
        return g

    def _browse_pgpt(self):
        """选择已有 PGPT.img 文件。"""
        cur = self.in_pgpt.text().strip() or config.WORK
        _ok, f, _filt = theme.file_dialog(self, "选择 PGPT.img", cur, mode="open",
                                          name_filter="PGPT (*.img);;All (*)")
        if f:
            self.in_pgpt.setText(f)

    def _inspect_pgpt(self):
        """分析已有 PGPT.img：读出分区布局填入预览表（不碰设备）。"""
        pgpt = self.in_pgpt.text().strip()
        if not pgpt or not os.path.isfile(pgpt):
            notify_warning(self, "提示", "请先选择有效的 PGPT.img 文件。")
            return
        sector = self._sector
        try:
            from mtk_gpt import read_existing_entries
            import struct
            existing, hdr = read_existing_entries(pgpt, sector)
        except Exception as e:
            notify_error(self, "分析失败", "读取 PGPT.img 出错：%s" % e)
            return
        import struct as _s
        total_lba = _s.unpack_from("<Q", hdr, 32)[0] + 1
        self.table.setRowCount(0)
        for name, (guid, first, last) in sorted(existing.items(),
                                                key=lambda kv: kv[1][1]):
            row = self.table.rowCount()
            self.table.insertRow(row)
            size = (last - first + 1) * sector
            for col, val in enumerate([name, str(first), str(last),
                                       _hsize(size)]):
                self.table.setItem(row, col, QTableWidgetItem(val))
        self._size_table_to_content()
        self.lbl_pgpt.setText("已分析 %d 个分区，总 %d LBA（来自 %s）"
                              % (len(existing), total_lba,
                                 os.path.basename(pgpt)))

    def _patch_generate(self):
        """Patch 生成：按 scatter 重建布局，但保留所选 PGPT.img 里各分区的原 GUID。

        与 _generate 的区别：_generate 用 generate_gpt_images（全新随机 GUID）；
        patch 走 read_existing_entries + build_entries_table + assemble_images，
        按分区名把原 PGPT 里的 unique GUID 搬到新布局，避免依赖 GUID 的系统
        （Android 加密等）在重建后失效。
        """
        pgpt_in = self.in_pgpt.text().strip()
        if not pgpt_in or not os.path.isfile(pgpt_in):
            notify_warning(self, "提示", "请先选择已有的 PGPT.img（Patch 的 GUID 来源）。")
            return
        xml = self.in_xml.text().strip()
        if not xml or not os.path.isfile(xml):
            notify_warning(self, "提示", "Patch 需要 scatter XML，请先在上方选择并生成。")
            return
        storage = self.cmb_storage.currentText().strip().lower()
        sector = 4096 if storage == "ufs" else 512
        try:
            from mtk_gpt.cli import parse_size
            disk_bytes = parse_size(self.in_disk.text())
        except Exception as e:
            notify_warning(self, "提示", "磁盘容量无法解析：%s" % e)
            return

        try:
            from mtk_gpt import (resolve_layout,
                                 read_existing_entries, build_entries_table,
                                 assemble_images, ENTRY_SIZE)
            from mtk_gpt.scatter import get_reserved_region_sizes
            from ..yaml_scatter_to_xml import parse_scatter_any
            ents = parse_scatter_any(xml, storage)
            if not ents:
                notify_warning(self, "提示",
                               "scatter 里没有 %s 段的分区。" % storage)
                return
            resolved = resolve_layout(ents, disk_bytes, sector)
            pgpt_lba, sgpt_lba = get_reserved_region_sizes(ents, sector)

            existing, existing_hdr = read_existing_entries(pgpt_in, sector)
            num_entries = len(resolved)
            name_to_guid = {name: g for name, (g, _f, _l) in existing.items()}
            entries = bytearray(build_entries_table(resolved, num_entries))
            preserved = 0
            for i, r in enumerate(resolved):
                if r.name in name_to_guid:
                    off = i * ENTRY_SIZE + 16
                    entries[off:off + 16] = name_to_guid[r.name]
                    preserved += 1
            existing_disk_guid = existing_hdr[56:72]
            pgpt, sgpt = assemble_images(bytes(entries), disk_bytes, sector,
                                         num_entries=num_entries,
                                         disk_guid=existing_disk_guid,
                                         pgpt_region_lba=pgpt_lba,
                                         sgpt_region_lba=sgpt_lba)
        except Exception as e:
            notify_error(self, "Patch 失败", "Patch 生成出错：%s" % e)
            return

        self._gpt_dir = os.path.join(config.WORK, "gpt")
        try:
            os.makedirs(self._gpt_dir, exist_ok=True)
            with open(os.path.join(self._gpt_dir, "PGPT.img"), "wb") as f:
                f.write(pgpt)
            with open(os.path.join(self._gpt_dir, "SGPT.img"), "wb") as f:
                f.write(sgpt)
        except Exception as e:
            notify_error(self, "写入失败", "无法写出 PGPT/SGPT：%s" % e)
            return

        self._resolved = resolved
        self._sector = sector
        self._disk_bytes = disk_bytes
        self._fill_table(resolved, sector)
        self.lbl_pgpt.setText("Patch 完成：保留 %d 个原 GUID → %s"
                              % (preserved, self._gpt_dir))
        self.lbl_flash.setText("Patch 镜像就绪，可刷写（当前模式：%s）"
                               % ("按地址" if self.rb_raw.isChecked() else "规范 w gpt"))

    def _build_flash_group(self):
        g = Card("刷写到设备（不可撤销，务必确认）")
        fl = QVBoxLayout()
        g.body.addLayout(fl)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(12)

        self.rb_name = RadioButton("规范写法 w gpt（推荐）")
        self.rb_name.setChecked(True)
        fl.addWidget(self.rb_name)

        self.rb_raw = RadioButton("按地址（兜底）")
        fl.addWidget(self.rb_raw)

        # 长文本警告：HintCard（IconWidget + BodyLabel），替代灰底 QLabel
        fl.addWidget(HintCard(
            "mtkclient 读 GPT 只认主表、不回退备份表。写 GPT 用规范的 w gpt"
            "（裸写 user 区 0x0，不依赖现有表）；SGPT 是盘尾冗余副本，"
            "按名字补写，仅主表即可启动。", level="warning"))

        row = QHBoxLayout()
        row.setSpacing(15)
        self.btn_flash = PushButton("刷写 PGPT/SGPT")
        self.btn_flash.setObjectName("danger")
        self.btn_flash.clicked.connect(self._flash)
        row.addWidget(self.btn_flash)

        self.lbl_flash = BodyLabel("生成镜像，或在上方选已有 PGPT.img 后可刷写")
        self.lbl_flash.setWordWrap(True)
        row.addWidget(self.lbl_flash, 1)
        fl.addLayout(row)
        return g

    # ---------------- 生成
    # ---------------- 存储类型 / 磁盘容量自动检测
    def _update_detect_label(self):
        """组合存储类型 + 磁盘容量的检测结果到提示标签。"""
        parts = []
        if self._det_storage:
            parts.append("存储类型 %s（扇区 %d）"
                         % (self._det_storage.upper(), self._sector))
        if self._det_disk:
            parts.append("磁盘容量 %s" % _hsize(self._det_disk))
        if parts:
            self.lbl_detect.setText("✓ 已从设备检测到：%s — 生成将据此回填"
                                    % "，".join(parts))
        else:
            self.lbl_detect.setText("存储类型未检测（可手选，或连接设备自动识别）")

    def _apply_storage(self, storage, sector):
        """应用检测到的存储类型 + 扇区大小（日志文本与结构化信号共用）。"""
        if not storage:
            return
        idx = 0 if storage.lower() == "ufs" else 1
        if self.cmb_storage.currentIndex() != idx:
            self.cmb_storage.setCurrentIndex(idx)
        self._sector = sector
        self._det_storage = storage.lower()
        self._update_detect_label()

    def on_log_line(self, text):
        """从 mtkclient 日志行判定 UFS/EMMC 并回填存储类型 + 扇区大小。

        连接设备后 mtkclient 会打印 UFS Blocksize / EMMC ... Size，
        据此自动选定存储类型，避免手选错误导致扇区大小不对、GPT 作废。
        （server 模式通常不打印这些行，作为非 server 路径的兜底。）
        """
        det = _detect_storage_from_log(text)
        if not det:
            return
        storage, sector = det
        self._apply_storage(storage, sector)

    def on_storage_detected(self, storage, sector):
        """结构化回填存储类型（来自 server 会话的 DA 探测结果，不依赖日志文本）。

        server 模式下 mtkclient 不打印 "UFS Blocksize" 等探测行，on_log_line 的
        文本检测收不到；改由 DA 配置阶段直接上报 flashtype/pagesize。
        storage: "ufs"/"emmc"/...；sector: 扇区字节数。
        """
        self._apply_storage(storage, sector)

    def on_disk_detected(self, disk_bytes):
        """回填磁盘容量（来自 GPT 的 "Total disk size"，经 device_meta 传入）。

        仅当用户未手动改过容量输入框（仍为默认值或上次自动值）时回填，
        避免覆盖用户手填的目标容量。回填用裸字节数，parse_size 可精确还原，
        不经过人类可读单位的舍入，保证 GPT 布局与设备实际容量一致。
        """
        if not disk_bytes or disk_bytes <= 0:
            return
        self._det_disk = int(disk_bytes)
        cur = self.in_disk.text().strip()
        if cur in ("", self._disk_default, self._disk_auto):
            self.in_disk.setText(str(self._det_disk))
            self._disk_auto = str(self._det_disk)
        self._update_detect_label()

    def _browse_xml(self):
        _ok, f, _filt = theme.file_dialog(
            self, "选择 scatter（XML 或官方 txt）", mode="open",
            name_filter="Scatter (*.xml *.txt);;Scatter XML (*.xml);;All (*)")
        if f:
            self.in_xml.setText(f)

    def _generate(self):
        try:
            from mtk_gpt import resolve_layout, generate_gpt_images
            from mtk_gpt.cli import parse_size
            from ..yaml_scatter_to_xml import parse_scatter_any
        except Exception as e:
            notify_error(self, "加载失败", "无法加载 mtk_gpt 库：%s" % e)
            return

        xml = self.in_xml.text().strip()
        if not xml or not os.path.isfile(xml):
            notify_warning(self, "提示", "请先选择有效的 scatter XML 文件。")
            return
        storage = self.cmb_storage.currentText().strip().lower()
        try:
            disk_bytes = parse_size(self.in_disk.text())
        except Exception as e:
            notify_warning(self, "提示", "磁盘容量无法解析：%s" % e)
            return
        sector = 4096 if storage == "ufs" else 512

        try:
            ents = parse_scatter_any(xml, storage)
            if not ents:
                notify_warning(self, "提示",
                                    "scatter 里没有 %s 段的分区，请确认存储类型。"
                                    % storage)
                return
            resolved = resolve_layout(ents, disk_bytes, sector)
            pgpt, sgpt = generate_gpt_images(resolved, disk_bytes, sector)
        except Exception as e:
            notify_error(self, "生成失败",
                                 "scatter 解析或 GPT 生成出错：%s" % e)
            return

        self._gpt_dir = os.path.join(config.WORK, "gpt")
        try:
            os.makedirs(self._gpt_dir, exist_ok=True)
            with open(os.path.join(self._gpt_dir, "PGPT.img"), "wb") as f:
                f.write(pgpt)
            with open(os.path.join(self._gpt_dir, "SGPT.img"), "wb") as f:
                f.write(sgpt)
        except Exception as e:
            notify_error(self, "写入失败", "无法写出 PGPT/SGPT：%s" % e)
            return

        self._resolved = resolved
        self._sector = sector
        self._disk_bytes = disk_bytes
        self._fill_table(resolved, sector)
        self.lbl_gen.setText("已生成 %d 个分区 → %s" % (len(resolved), self._gpt_dir))
        self.lbl_flash.setText("镜像就绪，可刷写（当前模式：%s）"
                               % ("按地址" if self.rb_raw.isChecked() else "规范 w gpt"))

    def _fill_table(self, resolved, sector):
        self.table.setRowCount(0)
        for p in resolved:
            row = self.table.rowCount()
            self.table.insertRow(row)
            size = (p.last_lba - p.first_lba + 1) * sector
            for col, val in enumerate([p.name, str(p.first_lba),
                                       str(p.last_lba), _hsize(size)]):
                self.table.setItem(row, col, QTableWidgetItem(val))
        self._size_table_to_content()

    # ---------------- 刷写
    def _has_images(self):
        return (self._resolved is not None
                and os.path.isfile(os.path.join(self._gpt_dir, "PGPT.img"))
                and os.path.isfile(os.path.join(self._gpt_dir, "SGPT.img")))

    def _flash(self):
        # 规范 w gpt 模式：没有生成镜像时，允许直接刷「已有 PGPT.img」组里选的
        # 自己的镜像（w gpt 只需主 GPT 即可启动，SGPT 是冗余、可选），不再强制
        # 「先生成镜像」。按地址模式仍需生成的 PGPT/SGPT（要按盘尾偏移写 SGPT）。
        pgpt = os.path.join(self._gpt_dir, "PGPT.img")
        sgpt = os.path.join(self._gpt_dir, "SGPT.img")
        own_pgpt = self.in_pgpt.text().strip()   # 用户选的自己的 PGPT.img

        if self.rb_name.isChecked():
            # 优先用生成的镜像；没有则回退到用户选的自己的 PGPT.img
            using_own = False
            if self._has_images():
                pass
            elif own_pgpt and os.path.isfile(own_pgpt):
                pgpt = own_pgpt
                using_own = True
                self.main.append_log("[GPT] 未生成镜像，直接刷入所选 PGPT.img：%s\n"
                                     % os.path.basename(own_pgpt))
            else:
                notify_warning(self, "提示", "请先生成镜像，或在「已有 PGPT.img」选择要刷入的镜像。")
                return
            # 规范写法：w gpt 是 mtkclient 关键字，裸写 user 区 0x0，不依赖现有 GPT。
            # SGPT 是盘尾冗余副本，主 GPT 就位后按名字补写（仅主表即可启动）。
            steps = [
                (["w", "gpt", pgpt], "gpt (主 GPT，裸写 user 0x0)"),
            ]
            # 生成的流程才有 SGPT；刷自己的镜像时没有 SGPT，只写主 GPT（足够启动）
            if os.path.isfile(sgpt):
                steps.append((["w", "sgpt", sgpt], "sgpt (备份 GPT，冗余)"))
            confirm_text = (
                "将用规范写法写入 GPT：\n"
                "  w gpt  → 主 GPT 裸写到 user 区起始(0x0)，不依赖现有分区表；\n"
                + ("  w sgpt → 备份 GPT（盘尾冗余副本）。\n\n" if os.path.isfile(sgpt)
                   else "  （未生成 SGPT，仅写主 GPT，足够启动。）\n\n"))
            if using_own:
                # 直接刷原机备份的 PGPT.img：几何（分区偏移/大小/SGPT 位置）已固化在
                # 镜像里，来自原机。上方「存储类型」「磁盘容量」只影响本地生成/patch
                # 流程，对这条路径完全不参与——明确告知，免得误以为要核对容量。
                confirm_text += (
                    "刷入的是所选镜像 %s，其分区几何来自原机备份；\n"
                    "上方「存储类型」「磁盘容量」字段对本次刷写无效，无需核对。\n\n"
                    % os.path.basename(pgpt))
            confirm_text += "该操作不可撤销，写错会导致设备无法启动。\n\n确定继续？"
        else:
            # raw 恢复：先写 PGPT 到 user 区起始(0x0)恢复可读 GPT，再按名字补 SGPT
            parttype = "lu2" if self.cmb_storage.currentText() == "ufs" else "user"
            steps = [
                (["wo", "0x0", hex(os.path.getsize(pgpt)), pgpt,
                  "--parttype", parttype], "PGPT (raw @ user 0x0)"),
                (["w", "sgpt", sgpt], "sgpt (GPT 恢复后按名字补写)"),
            ]
            confirm_text = (
                "主 GPT 损坏恢复模式：\n"
                "  1) 先按地址把 PGPT 写到 user 区起始(0x0)，恢复出可读的 GPT；\n"
                "  2) 再按分区名补写 SGPT。\n\n"
                "PGPT/SGPT 的分区几何在生成/patch 时已算入镜像，本次按地址刷写不再引用\n"
                "上方「磁盘容量」字段；但镜像必须与本机匹配（原机备份或同机型 scatter），\n"
                "刷入不匹配的布局会破坏数据区。\n"
                "该操作不可撤销，确定继续？")

        # 刷写前最终校验：无论镜像来自「生成」还是用户自带的 PGPT.img，都重新读
        # 一遍分区条目，拦下负 LBA / 重叠 / 越界。这是 GPT 写坏 = 不可逆变砖的
        # 最后一道闸——生成的镜像已在 resolve_layout 校验过，但用户自带的镜像
        # 几何固化在文件里、从没经过校验，必须在此独立把关。
        try:
            errs, _n = _validate_pgpt_image(pgpt, self._sector)
        except Exception as e:
            notify_error(self, "GPT 校验失败",
                         "读取 PGPT.img 出错（请确认「存储类型」与镜像实际扇区一致）：%s" % e)
            return
        if errs:
            notify_error(self, "GPT 校验未通过，已拒绝刷写",
                         "所选 PGPT.img 的分区布局不合法，刷入会导致分区数据互相覆盖或"
                         "设备无法启动：\n\n" + "\n".join(errs[:8])
                         + ("\n…" if len(errs) > 8 else ""))
            return

        if not self._confirm("确认刷写 GPT", confirm_text):
            return
        self.main.run_sequence(steps, "GPT 重建刷写", done=self._on_done,
                               kind="write")

    def _on_done(self, results):
        ok = sum(1 for rc, _ in results if rc == 0)
        self.main.append_log("[GPT] 刷写结束：%d/%d 步成功\n"
                             % (ok, len(results)))

    def _confirm(self, title, text):
        return confirm(self, title, text, yes="确认执行", cancel="取消")

    def set_enabled(self, allowed):
        ok = "write" in allowed
        self.btn_flash.setEnabled(ok)
