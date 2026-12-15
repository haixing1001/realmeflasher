#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把官方 YAML 文本 scatter 转成 mtk_gpt 可解析的 XML scatter。

背景
----
MTK scatter 有两种合法格式：
  - XML（本工具 mtk_gpt.parse_scatter 用 xml.etree 解析）
  - YAML 文本（官方固件包常见，用户桌面的 MT6989_24622_Android_scatter.txt 就是）
官方 YAML 信息更全（preloader_a/b、operation_type、file_name、region 等），
但 ET.parse 读不了。本模块把 YAML 的 partition_index 块转成等价 XML，
让本工具「GPT 重建」页能直接吃官方 .txt。

只保留 mtk_gpt.parse_scatter 需要的字段：
  storage / partition_name / linear_start_addr / physical_start_addr /
  partition_size / region / operation_type / is_reserved / file_name / is_download
额外字段（is_upgradable/empty_boot_needed/reserve...）不影响重建，丢弃。
"""
import os
import re
import xml.etree.ElementTree as ET
from xml.dom import minidom


def parse_yaml_scatter(text):
    """解析 YAML scatter 文本，返回 [(dict, storage)] 列表。

    dict 含 partition_index 的所有字段（字符串原值）。
    storage 来自所属 '- storage_type: XXX' 段。
    """
    out = []
    storage = None
    cur = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("- storage_type:"):
            storage = s.split(":", 1)[1].strip()
            continue
        if "partition_index:" in s:
            cur = {}
            continue
        if cur is None or ":" not in s:
            continue
        key, val = s.split(":", 1)
        key = key.strip()
        val = val.strip()
        if key == "partition_index":
            continue
        cur[key] = val
        if key == "reserve":  # 每块最后一个字段，收尾
            cur["_storage"] = storage
            out.append(cur)
            cur = None
    return out


def yaml_to_xml(text, storage_filter=None):
    """把 YAML scatter 文本转成 XML 字符串。

    storage_filter: 只保留指定 storage（'ufs'/'emmc'），None = 全部保留。
    """
    records = parse_yaml_scatter(text)
    root = ET.Element("scatter")
    hdr = ET.SubElement(root, "header")
    # 尽量从文本里抓 chip/project
    m_chip = re.search(r"^\s*chip:\s*(\S+)", text, re.M)
    m_proj = re.search(r"^\s*project:\s*(\S+)", text, re.M)
    ET.SubElement(hdr, "chip").text = m_chip.group(1) if m_chip else "MT6989"
    if m_proj:
        ET.SubElement(hdr, "project").text = m_proj.group(1)

    fields = ["physical_start_addr", "linear_start_addr", "partition_size", "region",
              "storage", "boundary_check", "is_reserved", "operation_type",
              "partition_name", "file_name", "is_download"]
    n = 0
    for r in records:
        st = (r.get("_storage") or "").lower()
        if storage_filter and st != storage_filter.lower():
            continue
        pi = ET.SubElement(root, "partition_index")
        for f in fields:
            ET.SubElement(pi, f).text = r.get(f, "")
        n += 1
    if n == 0:
        raise ValueError("YAML scatter 中没有可转换的分区块")
    raw = ET.tostring(root, encoding="utf-8")
    return minidom.parseString(raw).toprettyxml(indent="\t", encoding="UTF-8")


def parse_scatter_any(path, storage="ufs"):
    """通用入口：自动识别 XML / YAML，统一返回 mtk_gpt 的分区列表。

    用法与 mtk_gpt.parse_scatter 完全一致，可直接替换。
    """
    with open(path, "rb") as f:
        head = f.read(4)
    if head[:1] in (b"<", b"\xef", b"\xff", b"\x00") or head.lstrip()[:1] == b"<":
        # XML（含 BOM）
        from mtk_gpt.scatter import parse_scatter
        return parse_scatter(path, storage)
    # YAML 文本：转内存 XML 后用 mtk_gpt 解析（不落盘）
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    xml_bytes = yaml_to_xml(text, storage_filter=storage)
    import io
    # mtk_gpt.parse_scatter 接受路径；写临时文件
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".xml")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(xml_bytes)
        from mtk_gpt.scatter import parse_scatter
        return parse_scatter(tmp, storage)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    p = r"C:/Users/Administrator/Desktop/MT6989_24622_Android_scatter.txt"
    parts = parse_scatter_any(p, "ufs")
    print("官方 YAML -> 解析出 UFS 分区数:", len(parts))
    names = [x.name for x in parts]
    for n in ("pgpt", "preloader_a", "lk_a", "super", "userdata", "sgpt"):
        print("  %-12s %s" % (n, "有" if n in names else "无"))
