# -*- coding: utf-8 -*-
"""Super 重组页：调用 oplus_super_packer 把固件包里的逻辑分区镜像合成为 super.img。

为什么独立成页：
    super 合成是纯本地、耗时长（十几个 GB 级 sparse 展开 + lpmake 组装）、流程自洽的
    操作，不碰设备、不走 mtkclient server。独立成 tab 边界清晰，也方便放独立的进度/日志。

实现方式（子进程调用）：
    直接 `python oplus_super_packer.py --path <固件包> ...` 起子进程，流式读它的 stdout
    进日志区。工具自己负责解析 super_def.json、sparse→raw 展开、lpmake 组装、Virtual A/B
    和 super_meta 校验。
    工具及其自带的 partition_tools_linux(lpmake/simg2img) 位于 MTKFlasher 同级的
    oplus_super_packer/ 目录，binpath 由工具按自身位置自动解析，无需我们传。

合成完成后可选「刷写 super 到设备」，走主窗口的 run_command（w super <img>，二次确认）。
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QHeaderView, QTableWidgetItem, QVBoxLayout,
    QWidget, QAbstractItemView,
)
from ..fluent import (
    PushButton, PrimaryPushButton, LineEdit, CheckBox, ComboBox, TableWidget,
    RadioButton, confirm, notify_warning, notify_error, notify_success,
    Card, BodyLabel, HintCard, ToolTipFilter, ToolTipPosition, FlowLayout,
)

from .. import config, theme

# 去掉 colorama/ANSI 转义，界面日志只显示纯文本
RE_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# oplus_super_packer 已 vendored 进 MTKFlasher（RES/oplus_super_packer，RES=源码根或
# 打包后的 _internal），含跨平台 partition_tools（Win）/ partition_tools_linux（lpmake/simg2img 等）。
SUPER_PACKER_DIR = os.path.join(config.RES, "oplus_super_packer")
SUPER_PACKER_PY = os.path.join(SUPER_PACKER_DIR, "oplus_super_packer.py")


def _hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%.0f %s" if u == "B" else "%.2f %s") % (n, u)
        n /= 1024
    return "%.2f GB" % n


class SuperPackerWorker(QThread):
    """运行 oplus_super_packer.py 的本地子进程（不碰设备、不走 mtk server）。

    复用 MtkWorker 的 Popen + reader 线程 + line/done 信号模式，但去掉 mtk session
    解析——super 合成的输出是纯文本进度，直接进日志区即可。
    """

    line = Signal(str)
    done = Signal(int, str, bool)   # (returncode, 完整输出, 是否超时)

    def __init__(self, args, cwd, timeout=7200, parent=None):
        super().__init__(parent)
        self.args = list(args)
        self.cwd = cwd
        self.timeout = timeout
        self._stop = False
        self.proc = None

    def stop(self):
        """请求中止（下一次读到输出时退出循环并杀进程树）。"""
        self._stop = True

    def _kill_tree(self):
        if self.proc is None:
            return
        try:
            if sys.platform == "win32":
                subprocess.call(["taskkill", "/PID", str(self.proc.pid),
                                 "/T", "/F"], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
            else:
                self.proc.terminate()
        except Exception:
            pass

    def run(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        # 工具在自己的目录里找 partition_tools_linux（按 __file__ 解析 binpath），
        # 但 .temp 临时目录建在 cwd，故 cwd 用固件包目录（可写）。
        try:
            self.proc = subprocess.Popen(
                [config.PYTHON_EXE, SUPER_PACKER_PY] + self.args,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                cwd=self.cwd, env=env,
                creationflags=config.CREATE_NO_WINDOW,
                startupinfo=config.STARTUPINFO,
            )
        except Exception as e:
            self.done.emit(-1, "启动失败: %s" % e, False)
            return

        q = queue.Queue()

        def reader():
            try:
                while True:
                    b = self.proc.stdout.read(4096)
                    if not b:
                        break
                    q.put(b)
            except Exception:
                pass
            q.put(None)

        threading.Thread(target=reader, daemon=True).start()
        chunks = []
        deadline = time.time() + self.timeout
        timed_out = False
        while True:
            try:
                b = q.get(timeout=0.1)
            except queue.Empty:
                b = b""
            if b is None:
                break
            if b:
                s = b.decode("utf-8", "replace")
                chunks.append(s)
                self.line.emit(RE_ANSI.sub("", s))
            if self._stop:
                break
            if time.time() > deadline:
                timed_out = True
                break
        if timed_out or self._stop:
            self._kill_tree()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass
        rc = self.proc.returncode if self.proc.returncode is not None else -1
        if timed_out:
            rc = -1
        if self._stop:
            self.line.emit("\n[已中止]\n")
        elif timed_out:
            self.line.emit("\n[超时]\n")
        self.done.emit(rc, "".join(chunks), timed_out)


class SuperPage(QWidget):
    """Super 重组页：调 oplus_super_packer 子进程把逻辑分区合成 super.img。"""

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._worker = None
        self._super_img = ""      # 最近一次合成/检测到的可用 super.img
        self._def_info = None     # 解析出的 super_def 摘要
        self._allowed = ""        # 最近一次 set_enabled 收到的权限集（判断可写）
        self._busy = False        # 是否正在合成
        self._build()

    # ---------------- UI
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            "把 ColorOS/OPPO 固件包里散落的逻辑分区镜像（system/vendor/odm/my_* 等），"
            "按官方 super_def.json 布局合成为一个可刷写的 super.img。"
            "调用 oplus_super_packer（纯本地、不碰设备）。合成后可刷写到设备 super 分区。",
            level="info"))

        # ---- 输入：固件包目录
        gin = Card("固件包")
        g = gin.body
        r1 = QHBoxLayout()
        r1.addWidget(BodyLabel("固件包目录"))
        self.in_pkg = LineEdit()
        self.in_pkg.setPlaceholderText("选择含 META/super_def.*.json 的固件包目录")
        r1.addWidget(self.in_pkg, 1)
        b_pkg = PushButton("浏览…")
        b_pkg.clicked.connect(self._browse_pkg)
        r1.addWidget(b_pkg)
        g.addLayout(r1)

        # 检测结果提示
        self.lbl_detect = BodyLabel("未检测 super_def")
        self.lbl_detect.setWordWrap(True)
        g.addWidget(self.lbl_detect)
        b_detect = PushButton("解析 super_def")
        b_detect.clicked.connect(self._detect)
        g.addWidget(b_detect)
        v.addWidget(gin)

        # ---- 选项
        gopt = Card("合成选项")
        g = gopt.body
        bar = FlowLayout()
        bar.setHorizontalSpacing(15)
        bar.setVerticalSpacing(8)
        # 模式：domestic / fullota
        self.rb_dom = RadioButton("domestic（标准包）")
        self.rb_dom.setChecked(True)
        self.rb_full = RadioButton("fullota（完整 OTA）")
        bar.addWidget(BodyLabel("模式"))
        bar.addWidget(self.rb_dom)
        bar.addWidget(self.rb_full)
        g.addLayout(bar)

        r_ota = QHBoxLayout()
        r_ota.addWidget(BodyLabel("FULL_OTA 目录"))
        self.in_ota = LineEdit()
        self.in_ota.setPlaceholderText("fullota 模式下必填")
        r_ota.addWidget(self.in_ota, 1)
        b_ota = PushButton("浏览…")
        b_ota.clicked.connect(self._browse_ota)
        r_ota.addWidget(b_ota)
        g.addLayout(r_ota)

        bar2 = FlowLayout()
        bar2.setHorizontalSpacing(15)
        bar2.setVerticalSpacing(8)
        self.chk_vab = CheckBox("Virtual A/B")
        self.chk_vab.setChecked(True)
        self.chk_vab.installEventFilter(
            ToolTipFilter(self.chk_vab, showDelay=300, position=ToolTipPosition.TOP))
        self.chk_vab.setToolTip("lpmake --virtual-ab。OPPO 新机型基本都启用。")
        bar2.addWidget(self.chk_vab)
        bar2.addWidget(BodyLabel("metadata槽"))
        self.cmb_mslots = ComboBox()
        self.cmb_mslots.addItems(["2", "3"])
        self.cmb_mslots.setCurrentText("3")
        bar2.addWidget(self.cmb_mslots)
        self.chk_sparse = CheckBox("输出 sparse")
        self.chk_sparse.setToolTip("勾选则输出 sparse 格式 super.img（体积小，刷写前需再展开）。")
        self.chk_sparse.installEventFilter(
            ToolTipFilter(self.chk_sparse, showDelay=300, position=ToolTipPosition.TOP))
        bar2.addWidget(self.chk_sparse)
        self.chk_abab = CheckBox("ABAB 布局")
        self.chk_abab.setToolTip("按 super_meta.raw 排布 ABAB 布局（少见，通常不勾）。")
        self.chk_abab.installEventFilter(
            ToolTipFilter(self.chk_abab, showDelay=300, position=ToolTipPosition.TOP))
        bar2.addWidget(self.chk_abab)
        g.addLayout(bar2)

        # my_preload / my_company 覆盖
        r_pre = QHBoxLayout()
        r_pre.addWidget(BodyLabel("my_preload 覆盖"))
        self.in_preload = LineEdit()
        self.in_preload.setPlaceholderText("可选：替换 my_preload 镜像")
        r_pre.addWidget(self.in_preload, 1)
        b_pre = PushButton("浏览…")
        b_pre.clicked.connect(lambda: self._browse_out(self.in_preload, "选择 my_preload 镜像"))
        r_pre.addWidget(b_pre)
        g.addLayout(r_pre)
        r_com = QHBoxLayout()
        r_com.addWidget(BodyLabel("my_company 覆盖"))
        self.in_company = LineEdit()
        self.in_company.setPlaceholderText("可选：替换 my_company 镜像")
        r_com.addWidget(self.in_company, 1)
        b_com = PushButton("浏览…")
        b_com.clicked.connect(lambda: self._browse_out(self.in_company, "选择 my_company 镜像"))
        r_com.addWidget(b_com)
        g.addLayout(r_com)
        v.addWidget(gopt)

        # ---- super_def 分区清单
        self.table = TableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["分区", "组", "大小", "来源镜像"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setColumnWidth(0, 170)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 100)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setMinimumHeight(200)
        v.addWidget(self.table, 1)

        # ---- 输出 + 动作
        gout = Card("输出与合成")
        g = gout.body
        # 输出路径由工具固定（domestic → <包>/IMAGES/super.img；fullota → <OTA>/super.img），
        # 不支持自定义，故只读显示推算结果，避免用户误以为可改。
        r_out = QHBoxLayout()
        r_out.addWidget(BodyLabel("输出 super.img"))
        self.in_out = LineEdit()
        self.in_out.setReadOnly(True)
        self.in_out.setPlaceholderText("解析 super_def 后自动显示（由工具固定）")
        r_out.addWidget(self.in_out, 1)
        g.addLayout(r_out)

        btns = QHBoxLayout()
        btns.setSpacing(15)
        self.btn_pack = PrimaryPushButton("开始合成 super.img")
        self.btn_pack.clicked.connect(self._start_pack)
        btns.addWidget(self.btn_pack)
        self.btn_abort = PushButton("中止")
        self.btn_abort.clicked.connect(self._abort)
        self.btn_abort.setEnabled(False)
        btns.addWidget(self.btn_abort)
        self.btn_flash = PushButton("刷写 super 到设备…")
        self.btn_flash.setObjectName("danger")
        self.btn_flash.clicked.connect(self._flash_super)
        self.btn_flash.setEnabled(False)
        btns.addWidget(self.btn_flash)
        btns.addStretch(1)
        g.addLayout(btns)

        self.lbl_status = BodyLabel("就绪。")
        self.lbl_status.setWordWrap(True)
        g.addWidget(self.lbl_status, 1)
        v.addWidget(gout)

    # ---------------- 浏览
    def _browse_pkg(self):
        cur = self.in_pkg.text().strip() or config.WORK
        _ok, d = theme.file_dialog(self, "选择固件包目录", cur, mode="dir")
        if d:
            self.in_pkg.setText(d)
            self._detect()

    def _browse_ota(self):
        cur = self.in_ota.text().strip() or config.WORK
        _ok, d = theme.file_dialog(self, "选择 FULL_OTA 目录", cur, mode="dir")
        if d:
            self.in_ota.setText(d)

    def _browse_out(self, lineedit, title):
        cur = lineedit.text().strip() or config.WORK
        _ok, f = theme.file_dialog(self, title, cur, mode="open",
                                   name_filter="镜像 (*.img *.bin);;All (*)")
        if f:
            lineedit.setText(f)

    # ---------------- 解析 super_def
    def _find_super_def(self, pkg):
        """在固件包 META/ 下找 super_def.*.json，返回 (nv_id, 路径) 或 (None, None)。"""
        meta = os.path.join(pkg, "META")
        if not os.path.isdir(meta):
            return None, None
        cands = sorted(f for f in os.listdir(meta)
                       if f.startswith("super_def.") and f.endswith(".json"))
        if not cands:
            return None, None
        # 多个 nv_id 时取字典序最后一个（通常只有一个）
        pick = cands[-1]
        nv = pick[len("super_def."):-len(".json")]
        return nv, os.path.join(meta, pick)

    def _detect(self):
        pkg = self.in_pkg.text().strip()
        if not pkg or not os.path.isdir(pkg):
            notify_warning(self, "提示", "请先选择有效的固件包目录。")
            return
        nv, defpath = self._find_super_def(pkg)
        if not defpath:
            self.lbl_detect.setText("未找到 META/super_def.*.json——该包不含 super 合成元数据。")
            notify_warning(self, "提示", "未找到 super_def.json，无法合成 super。")
            return
        try:
            with open(defpath, "r", encoding="utf-8") as f:
                sd = json.load(f)
        except Exception as e:
            notify_error(self, "解析失败", "读取 super_def 出错：%s" % e)
            return
        self._def_info = sd
        dev = sd.get("super_device", {})
        parts = sd.get("partitions", [])
        a_cnt = sum(1 for p in parts if p.get("group_name", "").endswith("_a"))
        self.lbl_detect.setText(
            "✓ super_def.%s.json | super %.2f GB | %d 逻辑分区（_a:%d / _b:%d）| "
            "Virtual A/B 布局，B 槽留空由首启填充"
            % (nv, int(dev.get("total_size", 0)) / 1024 ** 3,
               len(parts), a_cnt, len(parts) - a_cnt))

        # 填表
        self.table.setRowCount(0)
        for p in parts:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(p.get("name", "")))
            self.table.setItem(row, 1, QTableWidgetItem(p.get("group_name", "")))
            self.table.setItem(row, 2, QTableWidgetItem(_hsize(int(p.get("size", 0)))))
            path = p.get("path") or "（B 槽留空）"
            self.table.setItem(row, 3, QTableWidgetItem(path))

        # 输出路径由工具固定，按当前模式推算显示（与 _build_args 保持一致）
        out = self._expected_out(pkg)
        self.in_out.setText(out)
        self._adopt_existing_super(out)
        notify_success(self, "已解析",
                       "super_def 就绪，共 %d 个逻辑分区。" % len(parts))

    def _adopt_existing_super(self, out=None):
        """若预期输出路径已存在 super.img，则认作可用镜像并点亮刷写按钮。

        覆盖两种情形：本页之前合成过；或用户把别处合成的 super.img 放到了预期位置。
        不存在则清空 _super_img、置灰刷写按钮。
        """
        out = out or self._expected_out()
        if out and os.path.isfile(out):
            self._super_img = out
            size = _hsize(os.path.getsize(out))
            self.lbl_status.setText("✓ 检测到已有 super.img（%s）：\n%s" % (size, out))
        else:
            self._super_img = ""
            if not self._busy:
                self.lbl_status.setText("就绪。")
        self._update_flash_btn()

    def _update_flash_btn(self):
        """按「有可用 super.img + 设备可写 + 不在合成中」统一刷新刷写按钮。

        三处（_adopt_existing_super / _set_busy / set_enabled）共用，避免各自维护
        一套判断、出现引用不存在的状态的错误。
        """
        has_img = bool(self._super_img and os.path.isfile(self._super_img))
        can_write = "write" in self._allowed
        self.btn_flash.setEnabled(has_img and can_write and not self._busy)

    # ---------------- 合成
    def _expected_out(self, pkg=None):
        """推算 super.img 输出路径（工具 v1.0.1 不支持 --output，位置固定）。

        domestic 模式 → <固件包>/IMAGES/super.img
        fullota 模式  → <FULL_OTA>/super.img
        """
        if self.rb_full.isChecked():
            ota = self.in_ota.text().strip()
            return os.path.join(ota, "super.img") if ota else ""
        pkg = pkg or self.in_pkg.text().strip()
        return os.path.join(pkg, "IMAGES", "super.img")

    def _build_args(self):
        """构造 oplus_super_packer 命令行参数，并推算输出 super.img 路径。
        """
        pkg = self.in_pkg.text().strip()
        args = ["--path", pkg]
        out = self._expected_out(pkg)
        if self.rb_full.isChecked():
            ota = self.in_ota.text().strip()
            if not ota or not os.path.isdir(ota):
                notify_warning(self, "提示", "fullota 模式需填写有效的 FULL_OTA 目录。")
                return None
            args += ["--fullota", ota]
        if not self.chk_vab.isChecked():
            args.append("--no-vab")
        args += ["--mslots", self.cmb_mslots.currentText()]
        if self.chk_sparse.isChecked():
            args.append("--sparse")
        if self.chk_abab.isChecked():
            args.append("--abab")
        pre = self.in_preload.text().strip()
        if pre:
            args += ["--preload", pre]
        com = self.in_company.text().strip()
        if com:
            args += ["--company", com]
        return args, out

    def _start_pack(self):
        if self._worker is not None:
            notify_warning(self, "提示", "已有合成任务在运行。")
            return
        if not os.path.isfile(SUPER_PACKER_PY):
            notify_error(self, "缺少工具",
                         "未找到 oplus_super_packer：\n%s\n"
                         "请确认该目录与 MTKFlasher 同级。" % SUPER_PACKER_PY)
            return
        pkg = self.in_pkg.text().strip()
        if not pkg or not os.path.isdir(pkg):
            notify_warning(self, "提示", "请先选择有效的固件包目录。")
            return
        nv, defpath = self._find_super_def(pkg)
        if not defpath:
            notify_warning(self, "提示", "固件包里没有 super_def.json，无法合成。")
            return
        built = self._build_args()
        if not built:
            return
        args, out = built
        self._super_img = out

        # 二次确认：合成耗时长、占磁盘
        if not confirm(self, "开始合成 super.img",
                       "固件包：%s\n输出：%s\n\n"
                       "合成需展开多个 GB 级 sparse 镜像，耗时较长且占用临时磁盘空间。\n"
                       "确定开始？" % (pkg, out)):
            return

        self.main.append_log("[super] %s %s\n"
                             % (config.PYTHON_EXE, " ".join(_q(a) for a in args)))
        self._set_busy(True)
        self.lbl_status.setText("正在合成…（详见运行日志）")
        self._worker = SuperPackerWorker(args, cwd=pkg)
        self._worker.line.connect(self._on_line)
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_line(self, text):
        self.main.append_log(text if text.endswith("\n") else text + "\n")

    def _on_done(self, rc, _out, timed_out):
        self._set_busy(False)
        self._worker = None
        if rc == 0:
            self.lbl_status.setText("✓ super.img 合成完成：%s" % self._super_img)
            notify_success(self, "合成完成", "super.img 已生成：%s" % self._super_img)
            # 刷写按钮由 _set_busy(False)→_update_flash_btn() 统一决定：
            # 文件已生成 + 设备可写 才点亮（这里不再单独 setEnabled(True)）。
            if not os.path.isfile(self._super_img):
                self.lbl_status.setText(
                    "合成流程结束，但未在预期位置找到 super.img：%s" % self._super_img)
        else:
            self.lbl_status.setText(
                "合成失败（%s）。详见运行日志。" % ("超时" if timed_out else "退出码 %d" % rc))
            notify_error(self, "合成失败", "退出码 %d，详见运行日志。" % rc)

    def _abort(self):
        if self._worker is not None:
            self._worker.stop()
            self.lbl_status.setText("正在中止…")

    def _set_busy(self, busy):
        self._busy = busy
        self.btn_pack.setEnabled(not busy)
        self.btn_abort.setEnabled(busy)
        self._update_flash_btn()

    def set_enabled(self, allowed):
        """连接状态变化时由主窗口统一调用。

        合成 super 是纯本地操作，不依赖设备连接——始终可点。仅「刷写 super」需要
        设备在线（write 权限）且已有可用 super.img，故只 gate 刷写按钮。
        """
        self._allowed = allowed
        self._update_flash_btn()

    # ---------------- 刷写
    def _flash_super(self):
        img = self._super_img
        if not img or not os.path.isfile(img):
            notify_warning(self, "提示", "请先合成 super.img。")
            return
        if not self.main.device_meta.get("sector_size"):
            notify_warning(self, "提示", "请先连接设备并读取分区表。")
            return
        # super 是关键大分区，刷错=开不了机，强制二次确认
        if not confirm(self, "危险：刷写 super 分区",
                       "将把以下镜像写入设备 super 分区（%s）：\n%s\n\n"
                       "super 含全部动态分区（system/vendor/odm/my_* 等），刷错或写入不匹配"
                       "的镜像会导致设备无法启动，且不可撤销。\n\n确定继续？"
                       % (_hsize(os.path.getsize(img)), img)):
            return
        self.main.run_command(["w", "super", img], kind="write",
                              label="刷写 super")


def _q(s):
    """给日志里带空格的参数加引号（仅展示用）。"""
    s = str(s)
    return '"%s"' % s if (" " in s) else s
