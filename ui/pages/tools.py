# -*- coding: utf-8 -*-
"""常用操作页：reset / meta / 读取信息 等高频动作，一键直达。

每个动作对应一条 mtk.py 子命令，复用 main.run_command 起子进程。
危险/不可逆操作（如 crash）做二次确认。
"""
import os

from PySide6.QtWidgets import (
    QGridLayout, QHBoxLayout, QFileDialog,
    QVBoxLayout, QWidget,
)
from ..fluent import (PushButton, confirm, Card, BodyLabel, HintCard,
                      notify_success, notify_error, notify_warning)

from .. import theme


# 动作定义：(标题, mtk.py 子命令, 说明, 是否危险)
ACTIONS = [
    ("读取 Target Config", ["gettargetconfig"], "读取 SBC / DAA / SLA 等安全配置", False),
    ("读取设备日志", ["logs"], "获取设备侧日志输出", False),
    ("读取 Crypto Footer", ["footer"], "读取 flash 加密 footer 信息", False),
    ("Dump BootROM", ["dumpbrom"], "尝试转存 BootROM（部分机型支持）", False),
    ("Dump Preloader", ["dumppreloader"], "尝试转存 Preloader", False),
    ("Crash Preloader", ["crash"], "强制让 preloader 崩溃以进入 BROM（高级调试用）", True),
]


# 重启目标：(标题, mtk.py 子命令, 说明)。
# 全部由 mtkclient 经 DA/BROM 设置设备重启后的目标模式，不依赖 adb / fastboot 二进制，
# 故不破坏本工具"纯 mtkclient 深刷"的定位。`meta <metamode>` 需要显式模式参数
# （mtkclient 对空模式会直接报错 "You need to give a metamode as argument"）。
REBOOTS = [
    ("系统重启", ["reset"], "正常重启设备，退出刷机 / BROM 模式"),
    ("Bootloader / Fastboot", ["reset", "FASTBOOT"],
     "通过 DA 下发 SET-BOOT-MODE=FASTBOOT 后重启进 Bootloader（Fastboot），无需 fastboot 工具"),
    ("工厂模式 Factory", ["meta", "FACTFACT"], "重启到工厂测试模式（FACTFACT）"),
    ("工厂模式 M", ["meta", "FACTORYM"], "重启到工厂模式（FACTORYM）"),
    ("Meta 模式", ["reset", "META"], "通过 DA 重启到 Meta 工程模式（META）"),
    ("高级 Meta 模式", ["meta", "ADVEMETA"], "重启到高级 Meta 工程模式（ADVEMETA）"),
    ("AT+NBOOT 模式", ["meta", "AT+NBOOT"], "重启到 AT+NBOOT 模式（基带 / Modem 调试用）"),
    ("Meta 模式（看门狗）", ["meta2"], "通过看门狗复位进入 Meta 模式（部分机型适用）"),
]


