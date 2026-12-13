# -*- coding: utf-8 -*-
"""备份 / 恢复页：关键分区 + GPT 备份，恢复前严格校验。

备份：勾选分区（默认关键+引导）→ 读 GPT(pgpt/sgpt) + 读分区 → manifest.json
      （含每分区 SHA256）+ gpt/（pgpt.bin/sgpt.bin/gpt.json）。
恢复：选备份目录 → 校验 manifest / SHA256 / 扇区 / 容量 / GUID，
      任一不符直接拒绝；通过后确认再按分区名刷回。
"""
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView,
    QTableWidgetItem, QVBoxLayout, QWidget,
)
from ..fluent import (
    PushButton, PrimaryPushButton, LineEdit, CheckBox, TableWidget,
    confirm, notify_warning, notify_error, notify_success, Card,
    BodyLabel, HintCard, ToolTipFilter, ToolTipPosition,
)

from .. import backup, config, theme


def _hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%.0f %s" if u == "B" else "%.2f %s") % (n, u)
        n /= 1024
    return "%.2f GB" % n


GROUP_LABEL = {
    "critical": "关键", "boot": "引导", "system": "系统", "modem": "调制解调器",
    "userdata": "用户数据", "gpt": "分区表", "other": "其他",
}

# 分类快选的悬浮说明：点明"固件包不发/丢了不可再生"，避免误以为可从官方固件找回。
CATEGORY_TIP = {
    "baseband": "基带/射频校准：nvram·nvdata·nvcfg·md_sec·connsys 校准。\n"
                "固件包永不发，丢=无信号/IMEI/MAC 变。",
    "bootchain": "引导链（A+B 槽）：preloader·lk·boot·init_boot·vendor_boot·\n"
                 "dtbo·tee·gz·vbmeta，外加引导相关小结构分区 misc·para·vb·\n"
                 "flashinfo。刷错可能开不了机，救砖必备。",
    "onecode": "一机一码：OPPO/MTK 出厂逐台写入，固件包永不发、丢了不可再生。\n"
               "含 oplusreserve 防回滚计数、seccfg/sec1/ocdt/otp/persist 等。",
}


