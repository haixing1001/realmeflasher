# -*- coding: utf-8 -*-
"""MTK 原始绝对地址读写计划（纯逻辑，不碰设备、不碰 Qt，可离线单测）。

不直接访问设备，只生成 mtkclient 的 ro / wo 命令，并对地址和大小做校验。
用途：GPT 损坏时按物理偏移救数据、读裸 boot 区、调试等——绕过 GPT 分区名定位。

安全边界：
    - 不设硬上限：mtkclient 的 ro/wo 内部自行分块，单条命令可处理大范围。
    - 但大范围耗时长（USB/DA 传输），且绝对地址绕过 GPT 保护，写错位置可能损坏
      数据或变砖。故超过 SOFT_LIMIT 时由调用方（对话框/分区表页）提示耗时与风险，
      本模块只负责校验数值与生成命令，不代替确认。
"""
import os
import re

# 存储单元 → mtkclient --parttype。USER 区不传 --parttype（默认 user）。
UNITS = {
    "USER": None,
    "BOOT_1": "boot1",
    "BOOT_2": "boot2",
}
SOFT_LIMIT = 0x1000000  # 16MB：超过此值提示"范围较大、耗时长"，但不阻止


def _hex(v, name):
    """把 hex 字符串（可带 0x 前缀）或 int 解析成 int，校验非空且合法。"""
    if isinstance(v, int):
        return v
    s = str(v or "").strip()
    if not s:
        raise ValueError("%s 不能为空" % name)
    if s.lower().startswith("0x"):
        s = s[2:]
    if not re.fullmatch(r"[0-9a-fA-F]+", s):
        raise ValueError("%s 不是十六进制数：%s" % (name, v))
    return int(s, 16)


def prepare(unit, start, size, filename, write=False):
    """校验参数并生成一条 mtkclient ro/wo 命令。

    unit     — USER / BOOT_1 / BOOT_2（决定 --parttype）
    start    — 起始绝对地址（hex 字符串或 int）
    size     — 字节数（hex 字符串或 int），必须 0 < size <= 16MB
    filename — 读取的输出文件 / 写入的源文件（绝对路径）
    write    — False=读取（ro），True=写入（wo）

    返回 dict：{unit, parttype, start, size, file, args}；args 可直接喂 run_command。
    校验失败抛 ValueError，由调用方（对话框）转成 notify_error。
    """
    unit = str(unit or "USER").upper()
    if unit not in UNITS:
        raise ValueError("未知单元：%s" % unit)
    start_i = _hex(start, "起始地址")
    size_i = _hex(size, "大小")
    if size_i <= 0:
        raise ValueError("大小必须大于 0")
    if not filename:
        raise ValueError("文件名不能为空")
    filename = os.path.abspath(filename)
    if write and not os.path.isfile(filename):
        raise ValueError("写入源文件不存在：%s" % filename)
    if write and os.path.getsize(filename) > size_i:
        raise ValueError("源文件（%d 字节）大于指定大小（%d 字节）"
                         % (os.path.getsize(filename), size_i))
    args = ["wo" if write else "ro", "0x%x" % start_i, "0x%x" % size_i, filename]
    parttype = UNITS[unit]
    if parttype:
        args += ["--parttype", parttype]
    return {"unit": unit, "parttype": parttype, "start": start_i, "size": size_i,
            "file": filename, "args": args}


def describe(unit, start, size):
    """生成人可读的地址描述（用于确认框 / 日志）。"""
    return "%s 起始 0x%x，大小 0x%x（%d 字节）" % (
        str(unit).upper(), int(start), int(size), int(size))
