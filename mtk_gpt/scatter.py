# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
MediaTek scatter XML parsing and layout resolution.

Scatter files describe the partition layout expected by MediaTek's
flash tools. This module handles parsing them and resolving the
MediaTek-specific address conventions into concrete LBA ranges.
"""

import xml.etree.ElementTree as ET
from dataclasses import dataclass


@dataclass
class ScatterPartition:
    name: str
    linear_start_addr: int
    partition_size: int
    operation_type: str
    is_reserved: bool
    region: str
    storage: str
    raw_index: int
    # scatter 刷写所需字段（带默认值，兼容既有按位置构造的调用方）：
    #   file_name   — scatter 指定的镜像文件名（NONE/空 = 该分区不由固件包提供）
    #   is_download — 是否参与刷写（False = 一机一码/结构分区，固件包不发、不可刷）
    file_name: str = ""
    is_download: bool = False


def parse_scatter(path: str, storage: str) -> list[ScatterPartition]:
    """Parse an MTK scatter XML and return partitions belonging to the
    given storage type ('emmc' or 'ufs'), in file order."""
    storage = storage.lower()
    want_storage_tag = "HW_STORAGE_EMMC" if storage == "emmc" else "HW_STORAGE_UFS"

    tree = ET.parse(path)
    root = tree.getroot()

    all_matches: list[ScatterPartition] = []
    idx = 0
    for pi in root.iter("partition_index"):
        def gettext(tag: str, default: str | None = None) -> str | None:
            el = pi.find(tag)
            return el.text.strip() if el is not None and el.text else default

        storage_tag = gettext("storage")
        if storage_tag != want_storage_tag:
            continue

        name = gettext("partition_name")
        linear_start_addr = int(gettext("linear_start_addr", "0x0"), 16)
        partition_size = int(gettext("partition_size", "0x0"), 16)
        operation_type = gettext("operation_type", "")
        is_reserved = gettext("is_reserved", "false") == "true"
        region = gettext("region", "")
        # scatter 刷写字段：file_name 指定镜像；is_download 决定是否参与刷写
        file_name = gettext("file_name", "") or ""
        is_download = gettext("is_download", "false") == "true"

        all_matches.append(ScatterPartition(
            name=name,
            linear_start_addr=linear_start_addr,
            partition_size=partition_size,
            operation_type=operation_type,
            is_reserved=is_reserved,
            region=region,
            storage=storage_tag,
            raw_index=idx,
            file_name=file_name,
            is_download=is_download,
        ))
        idx += 1

    if not all_matches:
        raise ValueError(f"No partitions found for storage={storage!r} in {path}")

    pgpt_regions = {p.region for p in all_matches
                    if p.name == "pgpt" and p.operation_type.upper() == "INVISIBLE"}
    if len(pgpt_regions) != 1:
        raise ValueError(
            f"Expected exactly one 'pgpt' region for storage={storage!r}, "
            f"found {pgpt_regions or 'none'}. Pass matches manually if this "
            f"scatter file has an unusual layout.")
    target_region = next(iter(pgpt_regions))

    partitions = [p for p in all_matches if p.region == target_region]
    return partitions


@dataclass
class ResolvedPartition:
    name: str
    first_lba: int
    last_lba: int
    guid_index: int


def resolve_layout(partitions: list[ScatterPartition], disk_size_bytes: int,
                   sector_size: int) -> list[ResolvedPartition]:
    """Turn scatter entries into concrete first/last LBA ranges for a disk of
    the given total size.

    Rules:
      - Skip entries that just describe the GPT itself (pgpt/sgpt).
      - "Reserved-from-end" entries (addr 0xFFFFxxxx) are placed starting from
        the end of the disk, in order (closest-to-end first).
      - Normal entries are placed at addr // sector_size. An entry marked
        NEEDRESIZE has its end snapped to right before the reserved-from-end
        region.

    The resolved layout is validated for three invariants before being
    returned; any violation raises ValueError so the caller (GPT 重建页 /
    CLI) surfaces an error instead of flashing a corrupt partition table:

      1. No negative LBA — a first_lba < 0 means the layout needs more disk
         than disk_size_bytes provides (reserved-from-end underflow).
      2. No overlap — a.last_lba >= b.first_lba for adjacent partitions means
         scatter addr/size are self-inconsistent; flashing it would produce a
         CRC-valid GPT whose partitions alias each other's data.
      3. No overflow past the end of the disk (last_lba >= total_lba).

    These are hard errors, not warnings: a corrupt GPT is unrecoverable
    without a working preloader, so we refuse to generate/flash it.
    """
    total_lba = disk_size_bytes // sector_size

    reserved_tail: list[ScatterPartition] = []
    normal: list[ScatterPartition] = []
    sgpt_size_lba = 0

    for p in partitions:
        if p.name in ("pgpt", "sgpt"):
            if p.name == "sgpt":
                size_lba = p.partition_size // sector_size
                sgpt_size_lba = size_lba if size_lba else 1
            continue
        if 0xFFFF0000 <= p.linear_start_addr <= 0xFFFFFFFF:
            reserved_tail.append(p)
        else:
            normal.append(p)

    disk_end_lba = total_lba - sgpt_size_lba

    reserved_tail.sort(key=lambda p: p.linear_start_addr)

    resolved: list[ResolvedPartition] = []

    cursor = disk_end_lba
    tail_entries: list[tuple[ScatterPartition, int, int]] = []
    for p in reversed(reserved_tail):
        size_lba = p.partition_size // sector_size
        if size_lba == 0:
            size_lba = 1
        first = cursor - size_lba
        last = cursor - 1
        tail_entries.append((p, first, last))
        cursor = first
    tail_entries.reverse()
    reserved_start_lba = cursor

    normal.sort(key=lambda p: p.linear_start_addr)
    for i, p in enumerate(normal):
        first = p.linear_start_addr // sector_size
        if p.operation_type.upper() == "NEEDRESIZE":
            next_first = (normal[i + 1].linear_start_addr // sector_size
                          if i + 1 < len(normal) else reserved_start_lba)
            last = min(next_first, reserved_start_lba) - 1
        else:
            size_lba = p.partition_size // sector_size
            if size_lba == 0:
                size_lba = 1
            last = first + size_lba - 1
        resolved.append(ResolvedPartition(p.name, first, last, p.raw_index))

    for p, first, last in tail_entries:
        resolved.append(ResolvedPartition(p.name, first, last, p.raw_index))

    resolved.sort(key=lambda r: r.first_lba)

    _validate_layout(resolved, total_lba)
    return resolved


def _validate_layout(resolved: list[ResolvedPartition], total_lba: int) -> None:
    """Raise ValueError if the resolved layout violates a GPT safety invariant.

    Called by resolve_layout() before returning. Three checks, in order of
    severity (all are hard errors — a corrupt GPT can brick the device):

      1. negative LBA      → disk too small for the reserved-from-end region
      2. adjacent overlap  → scatter addr/size self-inconsistent
      3. overflow past end → partition extends beyond the last usable LBA
    """
    for r in resolved:
        if r.first_lba < 0 or r.last_lba < 0:
            raise ValueError(
                f"分区 {r.name} 的 LBA 为负（first={r.first_lba}, "
                f"last={r.last_lba}）：磁盘容量可能小于分区布局所需，"
                f"请确认「磁盘容量」填的是整机实际容量。")
        if r.last_lba >= total_lba:
            raise ValueError(
                f"分区 {r.name} 越界（last_lba={r.last_lba} ≥ 总 LBA "
                f"{total_lba}）：分区大小超出磁盘容量。")
    for a, b in zip(resolved, resolved[1:]):
        if a.last_lba >= b.first_lba:
            raise ValueError(
                f"分区 {a.name}（last_lba={a.last_lba}）与 {b.name}"
                f"（first_lba={b.first_lba}）重叠：scatter 的 "
                f"linear_start_addr / partition_size 不自洽，重建的 GPT "
                f"会导致分区数据互相覆盖。")


def get_reserved_region_sizes(partitions: list[ScatterPartition], sector_size: int
                              ) -> tuple[int | None, int | None]:
    """Return (pgpt_region_lba, sgpt_region_lba) from the scatter's own pgpt/sgpt entries."""
    pgpt_lba = sgpt_lba = None
    for p in partitions:
        if p.name == "pgpt":
            pgpt_lba = max(1, p.partition_size // sector_size)
        elif p.name == "sgpt":
            sgpt_lba = max(1, p.partition_size // sector_size)
    return pgpt_lba, sgpt_lba


def to_scatter(template_path: str, storage: str, pgpt_path: str, sector_size: int) -> ET.ElementTree:
    """Rewrite a template scatter XML's addr/size fields (for the region matching
    `storage`) to reflect the layout found in an actual GPT dump.

    Partitions found in the real GPT but absent from the template are inserted
    as new <partition_index> blocks cloned from the template's "userdata" entry.
    """
    from mtk_gpt.gpt import read_existing_entries

    want_storage_tag = "HW_STORAGE_EMMC" if storage.lower() == "emmc" else "HW_STORAGE_UFS"
    tree = ET.parse(template_path)
    root = tree.getroot()

    all_pi = list(root.iter("partition_index"))

    def field(pi, tag, default=None):
        el = pi.find(tag)
        return el.text.strip() if el is not None and el.text else default

    pgpt_regions = {field(pi, "region") for pi in all_pi
                    if field(pi, "storage") == want_storage_tag
                    and field(pi, "partition_name") == "pgpt"
                    and field(pi, "operation_type", "").upper() == "INVISIBLE"}
    if len(pgpt_regions) != 1:
        raise ValueError(f"Could not uniquely identify target region for storage={storage!r}")
    target_region = next(iter(pgpt_regions))

    def in_target(pi):
        return field(pi, "storage") == want_storage_tag and field(pi, "region") == target_region

    section_pis = [pi for pi in all_pi if in_target(pi)]

    real_entries, _hdr = read_existing_entries(pgpt_path, sector_size)

    template_names = {field(pi, "partition_name") for pi in section_pis}

    for pi in section_pis:
        name = field(pi, "partition_name")
        if name in ("pgpt", "sgpt"):
            continue
        if name not in real_entries:
            continue
        _guid, first, last = real_entries[name]
        op = field(pi, "operation_type", "").upper()

        if op == "RESERVED":
            continue

        addr = first * sector_size
        size = (last - first + 1) * sector_size

        addr_hex = f"0x{addr:X}"
        lsa = pi.find("linear_start_addr")
        if lsa is not None:
            lsa.text = addr_hex
        psa = pi.find("physical_start_addr")
        if psa is not None:
            psa.text = addr_hex

        if op != "NEEDRESIZE":
            ps = pi.find("partition_size")
            if ps is not None:
                ps.text = f"0x{size:X}"

    parent_map = {child: parent for parent in root.iter() for child in parent}
    userdata_pi = next((pi for pi in section_pis if field(pi, "partition_name") == "userdata"), None)
    if userdata_pi is None:
        raise ValueError("Template has no 'userdata' entry in the target region; "
                          "cannot use it as a clone source for new partitions.")
    container = parent_map[userdata_pi]

    existing_indices = []
    for pi in all_pi:
        m = pi.get("name", "")
        if m.startswith("SYS") and m[3:].isdigit():
            existing_indices.append(int(m[3:]))
    next_index = (max(existing_indices) + 1) if existing_indices else 0

    ordered_real = sorted(real_entries.items(), key=lambda kv: kv[1][1])
    new_names_in_order = [n for n, _ in ordered_real if n not in template_names]

    for name in new_names_in_order:
        _guid, first, last = real_entries[name]
        addr = first * sector_size
        size = (last - first + 1) * sector_size

        new_pi = ET.fromstring(ET.tostring(userdata_pi))
        new_pi.set("name", f"SYS{next_index}")
        next_index += 1
        new_pi.find("partition_name").text = name
        new_pi.find("file_name").text = f"{name}.img"
        new_pi.find("linear_start_addr").text = f"0x{addr:X}"
        new_pi.find("physical_start_addr").text = f"0x{addr:X}"
        new_pi.find("partition_size").text = f"0x{size:X}"
        new_pi.find("operation_type").text = "UPDATE"

        pred_name = None
        for n, (_g, f2, l2) in ordered_real:
            if l2 < first and (pred_name is None or f2 > real_entries[pred_name][1]):
                pred_name = n
        pred_pi = next((pi for pi in list(container) if
                         pi.tag == "partition_index" and field(pi, "partition_name") == pred_name),
                        userdata_pi)
        idx = list(container).index(pred_pi)
        container.insert(idx + 1, new_pi)

    try:
        ET.indent(tree, space="  ")
    except AttributeError:
        pass

    return tree