class ToolsPage(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self._buttons = []
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)   # 卡片间距 16px

        # 页面说明（持久 HintCard，替代散落 QLabel）
        v.addWidget(HintCard(
            "以下动作直接调用 mtkclient 对设备执行，点击后日志区会显示完整输出。"
            "危险操作（如 Crash Preloader）会先二次确认。"
            "「Vbmeta 修补」会改动 verified boot 校验，关校验后允许启动未签名镜像，属安全敏感操作。",
            level="info"))

        # 动作列表：每行一组 [按钮 | 描述]，单组占满行宽，避免窄宽度下重叠
        panel = Card("常用操作")
        grid = QGridLayout()
        panel.body.addLayout(grid)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(15)
        grid.setVerticalSpacing(12)

        for i, (title_txt, args, desc, danger) in enumerate(ACTIONS):
            btn = PushButton(title_txt)
            btn.setObjectName("danger" if danger else "")
            btn.clicked.connect(lambda _=False, a=args, t=title_txt, d=danger:
                                self._run(a, t, d))
            grid.addWidget(btn, i, 0)
            self._buttons.append(btn)

            desc_lbl = BodyLabel(desc)
            desc_lbl.setWordWrap(True)
            grid.addWidget(desc_lbl, i, 1)

        # 描述列可伸展，按钮列固定其内容宽
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        v.addWidget(panel)

        # 重启目标已独立到左侧「高级重启」导航页（AdvancedRebootPage）

        # ---- Vbmeta 修补：转发 mtkclient `da vbmeta <mode>`，改 vbmeta 头部 0x78 的 flags
        vpanel = Card("Vbmeta 修补")
        vgrid = QGridLayout()
        vpanel.body.addLayout(vgrid)
        vgrid.setContentsMargins(0, 0, 0, 0)
        vgrid.setHorizontalSpacing(15)
        vgrid.setVerticalSpacing(12)

        v.addWidget(vpanel)
        # (mode, 标题, 说明)。mode 即 Android verified boot flags：0=全开、1=关 verity、
        # 2=关 verification、3=两者都关。关校验后系统允许启动未签名/改动过的镜像。
        VBMODES = [
            (0, "Locked（恢复校验）", "恢复 dm-verity 与启动校验（默认安全态）"),
            (1, "Disable Verity", "仅关闭 dm-verity（挂载校验）"),
            (2, "Disable Verification", "仅关闭启动校验（允许未签名镜像）"),
            (3, "Disable Verity + Verification", "两者都关（刷改动镜像/救砖常用）"),
        ]
        for i, (mode, title_txt, desc) in enumerate(VBMODES):
            btn = PushButton(title_txt)
            btn.setObjectName("danger" if mode else "")
            btn.clicked.connect(lambda _=False, m=mode, t=title_txt:
                                self._vbmeta(m, t))
            vgrid.addWidget(btn, i, 0)
            self._buttons.append(btn)

            desc_lbl = BodyLabel(desc)
            desc_lbl.setWordWrap(True)
            vgrid.addWidget(desc_lbl, i, 1)
        vgrid.setColumnStretch(0, 0)
        vgrid.setColumnStretch(1, 1)

        v.addStretch(1)

    def _run(self, args, title, danger):
        if danger:
            if not self._confirm("确认执行：%s" % title,
                                 "「%s」是高级调试操作，可能使设备进入异常状态。\n"
                                 "确定要执行吗？" % title):
                return
        self.main.run_command(args, kind="connect", label=title)

    def _confirm(self, title, text):
        return confirm(self, title, text, yes="确认执行", cancel="取消")

    def _vbmeta(self, mode, title):
        """vbmeta 修补：转发 `da vbmeta <mode>`，改当前激活槽 vbmeta 头部 0x78 的 flags。

        mode=0 恢复校验；1 关 verity；2 关 verification；3 两者都关。
        关校验后系统允许启动未签名/改动过的镜像，属安全敏感操作，故强确认。
        """
        if not self._confirm(
                "Vbmeta 修补：%s" % title,
                "将修补当前激活槽的 vbmeta 分区（改头部 0x78 的 flags 为 %d）。\n\n"
                "关闭 verity/verification 后，系统将允许启动未经签名校验的镜像；\n"
                "误操作可能导致无法正常启动或破坏 verified boot 保护。\n\n确定继续吗？" % mode):
            return
        self.main.run_command(["da", "vbmeta", str(mode)],
                              kind="write", label="Vbmeta 修补 %d" % mode)

    def set_enabled(self, allowed):
        # 这些操作都要在空闲态发起（操作中禁用，避免并发）
        ok = "reset" in allowed
        for b in self._buttons:
            b.setEnabled(ok)


class AdvancedRebootPage(QWidget):
    """高级重启页：把重启目标从「常用操作」拆出，独立成一个导航页。

    所有目标都经 DA/BROM 设置重启后的模式，不依赖 adb / fastboot 二进制。
    """

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._buttons = []
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            "通过 DA/BROM 设置设备重启后的目标模式，不依赖 adb/fastboot 工具。"
            "重启后请保持 USB 连接（进入目标模式后端口可能变化）。",
            level="info"))

        rpanel = Card("重启目标")
        rgrid = QGridLayout()
        rpanel.body.addLayout(rgrid)
        rgrid.setContentsMargins(0, 0, 0, 0)
        rgrid.setHorizontalSpacing(15)
        rgrid.setVerticalSpacing(12)

        for i, (title_txt, args, desc) in enumerate(REBOOTS):
            btn = PushButton(title_txt)
            btn.clicked.connect(lambda _=False, a=args, t=title_txt:
                                self._run(a, t))
            rgrid.addWidget(btn, i, 0)
            self._buttons.append(btn)

            desc_lbl = BodyLabel(desc)
            desc_lbl.setWordWrap(True)
            rgrid.addWidget(desc_lbl, i, 1)

        rgrid.setColumnStretch(0, 0)
        rgrid.setColumnStretch(1, 1)
        v.addWidget(rpanel)
        v.addStretch(1)

    def _run(self, args, title):
        self.main.run_command(args, kind="connect", label=title)

    def set_enabled(self, allowed):
        ok = "reset" in allowed
        for b in self._buttons:
            b.setEnabled(ok)


