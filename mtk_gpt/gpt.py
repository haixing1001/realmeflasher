# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
GPT structures, serialization, CRC handling, generation, patching, and
inspection logic.

This module is agnostic about how partition metadata is sourced — it
operates on resolved LBA ranges rather than scatter-file concepts.
"""

import struct
import uuid
import zlib
from pathlib import Path

from mtk_gpt.scatter import ResolvedPartition

GPT_SIGNATURE = b"EFI PART"
GPT_REVISION = 0x00010000
GPT_HEADER_SIZE = 92
ENTRY_SIZE = 128
NUM_ENTRIES_DEFAULT = 128

MTK_TYPE_GUID = bytes.fromhex("a2a0d0ebe5b9334487c068b6b72699c7")
MTK_GUID_SUFFIX = bytes.fromhex("c23988449bb000cb43c9ccd4")


def mtk_unique_guid(index: int) -> bytes:
    return struct.pack("<I", index) + MTK_GUID_SUFFIX



def build_entry_bytes(name: str, first_lba: int, last_lba: int, guid_index: int) -> bytes:
    type_guid = MTK_TYPE_GUID
    unique_guid = mtk_unique_guid(guid_index)
    attrs = 0
    name_utf16 = name.encode("utf-16-le")
    name_field = name_utf16[:72].ljust(72, b"\x00")
    return (type_guid + unique_guid +
            struct.pack("<QQQ", first_lba, last_lba, attrs) +
            name_field)


def build_entries_table(resolved: list[ResolvedPartition], num_entries: int) -> bytes:
    entries = bytearray(num_entries * ENTRY_SIZE)
    if len(resolved) > num_entries:
        raise ValueError(f"{len(resolved)} partitions but only {num_entries} entry slots")
    for i, r in enumerate(resolved):
        entries[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE] = build_entry_bytes(
            r.name, r.first_lba, r.last_lba, r.guid_index)
    return bytes(entries)


def build_protective_mbr(total_lba: int, sector_size: int) -> bytes:
    mbr = bytearray(sector_size)
    part_lba_count = min(total_lba - 1, 0xFFFFFFFF)
    entry = struct.pack("<B3sB3sII", 0x00, b"\x00\x00\x00", 0xEE,
                         b"\x00\x00\x00", 1, part_lba_count)
    mbr[0x1BE:0x1BE + len(entry)] = entry
    mbr[0x1FE:0x1FE + 2] = b"\x55\xaa"
    return bytes(mbr)


def build_gpt_header(*, my_lba: int, alt_lba: int, first_usable: int, last_usable: int,
                      disk_guid: bytes, entries_lba: int, num_entries: int,
                      entries_crc: int, sector_size: int) -> bytes:
    hdr = bytearray(sector_size)
    hdr[0:8] = GPT_SIGNATURE
    struct.pack_into("<I", hdr, 8, GPT_REVISION)
    struct.pack_into("<I", hdr, 12, GPT_HEADER_SIZE)
    struct.pack_into("<I", hdr, 20, 0)
    struct.pack_into("<Q", hdr, 24, my_lba)
    struct.pack_into("<Q", hdr, 32, alt_lba)
    struct.pack_into("<Q", hdr, 40, first_usable)
    struct.pack_into("<Q", hdr, 48, last_usable)
    hdr[56:72] = disk_guid
    struct.pack_into("<Q", hdr, 72, entries_lba)
    struct.pack_into("<I", hdr, 80, num_entries)
    struct.pack_into("<I", hdr, 84, ENTRY_SIZE)
    struct.pack_into("<I", hdr, 88, entries_crc)

    header_crc = zlib.crc32(bytes(hdr[0:GPT_HEADER_SIZE])) & 0xFFFFFFFF
    struct.pack_into("<I", hdr, 16, header_crc)
    return bytes(hdr)


def make_disk_guid(existing: bytes | None) -> bytes:
    if existing:
        return existing
    return uuid.uuid4().bytes_le


def assemble_images(entries_bytes: bytes, disk_size_bytes: int, sector_size: int,
                     num_entries: int = NUM_ENTRIES_DEFAULT,
                     disk_guid: bytes | None = None, image_block_bytes: int = 0x8000,
                     pgpt_region_lba: int | None = None, sgpt_region_lba: int | None = None,
                     first_usable_override: int | None = None):
    """Build (pgpt_bytes, sgpt_bytes) from an already-constructed entries table."""
    total_lba = disk_size_bytes // sector_size
    entries_sectors = -(-(num_entries * ENTRY_SIZE) // sector_size)

    my_lba = 1
    entries_lba_primary = 2
    alt_lba = total_lba - 1
    front_reserved = pgpt_region_lba if pgpt_region_lba is not None else (2 + entries_sectors)
    back_reserved = sgpt_region_lba if sgpt_region_lba is not None else (entries_sectors + 1)
    first_usable = first_usable_override if first_usable_override is not None else front_reserved
    last_usable = alt_lba - back_reserved + 1 - 1

    entries_crc = zlib.crc32(entries_bytes) & 0xFFFFFFFF
    guid = make_disk_guid(disk_guid)

    primary_header = build_gpt_header(
        my_lba=my_lba, alt_lba=alt_lba, first_usable=first_usable, last_usable=last_usable,
        disk_guid=guid, entries_lba=entries_lba_primary, num_entries=num_entries,
        entries_crc=entries_crc, sector_size=sector_size)

    backup_entries_lba = total_lba - back_reserved
    backup_header = build_gpt_header(
        my_lba=alt_lba, alt_lba=my_lba, first_usable=first_usable, last_usable=last_usable,
        disk_guid=guid, entries_lba=backup_entries_lba, num_entries=num_entries,
        entries_crc=entries_crc, sector_size=sector_size)

    mbr = build_protective_mbr(total_lba, sector_size)

    pgpt = bytearray(mbr + primary_header + entries_bytes)
    if len(pgpt) < image_block_bytes:
        pgpt.extend(b"\x00" * (image_block_bytes - len(pgpt)))

    sgpt = bytearray(entries_bytes)
    header_slot = image_block_bytes - sector_size
    if len(sgpt) < header_slot:
        sgpt.extend(b"\x00" * (header_slot - len(sgpt)))
    sgpt = sgpt[:header_slot] + bytearray(backup_header)
    if len(sgpt) < image_block_bytes:
        sgpt.extend(b"\x00" * (image_block_bytes - len(sgpt)))

    return bytes(pgpt), bytes(sgpt)


def generate_gpt_images(resolved: list[ResolvedPartition], disk_size_bytes: int,
                         sector_size: int, num_entries: int = NUM_ENTRIES_DEFAULT,
                         disk_guid: bytes | None = None, image_block_bytes: int = 0x8000,
                         pgpt_region_lba: int | None = None, sgpt_region_lba: int | None = None,
                         first_usable_override: int | None = None):
    """Build a fresh entries table (new GUIDs) and assemble PGPT/SGPT from it."""
    entries_bytes = build_entries_table(resolved, num_entries)
    return assemble_images(entries_bytes, disk_size_bytes, sector_size,
                            num_entries=num_entries, disk_guid=disk_guid,
                            image_block_bytes=image_block_bytes,
                            first_usable_override=first_usable_override,
                            pgpt_region_lba=pgpt_region_lba, sgpt_region_lba=sgpt_region_lba)



def read_existing_entries(pgpt_path: str, sector_size: int):
    """Returns (dict[name -> (unique_guid_bytes, first_lba, last_lba)], header_bytes)
    by reading a PGPT.img (mbr + header @ sector1 + entries @ sector2+)."""
    data = Path(pgpt_path).read_bytes()
    header_off = sector_size
    hdr = data[header_off:header_off + GPT_HEADER_SIZE]
    if hdr[0:8] != GPT_SIGNATURE:
        raise ValueError("No 'EFI PART' signature found at expected header offset; "
                          "try a different --sector-size")
    entries_lba = struct.unpack_from("<Q", hdr, 72)[0]
    num_entries = struct.unpack_from("<I", hdr, 80)[0]
    entries_off = entries_lba * sector_size

    result = {}
    for i in range(num_entries):
        off = entries_off + i * ENTRY_SIZE
        e = data[off:off + ENTRY_SIZE]
        if len(e) < ENTRY_SIZE or e[0:16] == b"\x00" * 16:
            continue
        unique_guid = e[16:32]
        first_lba, last_lba = struct.unpack_from("<QQ", e, 32)
        name = e[56:56 + 72].decode("utf-16-le").rstrip("\x00")
        result[name] = (unique_guid, first_lba, last_lba)
    return result, hdr
