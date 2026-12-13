# -*- coding: utf-8 -*-
"""mtk_gpt.gpt 的纯逻辑单测。

覆盖：PGPT/SGPT 构建的结构正确性（签名/CRC/表项）、read_existing_entries 的
round-trip、以及表项名截断与槽位不足等边界。gpt.py 不碰设备、不碰 Qt。
出错代价高（GPT 写错 = 设备无法启动），故重点验证结构不变量与 round-trip。
"""
import struct
import zlib

import pytest

from mtk_gpt import gpt
from mtk_gpt.scatter import ResolvedPartition


SECTOR = 0x200
DISK = 0x10000000          # 256MB 测试盘
NUM_ENTRIES = 128


def _parts(*names):
    """构造一组合法的 ResolvedPartition（LBA 从 0x1000 起顺序排列）。"""
    parts = []
    lba = 0x1000
    for i, n in enumerate(names):
        parts.append(ResolvedPartition(name=n, first_lba=lba,
                                       last_lba=lba + 0x100, guid_index=i))
        lba += 0x101
    return parts


# ---------------- 头部与签名 ----------------

def test_pgpt_has_efi_signature():
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    # MBR 占 sector0，头在 sector1
    assert pgpt[SECTOR:SECTOR + 8] == gpt.GPT_SIGNATURE


def test_header_crc_is_consistent():
    parts = _parts("boot_a", "boot_b")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    hdr = pgpt[SECTOR:SECTOR + gpt.GPT_HEADER_SIZE]
    stored_crc = struct.unpack_from("<I", hdr, 16)[0]
    zeroed = bytearray(hdr)
    zeroed[16:20] = b"\x00\x00\x00\x00"
    assert zlib.crc32(bytes(zeroed[:gpt.GPT_HEADER_SIZE])) & 0xFFFFFFFF == stored_crc


def test_entries_crc_matches_table():
    parts = _parts("boot_a", "boot_b")
    table = gpt.build_entries_table(parts, NUM_ENTRIES)
    crc = zlib.crc32(table) & 0xFFFFFFFF
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    hdr = pgpt[SECTOR:SECTOR + gpt.GPT_HEADER_SIZE]
    assert struct.unpack_from("<I", hdr, 88)[0] == crc


# ---------------- 表项内容 ----------------

def test_entry_name_roundtrips():
    parts = _parts("boot_a", "system")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    # 直接从 PGPT 的 entries 区读第一项名字
    entries_off = 2 * SECTOR
    name = pgpt[entries_off + 56:entries_off + 56 + 72].decode("utf-16-le").rstrip("\x00")
    assert name == "boot_a"


def test_entry_lba_roundtrips():
    parts = _parts("boot_a")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    entries_off = 2 * SECTOR
    first, last = struct.unpack_from("<QQ", pgpt, entries_off + 32)
    assert first == parts[0].first_lba
    assert last == parts[0].last_lba


def test_entry_name_truncated_to_72_bytes():
    long_name = "A" * 100          # 超过 36 字符(72 字节 UTF-16)
    table = gpt.build_entries_table(_parts(long_name), NUM_ENTRIES)
    name_field = table[56:56 + 72]
    # 只保留前 72 字节，且不报错
    assert len(name_field) == 72
    assert name_field.decode("utf-16-le").rstrip("\x00").startswith("A" * 36)


def test_entry_slots_overflow_raises():
    parts = _parts(*[f"p{i}" for i in range(NUM_ENTRIES + 1)])
    with pytest.raises(ValueError, match="entry slots"):
        gpt.build_entries_table(parts, NUM_ENTRIES)


# ---------------- read_existing_entries round-trip ----------------

def test_read_existing_entries_roundtrip(tmp_path):
    parts = _parts("boot_a", "system", "userdata")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    img = tmp_path / "PGPT.img"
    img.write_bytes(pgpt)

    result, hdr = gpt.read_existing_entries(str(img), SECTOR)
    assert set(result) == {"boot_a", "system", "userdata"}
    for p in parts:
        guid, first, last = result[p.name]
        assert first == p.first_lba
        assert last == p.last_lba
        assert guid == gpt.mtk_unique_guid(p.guid_index)


def test_read_existing_entries_skips_empty_slots(tmp_path):
    # 只放 1 个分区，其余 127 个槽位为空，读取时应跳过空槽
    parts = _parts("only")
    pgpt, _ = gpt.generate_gpt_images(parts, DISK, SECTOR)
    img = tmp_path / "PGPT.img"
    img.write_bytes(pgpt)
    result, _ = gpt.read_existing_entries(str(img), SECTOR)
    assert list(result) == ["only"]


def test_read_existing_entries_bad_signature_raises(tmp_path):
    bad = tmp_path / "bad.img"
    bad.write_bytes(b"\x00" * (4 * SECTOR))     # 全零，无 EFI PART 签名
    with pytest.raises(ValueError, match="signature"):
        gpt.read_existing_entries(str(bad), SECTOR)


# ---------------- protective MBR ----------------

def test_protective_mbr_boot_signature():
    mbr = gpt.build_protective_mbr(DISK // SECTOR, SECTOR)
    assert mbr[0x1FE:0x1FE + 2] == b"\x55\xaa"


def test_pgpt_starts_with_protective_mbr():
    pgpt, _ = gpt.generate_gpt_images(_parts("boot_a"), DISK, SECTOR)
    assert pgpt[0:SECTOR] == gpt.build_protective_mbr(DISK // SECTOR, SECTOR)
