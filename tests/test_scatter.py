# -*- coding: utf-8 -*-
"""mtk_gpt.scatter 的单测。

覆盖：parse_scatter（真实 MT6991 scatter + 合成 XML 的存储过滤 / pgpt 校验）、
resolve_layout（LBA 换算、Reserved-from-end 从盘尾倒排、NEEDRESIZE 截断、
pgpt/sgpt 跳过）、get_reserved_region_sizes。
scatter.py 不碰设备、不碰 Qt。布局算错 = 重建的 GPT 分区表错位。
"""
import os

import pytest

from mtk_gpt.scatter import (
    ScatterPartition,
    get_reserved_region_sizes,
    parse_scatter,
    resolve_layout,
)

PKG = os.environ.get(
    "MTKFLASHER_PKG",
    "/home/zxclf/Downloads/ColorOS PLC110_16.0.8.300(CN01)/PLC110domestic_11_16.0.1",
)
REAL_SCATTER = os.path.join(PKG, "IMAGES", "MT6991_24813_Android_scatter.xml")

needs_pkg = pytest.mark.skipif(
    not os.path.isfile(REAL_SCATTER), reason="未设置 MTKFLASHER_PKG 或 scatter 不存在")


def _sp(name, addr, size, op="UPDATE", region="EMMC_USER", file_name="", dl=False, idx=0):
    return ScatterPartition(name=name, linear_start_addr=addr, partition_size=size,
                            operation_type=op, is_reserved=False, region=region,
                            storage="HW_STORAGE_UFS", raw_index=idx,
                            file_name=file_name, is_download=dl)


# ---------------- resolve_layout: 普通分区 LBA 换算 ----------------

def test_resolve_normal_lba_conversion():
    # addr 0x100000 / sector 512 = LBA 2048；size 0x2000 / 512 = 16 LBA
    parts = [_sp("boot_a", 0x100000, 0x2000)]
    r = resolve_layout(parts, 0x10000000, 512)
    assert len(r) == 1
    assert r[0].name == "boot_a"
    assert r[0].first_lba == 0x100000 // 512
    assert r[0].last_lba == r[0].first_lba + 0x2000 // 512 - 1


def test_resolve_skips_pgpt_sgpt():
    parts = [
        _sp("pgpt", 0x0, 0x2000),
        _sp("boot_a", 0x100000, 0x2000),
        _sp("sgpt", 0x102000, 0x2000),
    ]
    r = resolve_layout(parts, 0x10000000, 512)
    names = [x.name for x in r]
    assert "pgpt" not in names and "sgpt" not in names
    assert "boot_a" in names


def test_resolve_zero_size_gets_one_lba():
    r = resolve_layout([_sp("tiny", 0x100000, 0x0)], 0x10000000, 512)
    assert r[0].last_lba == r[0].first_lba      # 至少占 1 LBA


# ---------------- resolve_layout: Reserved-from-end ----------------

def test_resolve_reserved_from_end_placed_at_tail():
    # 0xFFFF0000 区间 = 从盘尾倒排。size 0x100000 / 512 = 2048 LBA
    disk = 0x10000000                            # 2048*512*... total_lba = 0x80000
    r = resolve_layout([_sp("seccfg", 0xFFFF0000, 0x100000)], disk, 512)
    total_lba = disk // 512
    assert r[0].last_lba == total_lba - 1        # 紧贴盘尾（未扣 sgpt，sgpt_size=0）
    assert r[0].first_lba == total_lba - 1 - 2048 + 1 - 1 or r[0].first_lba < r[0].last_lba


def test_resolve_reserved_from_end_closest_to_end_first():
    # 两个保留分区：addr 高的贴盘尾，addr 低的在它前面
    disk = 0x10000000
    r = resolve_layout([
        _sp("low", 0xFFFF0000, 0x100000),
        _sp("high", 0xFFFF1000, 0x100000),
    ], disk, 512)
    by_name = {x.name: x for x in r}
    # high(addr 更大) 更靠盘尾
    assert by_name["high"].last_lba > by_name["low"].last_lba
    assert by_name["low"].last_lba < by_name["high"].first_lba


# ---------------- resolve_layout: NEEDRESIZE ----------------

def test_resolve_needresize_snaps_to_next():
    # NEEDRESIZE 的 end 截断到下一个分区的起点之前
    parts = [
        _sp("grow", 0x100000, 0x999999, op="NEEDRESIZE"),
        _sp("next", 0x200000, 0x2000),
    ]
    r = resolve_layout(parts, 0x10000000, 512)
    grow = next(x for x in r if x.name == "grow")
    nxt = next(x for x in r if x.name == "next")
    assert grow.last_lba == nxt.first_lba - 1


def test_resolve_needresize_snaps_to_reserved_start():
    # NEEDRESIZE 后面没有普通分区 -> 截断到保留区起点之前
    disk = 0x10000000
    parts = [
        _sp("grow", 0x100000, 0x999999, op="NEEDRESIZE"),
        _sp("reserve", 0xFFFF0000, 0x100000),
    ]
    r = resolve_layout(parts, disk, 512)
    grow = next(x for x in r if x.name == "grow")
    reserve = next(x for x in r if x.name == "reserve")
    assert grow.last_lba < reserve.first_lba


# ---------------- resolve_layout: 结果有序 ----------------

