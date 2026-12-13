# -*- coding: utf-8 -*-
"""payload 解包页：进程内调用 payload_dumper 把 Android OTA payload.bin 解成分区镜像。

实现方式（进程内库调用）：
    直接 import vendored payload_dumper 的 Dumper。进度经 progress_cb 回调驱动
    本页的 ProgressBar，中止走 Dumper.cancel()
    协作式取消。不依赖子进程、enlighten、httpx。

输入：独立 payload.bin，或含 payload.bin 的 ZIP（OTA 包）——payload_dumper 自动识别。
解出的 <分区>.img 落在输出目录。
"""
import os

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QPlainTextEdit,
    QTableWidgetItem, QVBoxLayout, QWidget,
)
from ..fluent import (
    PushButton, PrimaryPushButton, LineEdit, CheckBox, TableWidget,
    ProgressBar, confirm, notify_warning, notify_error, notify_success,
    Card, BodyLabel, HintCard, FlowLayout,
)

from .. import config, theme
from .. import payload as pl

# 解包默认输出目录
DEFAULT_OUT = os.path.join(config.WORK, "payload")


def _hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%.0f %s" if u == "B" else "%.2f %s") % (n, u)
        n /= 1024
    return "%.2f GB" % n


class PayloadWorker(QThread):
    """进程内跑 Dumper 解包（不碰设备）。进度经 progress 信号驱动真进度条。"""

    # (done_ops, total_ops, partition_name)
    progress = Signal(int, int, str)
    done = Signal(int, str, list)   # (rc, message, 已解出的文件路径列表)

    def __init__(self, payload_source, out_dir, names, workers, headers=None, parent=None):
        super().__init__(parent)
        self.payload_source = payload_source
        self.out_dir = out_dir
        self.names = list(names)
        self.workers = workers
        self.headers = headers or {}
        self._dumper = None

    def cancel(self):
        """线程安全：置 Dumper 的取消标志，已提交的 op 在下一检查点退出。"""
        if self._dumper is not None:
            self._dumper.cancel()

    def run(self):
        # 节流：op 可能上千，只在整体百分比变化时 emit，避免刷爆事件循环。
        state = {"last_pct": -1}

        def cb(done, total, name):
            pct = (done * 100 // total) if total else 0
            if pct != state["last_pct"]:
                state["last_pct"] = pct
                self.progress.emit(done, total, name)

        files = []
        try:
            d = pl.open_extractor(
                self.payload_source, self.out_dir, self.names,
                self.workers, progress_cb=cb, headers=self.headers)
            self._dumper = d
            try:
                d.run()
            finally:
                try:
                    d.payloadfile.close()
                except Exception:
                    pass
            if d._cancel:
                self.done.emit(-1, "已中止", [])
                return
            names = self.names or [p["partition_name"] for p in
                                   getattr(d, "partitions_info", [])]
            files = pl.extracted_files(self.out_dir, names)
            if not files:
                self.done.emit(-1, "解包结束但未在输出目录找到镜像", [])
                return
            self.done.emit(0, "解出 %d 个分区镜像" % len(files), files)
        except Exception as e:
            self.done.emit(-1, str(e), [])


class PayloadPage(QWidget):
    """payload 解包页：进程内调 payload_dumper 解出分区镜像（带真进度条）。"""

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._worker = None
        self._payload_source = ""   # 当前 payload 源（本地路径或 URL）
        self._headers = {}          # URL 模式的自定义请求头
        self._partitions = []     # scan 出的分区信息
        self._last_files = []     # 最近一次解出的镜像
        self._filter_text = ""    # 当前搜索词（小写）；重建表格后重新应用，避免过滤丢失
        self._build()

    # ---------------- UI
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            "把 Android OTA 的 payload.bin（或含它的 ZIP 整包）解成各分区镜像"
            "（system/vendor/boot/dtbo…）。进程内调用 payload_dumper，纯本地、不碰设备。"
            "解出的 .img 可拿去刷写。",
            level="info"))

        # ---- 输入
        gin = Card("payload 文件")
        g = gin.body
        r1 = QHBoxLayout()
        r1.addWidget(BodyLabel("payload"))
        self.in_payload = LineEdit()
        self.in_payload.setPlaceholderText("本地 payload.bin/.zip 路径，或 http(s):// 远程 URL")
        r1.addWidget(self.in_payload, 1)
        b_pick = PushButton("浏览…")
        b_pick.clicked.connect(self._browse_payload)
        r1.addWidget(b_pick)
        g.addLayout(r1)

        # 自定义请求头（仅 URL 生效）：鉴权下载链接常需 token / 特定 UA。
        # 多行「Key: Value」，每行一条；本地文件时忽略。
        r_hdr = QHBoxLayout()
        r_hdr.addWidget(BodyLabel("请求头"))
        self.in_headers = QPlainTextEdit()
        self.in_headers.setPlaceholderText(
            "仅 http(s) URL 生效，可留空。每行一条，如：\n"
            "Authorization: Bearer xxx\nUser-Agent: my-downloader")
        self.in_headers.setMaximumHeight(64)
        r_hdr.addWidget(self.in_headers, 1)
        g.addLayout(r_hdr)

        r_out = QHBoxLayout()
        r_out.addWidget(BodyLabel("输出目录"))
        self.in_out = LineEdit(DEFAULT_OUT)
        r_out.addWidget(self.in_out, 1)
        b_out = PushButton("浏览…")
        b_out.clicked.connect(self._browse_out)
        r_out.addWidget(b_out)
        g.addLayout(r_out)

        bar = FlowLayout()
        bar.setHorizontalSpacing(15)
        bar.setVerticalSpacing(8)
        # 搜索分区名（同「分区表」页）：容器变窄自动换行，过滤按名匹配
        self.search = LineEdit()
        self.search.setPlaceholderText("搜索分区名…")
        self.search.textChanged.connect(self._filter)
        self.search.setMaximumWidth(200)
        bar.addWidget(self.search)
        bar.addWidget(BodyLabel("并行 worker"))
        self.in_workers = LineEdit(str(max(1, (os.cpu_count() or 2) // 2)))
        self.in_workers.setMaximumWidth(70)
        bar.addWidget(self.in_workers)
        self.chk_all = CheckBox("全选")
        self.chk_all.stateChanged.connect(self._toggle_all)
        bar.addWidget(self.chk_all)
        b_scan = PushButton("解析分区表")
        b_scan.clicked.connect(self._scan)
        bar.addWidget(b_scan)
        g.addLayout(bar)
        v.addWidget(gin)

        # ---- 分区表
        self.table = TableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["", "分区", "大小", "SHA256"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 36)
        self.table.setMinimumHeight(220)
        v.addWidget(self.table, 1)

        # ---- 进度 + 动作
        gout = Card("解包")
        g = gout.body
        self.progress = ProgressBar()
        self.progress.setValue(0)
        g.addWidget(self.progress)
        btns = QHBoxLayout()
        btns.setSpacing(15)
        self.btn_extract = PrimaryPushButton("开始解包")
        self.btn_extract.clicked.connect(self._start_extract)
        self.btn_extract.setEnabled(False)
        btns.addWidget(self.btn_extract)
        self.btn_abort = PushButton("中止")
        self.btn_abort.clicked.connect(self._abort)
        self.btn_abort.setEnabled(False)
        btns.addWidget(self.btn_abort)
        btns.addStretch(1)
        g.addLayout(btns)

        self.lbl_status = BodyLabel("就绪。先选择 payload 并解析分区表。")
        self.lbl_status.setWordWrap(True)
        g.addWidget(self.lbl_status, 1)
        v.addWidget(gout)

    # ---------------- 浏览
    def _browse_payload(self):
        cur = os.path.dirname(self.in_payload.text().strip()) or config.WORK
        # mode="open" 时 file_dialog 返回 (exec, 路径, 过滤器) 三个值
        _ok, f, _filt = theme.file_dialog(
            self, "选择 payload.bin / .zip", cur, mode="open",
            name_filter="payload (*.bin *.zip);;All (*)")
        if f:
            self.in_payload.setText(f)
            self._scan()

    def _browse_out(self):
        cur = self.in_out.text().strip() or DEFAULT_OUT
        _ok, d = theme.file_dialog(self, "选择输出目录", cur, mode="dir")
        if d:
            self.in_out.setText(d)

    # ---------------- 源 / 请求头
    def _current_source(self):
        """取当前 payload 源 + 解析出的请求头。

        返回 (source, headers)；输入为空或 URL 模式缺 httpx 时弹提示并返回 None。
        """
        source = self.in_payload.text().strip()
        if not source:
            notify_warning(self, "提示", "请先填入 payload 路径或 http(s) URL。")
            return None
        headers = pl.parse_headers(self.in_headers.toPlainText())
        if pl.is_url(source) and not pl.httpx_available():
            notify_error(self, "缺少 httpx",
                         "URL 模式需要 httpx。\n请先安装：uv pip install httpx（或 pip install httpx）；\n"
                         "或改用本地 payload.bin / .zip 文件。")
            return None
        return source, headers

    # ---------------- 解析分区表
    def _scan(self):
        got = self._current_source()
        if not got:
            return
        source, headers = got
        try:
            parts = pl.scan(source, headers=headers)
        except pl.PayloadError as e:
            notify_error(self, "解析失败", str(e))
            self.lbl_status.setText("解析失败：%s" % e)
            return
        if not parts:
            notify_warning(self, "提示", "payload 里没有解析到分区。")
            return
        self._payload_source = source
        self._headers = headers
        self._partitions = parts
        self.table.setRowCount(0)
        for p in parts:
            row = self.table.rowCount()
            self.table.insertRow(row)
            it = QTableWidgetItem()
            it.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            it.setCheckState(Qt.Checked)
            self.table.setItem(row, 0, it)
            self.table.setItem(row, 1, QTableWidgetItem(p["partition_name"]))
            self.table.setItem(row, 2, QTableWidgetItem(p.get("size_readable", "")))
            h = p.get("hash", "")
            self.table.setItem(row, 3, QTableWidgetItem(h))
        # 流式建表后按当前搜索词过滤，避免搜索状态下重新解析丢失过滤视图
        self._apply_filter()
        label = source if pl.is_url(source) else os.path.basename(source)
        self.lbl_status.setText(
            "✓ %s ｜ 共 %d 个分区，已全选。点「开始解包」。" % (label, len(parts)))
        self.btn_extract.setEnabled(True)
        notify_success(self, "已解析", "payload 含 %d 个分区。" % len(parts))

    def _toggle_all(self, state):
        cs = Qt.CheckState.Checked if Qt.CheckState(state) == Qt.CheckState.Checked \
            else Qt.CheckState.Unchecked
        for row in range(self.table.rowCount()):
            self.table.item(row, 0).setCheckState(cs)

    def _selected_names(self):
        out = []
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).checkState() == Qt.Checked:
                out.append(self.table.item(row, 1).text())
        return out

    def _selected_total_bytes(self, names):
        """勾选分区的总字节数（用 scan 出的 size_in_bytes，勾选名不在表里按 0 计）。"""
        sizes = {p["partition_name"]: int(p.get("size_in_bytes") or 0)
                 for p in self._partitions}
        return sum(sizes.get(n, 0) for n in names)

    # ---------------- 搜索过滤
    def _filter(self, text):
        """搜索框输入变化：保存搜索词并应用到当前所有行（按分区名过滤）。"""
        self._filter_text = text.strip().lower()
        self._apply_filter()

    def _apply_filter(self):
        """按当前搜索词隐藏/显示行（重建表格后调用，避免过滤丢失）。"""
        text = self._filter_text
        for row in range(self.table.rowCount()):
            name = self.table.item(row, 1).text().lower()
            self.table.setRowHidden(row, bool(text) and text not in name)

    # ---------------- 解包
    def _start_extract(self):
        if self._worker is not None:
            notify_warning(self, "提示", "已有解包任务在运行。")
            return
        if not self._payload_source:
            notify_warning(self, "提示", "请先解析分区表。")
            return
        names = self._selected_names()
        if not names:
            notify_warning(self, "提示", "请至少勾选一个要解出的分区。")
            return
        out_dir = self.in_out.text().strip() or DEFAULT_OUT
        try:
            workers = max(1, int(self.in_workers.text().strip() or 1))
        except ValueError:
            workers = 1

        src_label = self._payload_source if pl.is_url(self._payload_source) \
            else os.path.basename(self._payload_source)

        # 按勾选分区的真实总大小生成提示：小分区不夸大成「GB 级写盘」。
        total = self._selected_total_bytes(names)
        if total >= 1024 ** 3:
            size_note = "合计约 %.1f GB，解包为 GB 级写盘，耗时较长。" % (total / 1024 ** 3)
        elif total >= 1024 ** 2:
            size_note = "合计约 %.0f MB。" % (total / 1024 ** 2)
        else:
            size_note = "合计约 %.0f KB，体积较小，很快完成。" % (total / 1024)

        if not confirm(self, "开始解包 payload",
                       "输入：%s\n输出：%s\n分区数：%d\n并行：%d\n%s\n\n确定开始？"
                       % (src_label, out_dir, len(names), workers, size_note)):
            return

        self.main.append_log("[payload] 解包 %s → %s（%d 分区）\n"
                             % (src_label, out_dir, len(names)))
        self._set_busy(True)
        self.progress.setValue(0)
        self.lbl_status.setText("正在解包…（0%）")
        self._worker = PayloadWorker(self._payload_source, out_dir, names, workers,
                                     headers=self._headers)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_progress(self, done, total, name):
        pct = (done * 100 // total) if total else 0
        self.progress.setValue(pct)
        self.lbl_status.setText("正在解包 %s…（%d/%d ops，%d%%）" % (name, done, total, pct))

    def _on_done(self, rc, message, files):
        self._set_busy(False)
        self._worker = None
        self._last_files = files
        if rc == 0:
            self.progress.setValue(100)
            self.lbl_status.setText("✓ %s\n输出目录：%s" % (message, self.in_out.text().strip()))
            notify_success(self, "解包完成", message)
            self.main.append_log("[payload] ✓ %s\n" % message)
        else:
            self.lbl_status.setText("✗ %s" % message)
            if message != "已中止":
                notify_error(self, "解包失败", message)
                self.main.append_log("[payload] ✗ %s\n" % message)
            else:
                self.main.append_log("[payload] 已中止\n")

    def _abort(self):
        if self._worker is not None:
            self._worker.cancel()
            self.lbl_status.setText("正在中止…")

    def _set_busy(self, busy):
        self.btn_extract.setEnabled(not busy and bool(self._payload_source))
        self.btn_abort.setEnabled(busy)

    def set_enabled(self, allowed):
        """解 payload 是纯本地操作，不依赖设备连接——始终可点。"""
        pass
