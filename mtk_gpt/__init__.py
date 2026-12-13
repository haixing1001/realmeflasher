# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
mtk-gpt-tool — Build, patch, and inspect MediaTek-style GPT partition tables.

Exposes the key types and functions needed to work programmatically with
MediaTek scatter XML files and GPT images.
"""

from mtk_gpt.scatter import ScatterPartition, ResolvedPartition, parse_scatter, resolve_layout, to_scatter

from mtk_gpt.gpt import (
    GPT_SIGNATURE,
    GPT_REVISION,
    GPT_HEADER_SIZE,
    ENTRY_SIZE,
    NUM_ENTRIES_DEFAULT,
    MTK_TYPE_GUID,
    MTK_GUID_SUFFIX,
    mtk_unique_guid,
    build_entry_bytes,
    build_entries_table,
    build_protective_mbr,
    build_gpt_header,
    make_disk_guid,
    assemble_images,
    generate_gpt_images,
    read_existing_entries,
)

__all__ = [
    "ScatterPartition",
    "ResolvedPartition",
    "parse_scatter",
    "resolve_layout",
    "to_scatter",
    "GPT_SIGNATURE",
    "GPT_REVISION",
    "GPT_HEADER_SIZE",
    "ENTRY_SIZE",
    "NUM_ENTRIES_DEFAULT",
    "MTK_TYPE_GUID",
    "MTK_GUID_SUFFIX",
    "mtk_unique_guid",
    "build_entry_bytes",
    "build_entries_table",
    "build_protective_mbr",
    "build_gpt_header",
    "make_disk_guid",
    "assemble_images",
    "generate_gpt_images",
    "read_existing_entries",
]
