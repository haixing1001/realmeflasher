#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把真机分区布局写入官方 MTK scatter（YAML 文本）模板，生成 SP Flash Tool 可直接用的 scatter。

设计要点
--------
- 官方 scatter 是 YAML 文本（含 EMMC + UFS 两段），保留其全部字段语义
  （file_name / operation_type / region / is_download / is_upgradable ...），
  这些是 SP Flash Tool 刷写所需、但真机 GPT 里读不到的信息。
- 只改两类值：
    1) userdata 的 partition_size：官方模板是 48GB 默认值，改成真机实际容量；
       其余 91 个分区的地址/大小真机与官方一致，不动。
    2) 末尾三个 RESERVED 分区（mrdump/flashinfo/sgpt）的 0xFFFFxxxx 负偏移：
       按真机盘容量重算，保证贴到真机盘尾。
- pgpt/sgpt 已是标准 0x8000，保持不变。

用法
----
  from scatter_export import write_official_scatter
  write_official_scatter(template_path, out_path, partitions, disk_size, storage="ufs")

  partitions: list of dict，含 name/offset/size（字节），来自 printgpt 解析。
"""
import os
import re
import sys


def find_template(chip="MT6989"):
    """定位内置官方 scatter 模板（源码树/冻结 _internal 双路径）。"""
    names = ["%s_Android_scatter_template.txt" % chip, "MT6989_Android_scatter_template.txt"]
    roots = []
    here = os.path.dirname(os.path.abspath(__file__))
    roots.append(os.path.join(here, "..", "assets", "scatter_templates"))
    if getattr(sys, "frozen", False):
        roots.append(os.path.join(getattr(sys, "_MEIPASS", ""), "assets", "scatter_templates"))
    for root in roots:
        for n in names:
            p = os.path.abspath(os.path.join(root, n))
            if os.path.isfile(p):
                return p
    return None


def _h(n):
    return "0x%X" % int(n)


def _parse_blocks(text, storage):
    """切出指定 storage 段（EMMC/UFS）内的 partition_index 块。返回 [(start,end,fields_dict)]。"""
    marker = "- storage_type: %s" % storage.upper()
    start = text.find(marker)
    if start < 0:
        raise ValueError("no storage section %s" % storage)
    # 该段结束于下一个 "- storage_type:" 或文件末尾
    nxt = text.find("- storage_type:", start + len(marker))
    end = len(text) if nxt < 0 else nxt
    seg = text[start:end]
    base = start  # 绝对偏移基准
    blocks = []
    for m in re.finditer(r"^\s*- partition_index:\s*\S+\s*$", seg, re.M):
        bstart_rel = m.start()
        nxtm = re.search(r"^\s*- partition_index:\s*\S+\s*$", seg[m.end():], re.M)
        bend_rel = m.end() + (nxtm.start() if nxtm else len(seg) - m.end())
        blocks.append((base + bstart_rel, base + bend_rel, seg[bstart_rel:bend_rel]))
    return blocks


def _field(block, name):
    m = re.search(r"^\s*%s:\s*(\S+)\s*$" % re.escape(name), block, re.M)
    return m.group(1) if m else None


def _set_field(block, name, value):
    """替换块内某字段的第一处值（保留缩进/注释），返回新块。"""
    pat = re.compile(r"^(\s*%s:\s*)(\S+)(\s*)$" % re.escape(name), re.M)
    return pat.sub(lambda m: m.group(1) + value + m.group(3), block, count=1)


def _block_size(seg):
    m = re.search(r"block_size:\s*(0x[0-9A-Fa-f]+)", seg)
    return int(m.group(1), 16) if m else 0x80000


def build_official_scatter(template_text, partitions, disk_size, storage="ufs",
                           chip=None, project=None):
    """返回改写后的官方 YAML scatter 文本。

    改写点：
      - userdata.partition_size = 真机 userdata 实际 size（真机盘剩余空间）
      - 三个 RESERVED 分区(mrdump/flashinfo/sgpt) 的 linear/physical = 按真机盘容量重算的 0xFFFFxxxx
      - 可选 chip/project 覆盖头部
    """
    pmap = {}
    for p in partitions:
        name = p.get("name")
        if name:
            pmap[name] = (int(p.get("offset", 0) or 0), int(p.get("size", 0) or 0))

    blocks = _parse_blocks(template_text, storage)
    seg_start = template_text.find("- storage_type: %s" % storage.upper())
    # block_size 必须从目标 storage 段里取：官方文件 EMMC 段是 0x20000、
    # UFS 段是 0x80000，取错会让负偏移换算翻倍。
    seg_end = template_text.find("- storage_type:", seg_start + 20)
    if seg_end < 0:
        seg_end = len(template_text)
    blk = _block_size(template_text[seg_start:seg_end])
    disk = int(disk_size)

    # 真机 sgpt 起点 = 盘尾 - sgpt_size(0x8000)，对齐到 block
    sgpt_size = 0x8000
    sgpt_off = (disk - sgpt_size) // blk * blk
    # 官方基准 0xFFFF0000 对应 sgpt_off；每 +1 单位 = 往前 blk 字节
    def neg_offset(abs_off):
        delta = (sgpt_off - int(abs_off)) // blk
        return "0x%04X" % (0xFFFF0000 + delta)

    out = template_text
    # 从后往前替换，避免偏移漂移
    for bstart, bend, block in reversed(blocks):
        newblock = block
        name = _field(block, "partition_name")
        if not name:
            continue
        # 1) userdata 大小改为真机实际
        if name == "userdata" and "userdata" in pmap:
            real_sz = pmap["userdata"][1]
            if real_sz:
                newblock = _set_field(newblock, "partition_size", _h(real_sz))
        # 2) 末尾 RESERVED 分区负偏移重算
        if name in ("mrdump", "flashinfo", "sgpt") and name in pmap:
            real_off, real_sz = pmap[name]
            if name == "sgpt":
                # sgpt 恒贴盘尾，官方基准就是 0xFFFF0000，不参与偏移换算
                code = "0xFFFF0000"
            else:
                # 真机 GPT 给的是绝对地址；按真机盘容量重算负偏移
                code = neg_offset(real_off)
            newblock = _set_field(newblock, "linear_start_addr", code)
            newblock = _set_field(newblock, "physical_start_addr", code)
        # 3) 可选头部覆盖（只在第一块处理一次即可，但放循环里幂等）
        if chip:
            newblock = _set_field(newblock, "chip", chip)
        if project:
            newblock = _set_field(newblock, "project", project)
        if newblock != block:
            out = out[:bstart] + newblock + out[bend:]

    # 头部 chip/project 若不在 partition 块内，单独全局替换一次
    if chip:
        out = re.sub(r"^(\s*chip:\s*)\S+\s*$", lambda m: m.group(1) + chip, out, count=1, flags=re.M)
    if project:
        out = re.sub(r"^(\s*project:\s*)\S+\s*$", lambda m: m.group(1) + project, out, count=1, flags=re.M)
    return out


def write_official_scatter(template_path, out_path, partitions, disk_size,
                           storage="ufs", chip=None, project=None):
    with open(template_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    result = build_official_scatter(text, partitions, disk_size, storage, chip, project)
    d = os.path.dirname(os.path.abspath(out_path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(result)
    return out_path


if __name__ == "__main__":
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, root)
    tmpl = r"C:/Users/Administrator/Desktop/MT6989_24622_Android_scatter.txt"
    mine = os.path.join(root, "dist/MTKFlasher/data/read/partition_table_scatter.xml")
    from mtk_gpt.scatter import parse_scatter
    parts = [{"name": p.name, "offset": p.linear_start_addr, "size": p.partition_size}
             for p in parse_scatter(mine, "ufs")]
    disk = 0x772C019000
    out = os.path.join(os.environ.get("TEMP", "/tmp"), "_official_scatter_test.txt")
    write_official_scatter(tmpl, out, parts, disk, "ufs")
    txt = open(out, encoding="utf-8").read()
    u = txt[txt.index("- storage_type: UFS"):]
    # userdata
    i = u.index("partition_name: userdata")
    ud = re.search(r"partition_size:\s*(\S+)", u[i:i + 400])
    print("userdata partition_size =", ud.group(1) if ud else "未找到")
    # 末尾三个 RESERVED（linear 在 partition_name 之前，取该分区块整体）
    for n in ("mrdump", "flashinfo", "sgpt"):
        j = u.index("partition_name: " + n)
        blk = u[max(0, j - 300):j + 100]
        la = re.findall(r"linear_start_addr:\s*(\S+)", blk)
        print("%-10s linear = %s" % (n, la[-1] if la else "未找到"))
    print("写出:", out)
