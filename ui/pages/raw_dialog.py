# -*- coding: utf-8 -*-
"""自定义绝对地址读写对话框。

绕过 GPT 分区名，按绝对地址 + 存储单元（USER / BOOT_1 / BOOT_2）直接读/写 flash。
用途：GPT 损坏时按物理偏移救数据、读裸 boot 区、调试。

安全：绝对地址绕过 GPT 保护，写错位置可能损坏数据或变砖——对话框顶部常驻告警，
确定时先经 rawaddr.prepare() 校验数值/文件，再由调用方（分区表页）做写入强确认。

布局用 QFormLayout（而非 QHBoxLayout 手拼标签+字段）：qfluentwidgets 的 BodyLabel
在自适应宽度的 HBox 里可能被挤到 0 宽而不显示，QFormLayout 的标签列宽稳定、必然可见。
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QFileDialog

from qfluentwidgets.common.style_sheet import FluentStyleSheet
from qfluentwidgets import isDarkTheme

from ..fluent import (
    PushButton, ComboBox, LineEdit, HintCard,
)
from .. import rawaddr


class RawAddressDialog(QDialog):
    """自定义绝对地址读写对话框。accept 后用 plan() 取校验过的命令计划。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("自定义绝对地址读写")
        self.resize(520, 380)
        self._plan = None
        # 关键：裸 QDialog 不会自动吃 qfluentwidgets 的主题样式（app 级 QSS 极简、
        # 无 QDialog 背景），且它的 parent 是被 transparent_scroll 包住、
        # background: transparent 的分区表页——qfluentwidgets 的 DIALOG 样式用半透明
        # rgba 背景，透明沿 parent 链继承后会衬在亮色上，渲染成浅灰 239（配色割裂）。
        # 故 apply 主题样式后，再补一条**不透明**背景 QSS 压过半透明继承：
        # 暗色 rgb(43,43,43)、亮色 white，与 qfluentwidgets 官方 Dialog 同色。
        FluentStyleSheet.DIALOG.apply(self)
        FluentStyleSheet.LINE_EDIT.apply(self)
        # 背景色取主窗口(FluentWindow)的实际底色，保证和主界面一致：
        #   亮色 rgb(240,244,249)（FluentWindow 亮色底，非纯白）
        #   暗色 rgb(43,43,43)  （qfluentwidgets 暗色 Dialog 底）
        # 若用纯白/纯黑会与主界面割裂、显得不自然。
        self.setStyleSheet(
            "QDialog{background:%s;}"
            % ("rgb(43,43,43)" if isDarkTheme() else "rgb(240,244,249)"))
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)

        v.addWidget(HintCard(
            "按绝对地址直接读写 flash，绕过 GPT 分区保护。\n"
            "USER 区从 0x0 开始（含 GPT / preloader），起始地址或大小填错、"
            "往错误位置写入都可能损坏数据甚至变砖。写入会二次确认。",
            level="warning"))

        # 表单：QFormLayout 保证标签列宽稳定、必然可见
        self.cmb_unit = ComboBox()
        self.cmb_unit.addItems(list(rawaddr.UNITS.keys()))   # USER / BOOT_1 / BOOT_2

        self.in_start = LineEdit("0x0")
        self.in_size = LineEdit("0x100000")

        self.cmb_mode = ComboBox()
        self.cmb_mode.addItem("读取到文件", userData="read")
        self.cmb_mode.addItem("从文件写入", userData="write")
        self.cmb_mode.currentIndexChanged.connect(self._mode_changed)

        # 文件行：输入框 + 浏览按钮（横排）
        self.in_file = LineEdit()
        self.in_file.setPlaceholderText("读取=保存到…；写入=选择源文件")
        self.btn_browse = PushButton("浏览…")
        self.btn_browse.clicked.connect(self._browse)
        file_row = QHBoxLayout()
        file_row.setSpacing(8)
        file_row.addWidget(self.in_file, 1)
        file_row.addWidget(self.btn_browse)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setSpacing(10)
        form.addRow("单元", self.cmb_unit)
        form.addRow("起始地址", self.in_start)
        form.addRow("大小", self.in_size)
        form.addRow("操作", self.cmb_mode)
        form.addRow("文件", file_row)
        v.addLayout(form)

        # 确定 / 取消
        r = QHBoxLayout()
        r.addStretch(1)
        self.btn_ok = PushButton("确定")
        self.btn_ok.clicked.connect(self._accept)
        r.addWidget(self.btn_ok)
        self.btn_cancel = PushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        r.addWidget(self.btn_cancel)
        v.addLayout(r)

    def _mode_changed(self, _i):
        """切读写模式时更新文件占位提示。"""
        if self.cmb_mode.currentData() == "write":
            self.in_file.setPlaceholderText("选择要写入的源文件")
        else:
            self.in_file.setPlaceholderText("保存读取到的文件")

    def _browse(self):
        write = self.cmb_mode.currentData() == "write"
        if write:
            p, _ = QFileDialog.getOpenFileName(self, "选择要写入的源文件")
        else:
            p, _ = QFileDialog.getSaveFileName(self, "保存读取到的文件")
        if p:
            self.in_file.setText(p)

    def _accept(self):
        """确定：先经 rawaddr.prepare 校验，通过才 accept；失败弹错不关闭。"""
        try:
            self._plan = rawaddr.prepare(
                self.cmb_unit.currentText(),
                self.in_start.text(),
                self.in_size.text(),
                self.in_file.text(),
                write=(self.cmb_mode.currentData() == "write"))
        except ValueError as e:
            from ..fluent import notify_error
            notify_error(self, "参数有误", str(e))
            return
        self.accept()

    def plan(self):
        """返回 rawaddr.prepare 校验过的命令计划 dict（accept 后有效）。"""
        return self._plan