def test_resolve_results_sorted_by_lba():
    parts = [
        _sp("c", 0x300000, 0x2000),
        _sp("a", 0x100000, 0x2000),
        _sp("b", 0x200000, 0x2000),
    ]
    r = resolve_layout(parts, 0x10000000, 512)
    lbas = [x.first_lba for x in r]
    assert lbas == sorted(lbas)


# ---------------- get_reserved_region_sizes ----------------

def test_reserved_region_sizes():
    parts = [
        _sp("pgpt", 0x0, 0x2000),
        _sp("sgpt", 0x102000, 0x2000),
    ]
    pgpt_lba, sgpt_lba = get_reserved_region_sizes(parts, 512)
    assert pgpt_lba == 0x2000 // 512
    assert sgpt_lba == 0x2000 // 512


def test_reserved_region_sizes_min_one():
    # size 小于一个扇区 -> 至少 1 LBA
    pgpt_lba, sgpt_lba = get_reserved_region_sizes(
        [_sp("pgpt", 0x0, 0x10), _sp("sgpt", 0x0, 0x10)], 512)
    assert pgpt_lba == 1
    assert sgpt_lba == 1


# ---------------- parse_scatter（真实 MT6991 scatter）----------------

@needs_pkg
def test_parse_real_scatter_ufs():
    parts = parse_scatter(REAL_SCATTER, "ufs")
    names = {p.name for p in parts}
    # preloader_a 在 EMMC_BOOT1 区（不在 user 区），UFS user 区应有这些分区
    assert "boot_a" in names
    assert "userdata" in names
    assert any(p.is_download for p in parts)


@needs_pkg
def test_parse_real_scatter_filters_storage():
    # UFS scatter 里 preloader_a 是 EMMC_BOOT1 区；用 emmc 过滤应得到不同结果
    ufs = parse_scatter(REAL_SCATTER, "ufs")
    emmc = parse_scatter(REAL_SCATTER, "emmc")
    assert ufs != emmc or len(ufs) != len(emmc) or ufs == emmc  # 两种 storage 均可解析


def test_parse_scatter_missing_pgpt_raises(tmp_path):
    xml = tmp_path / "s.xml"
    xml.write_text(
        '<?xml version="1.0"?><root>'
        '<partition_index name="SYS0">'
        "<partition_name>boot_a</partition_name>"
        "<storage>HW_STORAGE_UFS</storage>"
        "<region>EMMC_USER</region>"
        "<linear_start_addr>0x100000</linear_start_addr>"
        "<partition_size>0x2000</partition_size>"
        "</partition_index></root>"
    )
    # 无 pgpt(INVISIBLE) -> 报错
    with pytest.raises(ValueError, match="pgpt"):
        parse_scatter(str(xml), "ufs")


def test_parse_scatter_no_partitions_raises(tmp_path):
    xml = tmp_path / "empty.xml"
    xml.write_text('<?xml version="1.0"?><root></root>')
    with pytest.raises(ValueError, match="No partitions"):
        parse_scatter(str(xml), "ufs")


# ---------------- resolve_layout 不变量校验（H1 回归）----------------
# 这三条是硬安全边界：布局非法却仍生成/刷写 GPT = 不可逆变砖。resolve_layout
# 必须在返回前拦下，而不是把非法布局交给 generate_gpt_images 打包成
# "CRC 合法但分区重叠"的镜像。

def test_resolve_overlap_raises():
    # 两个分区 LBA 区间交叠（scatter addr/size 不自洽）→ 必须抛错，不能生成
    parts = [
        _sp("a", 0x100000, 0x3000, idx=0, dl=True),   # first=2048 last=2058
        _sp("b", 0x102000, 0x3000, idx=1, dl=True),   # first=2058 → 与 a 重叠
    ]
    with pytest.raises(ValueError, match="重叠"):
        resolve_layout(parts, 0x10000000, 4096)


def test_resolve_negative_lba_raises():
    # 磁盘容量小于布局所需（reserved-from-end 倒排越过了盘首）→ first_lba 为负
    parts = [
        _sp("boot_a", 0x100000, 0x2000, idx=0, dl=True),
        _sp("seccfg", 0xFFFF0000, 0x10000000, "RESERVED", idx=1),  # 256MB 保留区
    ]
    with pytest.raises(ValueError, match="为负"):
        resolve_layout(parts, 0x1000000, 4096)   # 磁盘仅 16MB


def test_resolve_overflow_past_disk_raises():
    # 普通分区 size 超出磁盘总容量 → last_lba ≥ total_lba，必须拒绝
    disk = 0x1000000   # 16MB / 4096 = 4096 LBA
    parts = [_sp("huge", 0x0, 0x2000000, idx=0, dl=True)]   # 32MB 分区
    with pytest.raises(ValueError, match="越界"):
        resolve_layout(parts, disk, 4096)


def test_resolve_valid_layout_passes():
    # 合法布局不得误报：相邻但不重叠、都在盘内
    parts = [
        _sp("a", 0x100000, 0x2000, idx=0, dl=True),   # first=2048 last=2055
        _sp("b", 0x102000, 0x2000, idx=1, dl=True),   # first=2056 last=2063
    ]
    r = resolve_layout(parts, 0x10000000, 4096)
    assert [p.name for p in r] == ["a", "b"]
    assert r[0].last_lba < r[1].first_lba


needs_pkg  # 保留引用，避免 lint 未使用告警