class AdvancedFeaturesPage(QWidget):
    """高级功能页：解锁BL / 上锁BL / LK补丁（安全敏感操作集中在此）。

    解锁/上锁走 mtkclient 的 `da secfg <unlock|lock>`（V6 XML DA 会话），
    即 Alderbridge 逆向出来的 SecCfgV4 改 lock_state + reseal 流程。
    """

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._buttons = []
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        v.addWidget(HintCard(
            " Bootloader 解锁/上锁会改写设备安全配置（SecCfg），属高风险操作，仅限自有设备。"
            "解锁通常会清除用户数据；上锁后无法再刷入未签名镜像。"
            "操作前请确保已备份 IMEI/NVRAM 与用户数据，并保持 USB 连接稳定。",
            level="warning"))

        panel = Card("Bootloader 状态")
        grid = QGridLayout()
        panel.body.addLayout(grid)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(15)
        grid.setVerticalSpacing(12)

        features = [
            ("解锁 Bootloader", ["da", "seccfg", "unlock"],
             "改 SecCfg lock_state=UNLOCK 并重封，放行未签名镜像（通常会清空用户数据）", True),
            ("上锁 Bootloader", ["da", "seccfg", "lock"],
             "恢复 SecCfg 为 LOCK，重新启用启动校验（上锁后无法刷未签名镜像）", True),
        ]
        for i, (title_txt, args, desc, danger) in enumerate(features):
            btn = PushButton(title_txt)
            btn.setObjectName("danger" if danger else "")
            btn.clicked.connect(lambda _=False, a=args, t=title_txt, d=desc:
                                self._run(a, t, d))
            grid.addWidget(btn, i, 0)
            self._buttons.append(btn)

            desc_lbl = BodyLabel(desc)
            desc_lbl.setWordWrap(True)
            grid.addWidget(desc_lbl, i, 1)

        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        v.addWidget(panel)

        # ---- LK 补丁：内嵌 lkpatcher 对 LK image 打 ARM64 针脚（离线操作，不需设备）
        lkpanel = Card("LK 补丁")
        lkgrid = QGridLayout()
        lkpanel.body.addLayout(lkgrid)
        lkgrid.setContentsMargins(0, 0, 0, 0)
        self.btn_lk_patch = PushButton("选择 LK 镜像并打补丁")
        self.btn_lk_patch.clicked.connect(self._do_lk_patch)
        lkgrid.addWidget(self.btn_lk_patch, 0, 0)
        lkdesc = BodyLabel(
            "对 MTK LK image（如 lk_a.bin）打 3 个 ARM64 针脚：解锁 fastboot / 去警告 / "
            "伪装锁状态，并用 cert_bypass 重签被修改分区的证书（不重签会因校验失败无限重启）。"
            "输出 patched 镜像后，请在「分区表」页用「写入所选」刷回当前槽 lk 分区。"
            "刷 LK 有变砖风险，操作前务必备份原镜像。")
        lkdesc.setWordWrap(True)
        lkgrid.addWidget(lkdesc, 0, 1)
        lkgrid.setColumnStretch(0, 0)
        lkgrid.setColumnStretch(1, 1)
        v.addWidget(lkpanel)

        v.addStretch(1)

    def _run(self, args, title, desc):
        # 诊断日志：记录点击 → 确认结果 → 提交，便于定位"点了没反应"卡在哪一步
        self.main.append_log("[高级功能] 点击：%s\n" % title)
        if not self._confirm(
                "确认执行：%s" % title,
                "%s\n\n此操作会改写设备安全配置，可能导致数据丢失或设备无法启动。\n"
                "仅限自有设备，且已备份 NVRAM/IMEI/用户数据。\n确定继续吗？" % desc):
            self.main.append_log("[高级功能] 已取消：%s\n" % title)
            return
        self.main.append_log("[高级功能] 确认，提交命令：%s\n" % " ".join(args))
        self.main.run_command(args, kind="write", label=title)

    def _confirm(self, title, text):
        # 用主窗口作 parent：本页嵌在 stackedWidget，若传 self 可能在弹窗定位时
        # 取到未显示的父窗导致 exec_() 不显示。主窗口是已显示顶层，Modal 框必可见。
        return confirm(self.main, title, text, yes="确认执行", cancel="取消")

    def _do_lk_patch(self):
        """选 LK 镜像 → 内嵌 lkpatcher 打补丁 → 输出到 data/read（离线，不碰设备）。"""
        src, _ = QFileDialog.getOpenFileName(
            self, "选择 LK 镜像", "", "LK image (*.bin *.img);;All (*)")
        if not src:
            return
        from .. import config as cfg
        out_dir = getattr(self.main, "read_dir", None) or cfg.DIR_READ
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, "lk_patched.bin")
        if os.path.exists(out):
            # 避免覆盖上一次产物：加序号
            i = 1
            while os.path.exists(os.path.join(out_dir, "lk_patched_%d.bin" % i)):
                i += 1
            out = os.path.join(out_dir, "lk_patched_%d.bin" % i)

        self.main.append_log("[lkpatch] 源文件：%s\n" % src)
        try:
            from .. import lk_patch
            rep = lk_patch.patch_lk_image(src, out)
        except Exception as e:
            notify_error(self, "LK 补丁失败", "%s: %s" % (type(e).__name__, e))
            return
        if not rep.get("ok"):
            notify_error(self, "LK 补丁失败", rep.get("message", "未知错误"))
            self.main.append_log("[lkpatch] 失败：%s\n" % rep.get("message", ""))
            return
        self.main.append_log("[lkpatch] %s\n输出：%s\n" % (rep["message"], out))
        notify_success(
            self, "LK 补丁完成",
            "%s\n\n输出：%s\n\n已重签证书（%s）。请在「分区表」页用「写入所选」把此镜像刷回当前槽 "
            "lk_a / lk_b 分区。刷 LK 有变砖风险，务必先备份原镜像。"
            % (rep["message"], out, "、".join(rep.get("resigned") or []) or "无"))

    def set_enabled(self, allowed):
        ok = "reset" in allowed
        for b in self._buttons:
            b.setEnabled(ok)
        # LK 补丁是离线文件操作，不依赖设备状态，始终可用
        self.btn_lk_patch.setEnabled(True)
