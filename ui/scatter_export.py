#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从设备分区表元数据生成标准 MTK scatter XML（导出功能，纯本地）。

数据来源：ui.session 解析 printgpt 得到的 partition_meta，
以及 main.device_meta 的 {sector_size, disk_size, total_sectors}。
生成的 scatter 字段与 mtk_gpt.scatter.parse_scatter 的解析约定对齐，
可直接被本工具的「GPT 重建 / scatter 刷写」页重新读取。
"""
import os
import xml.etree.ElementTree as ET
from xml.dom import minidom


def _hex(n):
    return "0x%X" % int(n)


def build_scatter(partitions, storage="ufs", sector_size=4096, disk_size=0,
                  chip="MT6989"):
    """构造 scatter ElementTree。

    partitions: list of dict，每项至少含 name/offset/size；可选 type/uuid/flags。
                offset/size 均为字节。
    storage:    "ufs" 或 "emmc"。
    sector_size: 扇区字节数（UFS 通常 4096，EMMC 512）。
    disk_size:  磁盘总字节数（用于生成 pgpt/sgpt 与校验）。
    """
    storage_tag = "HW_STORAGE_UFS" if storage.lower() == "ufs" else "HW_STORAGE_EMMC"
    region = "EMMC_BOOT" if storage.lower() == "emmc" else "UFS_BOOT"

    root = ET.Element("scatter")

    # 头部信息（SP Flash Tool / 本工具解析均可忽略这些，但保留更贴近真实 scatter）
    hdr = ET.SubElement(root, "header")
    ET.SubElement(hdr, "version").text = "0x1"
    ET.SubElement(hdr, "file_version").text = "40"
    ET.SubElement(hdr, "chip").text = chip

    # 每个分区一个 partition_index；分区按 offset 排序，保证线性地址递增
    ordered = sorted(partitions, key=lambda p: p.get("offset", 0))

    # 插入隐藏的 pgpt；标准 MTK scatter 的 GPT 区大小是 0x8000
    # （128 条目 × 128 字节 + 头，官方固件 scatter 实测值，与 SP Flash Tool 兼容）
    gpt_bytes = 0x8000
    entries = [("pgpt", 0, gpt_bytes, "INVISIBLE", "NONE")]

    for p in ordered:
        name = p.get("name", "")
        off = int(p.get("offset", 0) or 0)
        size = int(p.get("size", 0) or 0)
        if not name or size <= 0:
            continue
        ptype = (p.get("type") or "").upper()
        # RESERVED 类分区（如 oplusreserve*）按保留处理，不参与刷写
        op = "RESERVED" if "RESERVE" in ptype or "RESERVED" in name.upper() else "UPDATE"
        fname = "NONE"
        entries.append((name, off, size, op, fname))

    # sgpt：备份 GPT，放在盘尾（disk_size - gpt_bytes），对齐扇区
    if disk_size:
        sgpt_off = (int(disk_size) - gpt_bytes) // sector_size * sector_size
        entries.append(("sgpt", sgpt_off, gpt_bytes, "INVISIBLE", "NONE"))

    idx = 0
    for name, off, size, op, fname in entries:
        pi = ET.SubElement(root, "partition_index")
        ET.SubElement(pi, "physical_start_addr").text = _hex(off)
        ET.SubElement(pi, "linear_start_addr").text = _hex(off)
        ET.SubElement(pi, "partition_size").text = _hex(size)
        ET.SubElement(pi, "region").text = region
        ET.SubElement(pi, "storage").text = storage_tag
        ET.SubElement(pi, "boundary_check").text = "true"
        ET.SubElement(pi, "is_reserved").text = "true" if op == "RESERVED" else "false"
        ET.SubElement(pi, "operation_type").text = op
        ET.SubElement(pi, "partition_name").text = name
        ET.SubElement(pi, "file_name").text = fname
        ET.SubElement(pi, "is_download").text = "false"
        ET.SubElement(pi, "type").text = "0x0"
        idx += 1

    return root


def write_scatter(partitions, path, storage="ufs", sector_size=4096,
                  disk_size=0, chip="MT6989"):
    root = build_scatter(partitions, storage, sector_size, disk_size, chip)
    raw = ET.tostring(root, encoding="utf-8")
    pretty = minidom.parseString(raw).toprettyxml(indent="\t", encoding="UTF-8")
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as f:
        f.write(pretty)
    return path


if __name__ == "__main__":
    # 离线自检：用最小样例验证 XML 可被 mtk_gpt.scatter.parse_scatter 解析
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sample = [
        {"name": "frp", "offset": 0x8508000, "size": 0x100000, "type": "EFI_BASIC_DATA"},
        {"name": "super", "offset": 0xDB000000, "size": 0x3A0000000, "type": "EFI_BASIC_DATA"},
        {"name": "userdata", "offset": 0x47B000000, "size": 0x729FFF8000, "type": "EFI_BASIC_DATA"},
    ]
    out = os.path.join(os.environ.get("TEMP", "/tmp"), "_ald_scatter_selftest.xml")
    write_scatter(sample, out, "ufs", 4096, 0x772C019000, "MT6989")
    from mtk_gpt.scatter import parse_scatter
    parts = parse_scatter(out, "ufs")
    names = [p.name for p in parts]
    assert "frp" in names and "super" in names and "userdata" in names, names
    assert "pgpt" in names and "sgpt" in names, names
    print("scatter selftest OK, %d entries: %s" % (len(names), ", ".join(names)))