class BackupPage(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self._rows = []          # [{name, size, group, start_lba}]
        self._manifest = None
        self._backup_dir = ""
        self._populating = False  # 填充表格时屏蔽 itemChanged，避免误触发计数
        self._build()

    # ---------------- UI
    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)   # 卡片间距 16px

        # 页面说明（持久 HintCard，替代散落 QLabel）
        v.addWidget(HintCard(
            "备份关键分区（默认勾选关键+引导）和 GPT，生成 manifest.json"
            "（含每分区 SHA256）。恢复前会校验 manifest / SHA256 / 扇区 / 容量 /"
            " GUID，任一不符直接拒绝。", level="info"))

        # ---- 分区选择
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.btn_refresh = PushButton("从分区表刷新列表")
        self.btn_refresh.clicked.connect(self.refresh)
        bar.addWidget(self.btn_refresh)
        self.btn_sel_crit = PushButton("选基带+引导链+一机一码")
        self.btn_sel_crit.clicked.connect(self._select_critical)
        bar.addWidget(self.btn_sel_crit)
        self.btn_sel_all = PushButton("全选")
        self.btn_sel_all.clicked.connect(lambda: self._set_all_checked(True))
        bar.addWidget(self.btn_sel_all)
        bar.addStretch(1)
        v.addLayout(bar)

        # ---- 分类快选（语义勾选，横切分组）：勾上=把该类分区全选中，取消=全不选。
        # 与上面的 group 口径不同：一个分区可属多个分类（nvram 既基带又一机一码）。
        catbar = QHBoxLayout()
        catbar.setSpacing(15)
        catbar.addWidget(BodyLabel("分类快选："))
        self._cat_boxes = {}
        for key in ("baseband", "bootchain", "onecode"):
            cb = CheckBox(backup.CATEGORY_LABEL[key])
            tip = CATEGORY_TIP[key]
            cb.setToolTip(tip)
            # Fluent 原生 tooltip 渲染器（暗色下配色正确）
            cb.installEventFilter(
                ToolTipFilter(cb, showDelay=300, position=ToolTipPosition.TOP))
            cb.stateChanged.connect(lambda _s, k=key: self._on_category(k))
            self._cat_boxes[key] = cb
            catbar.addWidget(cb)
        catbar.addStretch(1)
        v.addLayout(catbar)

        self.table = TableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["", "分区", "分组", "大小"])
        self.table.setBorderVisible(False)
        self.table.setBorderRadius(0)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # 勾选框列：Windows 复选框指示器更宽，30px 会裁掉"对号"，放宽到 36px
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(2, 110)
        self.table.setColumnWidth(3, 90)
        # "分区"列自动拉伸填满表格宽度，避免右侧留大片空白
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.Stretch)
        # 表格加高：一屏能看到更多分区（97 个时不必在表格内频繁滚动）
        self.table.setMinimumHeight(360)
        v.addWidget(self.table, 1)
        self.table.itemChanged.connect(self._on_item_changed)

        # ---- 备份
        gb = Card("备份")
        bl = QHBoxLayout()
        bl.setSpacing(15)
        gb.body.addLayout(bl)
        bl.setContentsMargins(0, 0, 0, 0)
        self.btn_backup = PrimaryPushButton("备份所选分区 + GPT")
        self.btn_backup.clicked.connect(self._start_backup)
        bl.addWidget(self.btn_backup)
        self.lbl_backup = BodyLabel("先连接设备并读取分区表")
        self.lbl_backup.setWordWrap(True)
        bl.addWidget(self.lbl_backup, 1)
        # 显式 preloader 引导区备份：preloader 不在 GPT user 区（在独立 boot 硬件区
        # boot1/boot2），上面按分区名备份会漏掉它。勾选后额外裸读两个槽的引导区，
        # 救砖时才有 preloader 可刷。默认勾选——宁多备不错漏。
        self.chk_preloader = CheckBox("同时备份 preloader 引导区（boot1/boot2）")
        self.chk_preloader.setChecked(True)
        self.chk_preloader.setToolTip(
            "preloader 不在 GPT 分区表里，按名备份会漏。勾选后额外裸读 A/B 两个槽的\n"
            "引导区（各 5MB）。恢复时需写当前激活槽，请配合分区表页的激活槽检测使用。")
        bl.addWidget(self.chk_preloader)
        v.addWidget(gb)

        # ---- 恢复
        gr = Card("恢复")
        rl = QHBoxLayout()
        rl.setSpacing(15)
        gr.body.addLayout(rl)
        rl.setContentsMargins(0, 0, 0, 0)
        self.btn_restore = PushButton("从备份目录恢复…")
        self.btn_restore.setObjectName("danger")
        self.btn_restore.clicked.connect(self._restore)
        rl.addWidget(self.btn_restore)
        self.lbl_restore = BodyLabel("选择备份目录，校验通过后才会刷写")
        self.lbl_restore.setWordWrap(True)
        rl.addWidget(self.lbl_restore, 1)
        # GPT 恢复开关（复选框，默认勾选）。按名 w 需 GPT 可读才能定位分区：
        # 勾选 = 跳过恢复 GPT，直接按名刷分区（GPT 正常时用）。
        # 不勾 = 先用备份的 gpt/primary.bin 裸写恢复完整 GPT，再按名刷（GPT 损坏 /
        # 被格到只剩少数分区时用）。默认值在选完备份目录后按设备分区数自动回填，
        # 用户可手动覆盖——自动对比判不出所有部分损坏，复选框让用户兜底。
        self.chk_rewrite_gpt = CheckBox("跳过恢复 GPT（GPT 正常时勾选）")
        v.addWidget(self.chk_rewrite_gpt)
        # 用 Fluent 原生 ToolTipFilter（自带正确配色），不用 setToolTip（暗色下会
        # 渲染成黑底浅字）。
        self.chk_rewrite_gpt.setToolTip(
            "勾选：跳过恢复 GPT，直接按分区名刷（GPT 正常时用）。\n"
            "取消勾选：先用备份的 gpt/primary.bin 恢复完整 GPT，再按名刷\n"
            "（GPT 损坏 / 被格到只剩少数分区时用）。")
        # Fluent 原生 tooltip 渲染器：比 setToolTip 默认样式好看、配色正确（暗色
        # 下不会黑底浅字）。ToolTipFilter 是事件过滤器，须 installEventFilter()
        # 装到控件上；tooltip 文本仍由上面的 setToolTip 提供。
        self.chk_rewrite_gpt.installEventFilter(
            ToolTipFilter(self.chk_rewrite_gpt, showDelay=300,
                          position=ToolTipPosition.TOP))
        v.addWidget(gr)

        self.lbl_status = BodyLabel("")
        self.lbl_status.setWordWrap(True)
        v.addWidget(self.lbl_status)

    # ---------------- 分区列表
    def refresh(self):
        """从分区表页已解析的 GPT 填充分区列表。"""
        meta = getattr(self.main.tab_part, "meta", {}) or {}
        sector = int(self.main.device_meta.get("sector_size") or 0)
        self.table.setRowCount(0)
        self._rows = []
        self._populating = True   # 填充期间屏蔽 itemChanged，避免逐项触发计数
        for name in sorted(meta):
            m = meta[name]
            off = int(m.get("offset") or 0)
            size = int(m.get("size") or 0)
            start_lba = (off // sector) if sector else 0
            group = backup.group_of(name)
            row = self.table.rowCount()
            self.table.insertRow(row)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Checked if backup.is_recommended(name)
                              else Qt.Unchecked)
            self.table.setItem(row, 0, chk)
            self.table.setItem(row, 1, QTableWidgetItem(name))
            self.table.setItem(row, 2, QTableWidgetItem(
                GROUP_LABEL.get(group, group)))
            self.table.setItem(row, 3, QTableWidgetItem(_hsize(size)))
            self._rows.append({"name": name, "size": size, "group": group,
                               "start_lba": start_lba})
        self._populating = False
        self._update_count()

    def _update_count(self):
        """刷新备份按钮旁的计数文案：已选 X / 共 Y（避免误以为全备份）。"""
        total = len(self._rows)
        sel = len(self._selected())
        if not total:
            self.lbl_backup.setText("先连接设备并读取分区表")
        else:
            self.lbl_backup.setText("已选 %d / 共 %d 个分区" % (sel, total))

    def _on_item_changed(self, item):
        """勾选框变化时更新计数（填充期间 _populating 屏蔽）。"""
        if self._populating:
            return
        if item.column() == 0:
            self._update_count()

    def _set_all_checked(self, on):
        """全选/全不选。

        全选时默认排除 userdata 类分区（userdata/cache/metadata）——它们动辄数 GB、
        属用户数据，备份价值低且拖慢全量备份，需用户单独手动勾选。仍可手动勾。
        """
        self._populating = True
        for r, row in enumerate(self._rows):
            if on and backup.is_factory_reset(row["name"]):
                continue   # 全选跳过 userdata 类
            self.table.item(r, 0).setCheckState(
                Qt.Checked if on else Qt.Unchecked)
        self._populating = False
        self._update_count()

    def _select_critical(self):
        """选基带+引导链+一机一码（推荐集）：三个语义分类并集 + 结构分区。"""
        self._populating = True
        for r, row in enumerate(self._rows):
            on = backup.is_recommended(row["name"])
            self.table.item(r, 0).setCheckState(
                Qt.Checked if on else Qt.Unchecked)
        self._populating = False
        self._update_count()

    def _on_category(self, key):
        """分类快选复选框变化：勾上=选中该类所有分区，取消=取消该类。

        横切语义：一个分区可属多个分类。取消某分类只取消"仅属于该分类"的分区，
        仍属其它已勾选分类的分区保持选中（避免连锁取消）。
        """
        on = self._cat_boxes[key].isChecked()
        self._populating = True
        for r, row in enumerate(self._rows):
            if not backup.in_category(row["name"], key):
                continue
            if on:
                self.table.item(r, 0).setCheckState(Qt.Checked)
            else:
                # 仍属其它已勾选分类 -> 保留勾选
                others = backup.category_names(row["name"]) - {key}
                still = any(self._cat_boxes[c].isChecked() for c in others)
                if not still:
                    self.table.item(r, 0).setCheckState(Qt.Unchecked)
        self._populating = False
        self._update_count()

    def _selected(self):
        out = []
        for r, row in enumerate(self._rows):
            if self.table.item(r, 0).checkState() == Qt.Checked:
                out.append(row)
        return out

    # ---------------- 备份
    def _start_backup(self):
        sel = self._selected()
        if not sel:
            notify_warning(self, "提示", "请先勾选要备份的分区。")
            return
        if not self.main.device_meta.get("sector_size"):
            notify_warning(self, "提示",
                                "请先连接设备并读取分区表（需要扇区大小）。")
            return
        _ok, base = theme.file_dialog(
            self, "选择备份保存目录", config.WORK, mode="dir")
        if not base:
            return
        import time
        out = os.path.join(base, "Backup_" + time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(os.path.join(out, "gpt"), exist_ok=True)

        # 先按原始地址读主 GPT，再逐个读所选分区。
        # 关键：pgpt/sgpt 不是分区表里的真实分区名，mtkclient 的 `r pgpt` 会
        # "Couldn't detect partition" 失败；必须用 `ro`（按偏移裸读），与
        # 备份 GPT 不从设备读：部分 UFS 的备份 GPT 落在 DA 可寻址范围之外，
        # `ro` 会报 "base address is larger than partition max size"（实测）。
        # 改为读完后在本地由主 GPT 重建（见 _backup_done）。
        dm = self.main.device_meta
        ss = int(dm.get("sector_size") or 0)
        read_len = max(0x10000, 128 * 128 + 4 * ss)
        read_len = (read_len // ss) * ss if ss else read_len
        steps = [
            (["ro", "0x0", hex(read_len),
              os.path.join(out, "gpt", "primary.bin")], "主 GPT"),
        ]
        for row in sel:
            steps.append((
                ["r", row["name"],
                 os.path.join(out, backup.safe_filename(row["name"]))],
                row["name"]))
        # 显式 preloader 引导区备份：preloader 在独立 boot 硬件区（非 GPT user 区），
        # `r preloader_a` 按名查 user 区 GPT 会失败，必须 `ro` 按偏移 + --parttype
        # 裸读 boot1(A 槽)/boot2(B 槽)。两个槽都读，恢复时再按激活槽选一个刷。
        self._backup_pre = bool(self.chk_preloader.isChecked())
        if self._backup_pre:
            pre_len = hex(backup.PRELOADER_REGION_SIZE)
            for boot in ("boot1", "boot2"):
                fn = backup.PRELOADER_RAW_PREFIX + boot + ".bin"
                steps.append((
                    ["ro", "0x0", pre_len,
                     os.path.join(out, fn), "--parttype", boot],
                    "preloader 引导区 %s" % boot))
        else:
            self._backup_pre = False
        self._backup_out = out
        self._backup_sel = sel
        n_pre = 2 if self._backup_pre else 0
        self.lbl_backup.setText("正在备份 %d 个分区 + GPT%s…"
                                % (len(sel), " + preloader×2" if n_pre else ""))
        self.main.run_sequence(steps, "备份分区", done=self._backup_done,
                               kind="read")

    def _backup_done(self, results):
        out = self._backup_out
        sel = self._backup_sel
        if not results or any(rc != 0 for rc, _ in results):
            self.lbl_backup.setText("备份失败")
            notify_error(self, "备份失败", "至少一项读取失败，请看日志。")
            return
        try:
            # GPT 备份（primary.bin/backup.bin/gpt.json，含双份 SHA256 + disk_guid）
            gpt_dir = os.path.join(out, "gpt")
            primary_path = os.path.join(gpt_dir, "primary.bin")
            backup_path = os.path.join(gpt_dir, "backup.bin")
            # 备份 GPT 未从设备读（部分 UFS 越界读不到），在本地由主 GPT 重建
            total_sectors = int(self.main.device_meta.get("total_sectors") or 0)
            with open(primary_path, "rb") as f:
                bdata = backup.rebuild_sgpt_from_pgpt(f.read(), total_sectors)
            with open(backup_path, "wb") as f:
                f.write(bdata)
            gpt_info = backup.save_gpt_backup(
                gpt_dir,
                primary_path,
                backup_path,
                self.main.device_meta)
            # 分区清单（含每分区 SHA256）
            parts = [{"name": r["name"], "start_lba": r["start_lba"],
                      "size_bytes": os.path.getsize(os.path.join(
                          out, backup.safe_filename(r["name"])))}
                     for r in sel]
            meta = dict(self.main.device_meta)
            meta["disk_guid"] = gpt_info.get("disk_guid", "")
            m = backup.make_manifest(meta, parts, out, gpt={
                "dir": "gpt", "disk_guid": gpt_info.get("disk_guid", "")})
            # preloader 引导区镜像纳入 manifest：每槽一项，parttype 记在 group。
            # 命名 preloader_raw_boot1/boot2，恢复时可识别为「boot 区裸镜像」，
            # 用 wo --parttype 刷当前激活槽（不能按名 w，user 区 GPT 无此分区）。
            if getattr(self, "_backup_pre", False):
                for boot in ("boot1", "boot2"):
                    fn = backup.PRELOADER_RAW_PREFIX + boot + ".bin"
                    p = os.path.join(out, fn)
                    if os.path.isfile(p) and os.path.getsize(p) > 0:
                        m.items.append(backup.BackupItem(
                            name=backup.PRELOADER_RAW_PREFIX + boot,
                            file=fn, size=os.path.getsize(p),
                            sha256=backup.sha256_file(p),
                            group=boot))
                m.notes.append("含 preloader 引导区备份（boot1/boot2），"
                               "恢复时写当前激活槽对应的 boot 区。")
            backup.save_manifest(m, out)
        except Exception as e:
            self.lbl_backup.setText("manifest 生成失败")
            notify_error(self, "备份清单失败", str(e))
            return
        self.lbl_backup.setText("备份完成：%s（%d 个分区）" % (out, len(sel)))
        notify_success(
            self, "备份完成", "目录：\n%s\n\n分区：%d\n含 GPT 备份与 manifest.json"
            % (out, len(sel)))

    # ---------------- 恢复
    def _restore(self):
        _ok, d = theme.file_dialog(
            self, "选择备份目录", config.WORK, mode="dir")
        if not d:
            return
        # 1) 离线校验：manifest 格式 + 文件 SHA256
        try:
            m = backup.load_manifest(d)
        except backup.BackupError as e:
            notify_error(self, "恢复被拒绝", str(e))
            return
        try:
            errs = backup.verify_backup(m, d)
        except Exception as e:
            notify_error(self, "恢复被拒绝", str(e))
            return
        if errs:
            notify_error(self, "恢复被拒绝",
                                 "备份文件校验失败：\n" + "\n".join(errs[:8]))
            return
        self._manifest = m
        self._backup_dir = d

        # 自动回填「跳过恢复 GPT」复选框默认值（勾选=跳过写 GPT；取消=先恢复 GPT）：
        # 对比设备当前分区数与备份要恢复的分区数。设备分区数明显少于备份要恢复的
        # （如被格到只剩几个）=> GPT 可能已损坏 => 不勾，让恢复流程先重写 GPT；
        # 分区数正常或读不到分区信息 => 勾选跳过。用户仍可手动覆盖。
        dev_parts = getattr(self.main.tab_part, "meta", {}) or {}
        dev_cnt = len(dev_parts)
        norm_cnt = len([i for i in m.items if not backup.is_preloader_raw(i.name)])
        if dev_cnt and dev_cnt < norm_cnt:
            self.chk_rewrite_gpt.setChecked(False)   # GPT 可能损坏 -> 先恢复 GPT
            self.append_log("[恢复] 设备当前 %d 个分区 < 备份要恢复的 %d 个，"
                            "已取消「跳过恢复 GPT」（将先重写 GPT）\n"
                            % (dev_cnt, norm_cnt))
        else:
            self.chk_rewrite_gpt.setChecked(True)    # 分区正常/无信息 -> 跳过写 GPT

        # 2) 设备匹配校验：先读当前 GPT 拿 disk_guid，再综合比对
        if not self.main.device_meta.get("sector_size"):
            notify_warning(self, "提示",
                                "请先连接设备并读取分区表（用于扇区/容量/GUID 校验）。")
            return
        self._restore_dir = d
        self.lbl_restore.setText("正在读取当前设备 GPT 以校验 GUID…")
        tmp = os.path.join(config.WORK, "gpt")
        os.makedirs(tmp, exist_ok=True)
        # 用 `ro` 按地址读主 GPT（pgpt 不是分区名，`r pgpt` 会失败）
        dm = self.main.device_meta
        ss = int(dm.get("sector_size") or 0)
        disk_size = int(dm.get("disk_size") or 0)
        read_len = max(0x10000, 128 * 128 + 4 * ss)
        read_len = min(disk_size, read_len) if disk_size else read_len
        read_len = (read_len // ss) * ss if ss else read_len
        self.main.run_command(
            ["ro", "0x0", hex(read_len), os.path.join(tmp, "primary.bin")],
            kind="read", label="读取当前 GPT",
            cb=lambda rc, to: self._restore_gpt_read(rc))

    def _restore_gpt_read(self, rc):
        """读到当前 GPT 后做目标匹配；不匹配直接拒绝，匹配则确认后刷写。"""
        d = self._restore_dir
        m = self._manifest
        cur_guid = ""
        cur_pgpt = os.path.join(config.WORK, "gpt", "primary.bin")
        if rc == 0 and os.path.isfile(cur_pgpt):
            cur_guid = backup.disk_guid_from_pgpt(cur_pgpt)
        target = dict(self.main.device_meta)
        target["disk_guid"] = cur_guid
        try:
            errs = backup.match_target(m, target)
        except Exception as e:
            notify_error(self, "恢复被拒绝", str(e))
            return
        if errs:
            self.lbl_restore.setText("恢复被拒绝：与当前设备不匹配")
            notify_error(
                self, "恢复被拒绝",
                "备份与当前设备不匹配，已拒绝恢复：\n" + "\n".join(errs))
            return

        # 校验通过，确认后按分区名刷回（GPT 可读）
        # preloader 引导区项（preloader_raw_boot1/boot2）不能按名 w（user 区 GPT
        # 无此分区），必须写当前激活槽对应的 boot 区。为安全起见不并入自动序列，
        # 单独提示用户走分区表页的「写入 preloader 到激活槽」人工确认后刷。
        norm = [i for i in m.items if not backup.is_preloader_raw(i.name)]
        pre = [i for i in m.items if backup.is_preloader_raw(i.name)]
        names = [i.name for i in norm]

        # GPT 恢复开关（复选框，默认勾选）：按名 w 需要先能读到 GPT。
        # 勾选「跳过恢复 GPT」= 不写 GPT，直接按名刷分区（GPT 正常时用，省一步）。
        # 取消勾选 = 先用备份的 gpt/primary.bin 裸写恢复完整 GPT，再按名刷
        # （GPT 损坏 / 被格到只剩少数分区时用）。mtkclient 每次 w<名> 都会重读设备
        # GPT，故裸写后紧随的按名刷即可生效。
        gpt_steps = []
        if not self.chk_rewrite_gpt.isChecked():
            bak_primary = os.path.join(d, "gpt", "primary.bin")
            if os.path.isfile(bak_primary) and backup.gpt_has_entries(bak_primary):
                gpt_steps = [(["wo", "0x0", hex(os.path.getsize(bak_primary)),
                               bak_primary], "恢复 GPT（先重写分区表）")]
                self.main.append_log(
                    "[恢复] 先用备份的 primary.bin 裸写恢复完整 GPT，再按名刷分区\n")
            else:
                notify_error(self, "无法恢复",
                             "取消了「跳过恢复 GPT」，但备份目录缺少可用的 "
                             "gpt/primary.bin。\n请改用「GPT 重建」页从 scatter "
                             "生成并刷写 GPT，或勾选该选项跳过。")
                return

            # 自动补写 SGPT（备份 GPT，盘尾）：和 primary 一起备份了，恢复时也写回，
            # 让 GPT 主/备双份完整。位置 = 盘尾往前 backup_length 字节、向下对齐扇区。
            # 注意：部分 UFS 的盘尾落在 DA 可寻址范围之外，`wo` 会报 "base address is
            # larger than partition max size" —— 这步做成非致命，失败只记日志警告，
            # 不中断恢复（primary 才是启动关键，backup 只是冗余）。
            bak_backup = os.path.join(d, "gpt", "backup.bin")
            ss = int(self.main.device_meta.get("sector_size") or 0)
            total_sec = int(self.main.device_meta.get("total_sectors") or 0)
            if os.path.isfile(bak_backup) and ss and total_sec:
                blen = os.path.getsize(bak_backup)
                backup_off = (total_sec - (blen + ss - 1) // ss) * ss
                if backup_off > 0:
                    # 第三个元素 True = best_effort：序列引擎（main._on_seq_step_done）
                    # 只在 len(step)>2 时把该步当"尽力而为"，失败仅记录、不中止后续
                    # 分区恢复。SGPT 是盘尾冗余副本，部分 UFS 盘尾落在 DA 可寻址范围
                    # 之外、wo 必然报 "base address is larger than partition max size"，
                    # 若不标 best_effort 会硬中止整个恢复，把设备留在"GPT 已写、分区
                    # 未刷"的中间态。primary 才是启动关键，backup 失败不应中断。
                    gpt_steps.append(
                        (["wo", hex(backup_off), hex(blen), bak_backup],
                         "恢复 SGPT（备份 GPT，盘尾）", True))
                    self.main.append_log(
                        "[恢复] 将写回 SGPT（备份 GPT）到盘尾偏移 0x%x；"
                        "部分 UFS 盘尾越界会失败，失败不影响启动、不中断恢复\n"
                        % backup_off)

        if not self._confirm_restore(m, names + [i.name for i in pre]):
            self.lbl_restore.setText("已取消恢复")
            return
        steps = gpt_steps + [(["w", i.name, os.path.join(d, i.file)], i.name)
                             for i in norm]
        self.lbl_restore.setText("正在恢复 %d 个分区…" % len(steps))
        self.main.run_sequence(steps, "恢复备份", done=self._restore_done,
                               kind="write")
        if pre:
            boots = ", ".join(backup.preloader_raw_boot(i.name) for i in pre)
            self.main.append_log(
                "[恢复] 备份含 preloader 引导区（%s），未自动刷写。\n"
                "[恢复] 请先在分区表页「检测当前槽」，再用「写入 preloader 到激活槽」\n"
                "[恢复] 选择备份目录里的 %s 手动刷到激活槽（写错槽会变砖）。\n"
                % (boots, pre[0].file))

    def _restore_done(self, results):
        ok = sum(1 for rc, _ in results if rc == 0)
        self.lbl_restore.setText("恢复结束：%d/%d 步成功" % (ok, len(results)))
        self.main.append_log("[恢复] 结束：%d/%d 步成功\n"
                             % (ok, len(results)))

    def _confirm_restore(self, m, names):
        return confirm(self, "确认恢复",
                       "校验全部通过，将恢复 %d 个分区：\n%s…\n\n"
                       "该操作会覆盖设备上的分区数据，不可撤销。\n确定继续？"
                       % (len(names), "、".join(names[:8])),
                       yes="确认恢复", cancel="取消")

    def set_enabled(self, allowed):
        ok = "read" in allowed and "write" in allowed
        for b in (self.btn_refresh, self.btn_backup, self.btn_restore,
                  self.btn_sel_crit, self.btn_sel_all):
            b.setEnabled(ok)
