# -*- coding: utf-8 -*-
"""ui.sparse 的单测。

expand() 支持四种 chunk（RAW/FILL/DONT_CARE/CRC32）与多种错误分支，
用构造的字节级 sparse 镜像逐个覆盖。is_sparse 用真实 super.img + 伪文件验证。
sparse.py 不碰设备、不碰 Qt。展开结果错 = 刷进分区的是元数据而非数据。
"""
import os
import struct

import pytest

from ui import sparse


MAGIC = sparse.MAGIC


# ---------------- 构造 sparse 字节的助手 ----------------

def _header(total_blks, total_chunks, blk=512):
    return struct.pack("<IHHHHIIII", MAGIC, 1, 0, 28, 12, blk,
                       total_blks, total_chunks, 0)


def _chunk(ctype, cblocks, payload=b""):
    # chunk 头: type, reserved(2), cblocks(4), total(4=12+payload)
    return struct.pack("<HHII", ctype, 0, cblocks, 12 + len(payload)) + payload


def _raw_chunk(data):
    blk = 512
    cblocks = len(data) // blk
    return _chunk(sparse.CHUNK_RAW, cblocks, data)


def _fill_chunk(fill4, blocks):
    return _chunk(sparse.CHUNK_FILL, blocks, fill4)


def _dontcare_chunk(blocks):
    return (sparse.CHUNK_DONT_CARE, blocks, b"")


def _crc_chunk():
    return (sparse.CHUNK_CRC32, 0, b"")


def _image(chunks, blk=512):
    total_blks = sum(c[1] for c in chunks)
    out = _header(total_blks, len(chunks), blk)
    for ctype, cblocks, payload in chunks:
        out += _chunk(ctype, cblocks, payload)
    return out


# ---------------- is_sparse ----------------

def test_is_sparse_rejects_raw(tmp_path):
    raw = tmp_path / "raw.img"
    raw.write_bytes(b"\x00" * 1024)
    assert sparse.is_sparse(str(raw)) is False


def test_is_sparse_missing_file_false(tmp_path):
    assert sparse.is_sparse(str(tmp_path / "nope.img")) is False


def test_is_sparse_short_file_false(tmp_path):
    short = tmp_path / "short.bin"
    short.write_bytes(b"\x00\x01\x02")   # 不足 4 字节
    assert sparse.is_sparse(str(short)) is False


def test_is_sparse_magic_only_true(tmp_path):
    # 仅 4 字节魔数也应判为 sparse（is_sparse 只读前 4 字节）
    f = tmp_path / "magic.bin"
    f.write_bytes(struct.pack("<I", sparse.MAGIC))
    assert sparse.is_sparse(str(f)) is True


# ---------------- expand: 各 chunk 类型 ----------------

def test_expand_raw_chunk(tmp_path):
    payload = bytes(range(256)) * 2        # 512 字节 = 1 block
    src = tmp_path / "s.img"
    src.write_bytes(_image([(sparse.CHUNK_RAW, 1, payload)]))
    dst = tmp_path / "out.img"
    sparse.expand(str(src), str(dst))
    assert dst.read_bytes() == payload


def test_expand_fill_chunk(tmp_path):
    fill = b"\xde\xad\xbe\xef"
    src = tmp_path / "s.img"
    src.write_bytes(_image([(sparse.CHUNK_FILL, 4, fill)]))   # 4 blocks
    dst = tmp_path / "out.img"
    sparse.expand(str(src), str(dst))
    assert dst.read_bytes() == fill * 4 * (512 // 4)


def test_expand_dontcare_chunk_zeroes(tmp_path):
    src = tmp_path / "s.img"
    src.write_bytes(_image([_dontcare_chunk(2)]))
    dst = tmp_path / "out.img"
    sparse.expand(str(src), str(dst))
    assert dst.read_bytes() == b"\x00" * (2 * 512)


def test_expand_crc_chunk_writes_nothing(tmp_path):
    src = tmp_path / "s.img"
    src.write_bytes(_image([_crc_chunk()]))
    dst = tmp_path / "out.img"
    sparse.expand(str(src), str(dst))
    assert dst.read_bytes() == b""


def test_expand_multiple_chunks_concatenate(tmp_path):
    raw = b"ABCD" * 128                     # 512
    chunks = [
        (sparse.CHUNK_RAW, 1, raw),
        (sparse.CHUNK_FILL, 1, b"\x01\x02\x03\x04"),
        _dontcare_chunk(1),
    ]
    src = tmp_path / "s.img"
    src.write_bytes(_image(chunks))
    dst = tmp_path / "out.img"
    sparse.expand(str(src), str(dst))
    assert dst.read_bytes() == raw + b"\x01\x02\x03\x04" * 128 + b"\x00" * 512


# ---------------- expand: 错误分支 ----------------

def test_expand_bad_magic_raises(tmp_path):
    src = tmp_path / "s.img"
    src.write_bytes(struct.pack("<I", 0x12345678) + b"\x00" * 64)
    with pytest.raises(sparse.SparseError, match="不是 Android sparse"):
        sparse.expand(str(src), str(tmp_path / "o.img"))


def test_expand_truncated_chunk_raises(tmp_path):
    src = tmp_path / "s.img"
    # 完整 28 字节头（声明 1 chunk）+ 只有 5 字节的 chunk 头 -> 读 chunk 头截断
    src.write_bytes(_header(1, 1, 512) + b"\xc1\x00\x00")
    with pytest.raises(sparse.SparseError, match="截断"):
        sparse.expand(str(src), str(tmp_path / "o.img"))


def test_expand_bad_block_size_raises(tmp_path):
    src = tmp_path / "s.img"
    # block size 0 -> 异常
    src.write_bytes(struct.pack("<IHHHHIIII", MAGIC, 1, 0, 28, 12, 0, 0, 0, 0))
    with pytest.raises(sparse.SparseError, match="block size"):
        sparse.expand(str(src), str(tmp_path / "o.img"))


def test_expand_oversize_block_raises(tmp_path):
    src = tmp_path / "s.img"
    big = 17 * 1024 * 1024                 # 超过 16MB 上限
    src.write_bytes(struct.pack("<IHHHHIIII", MAGIC, 1, 0, 28, 12, big, 0, 0, 0))
    with pytest.raises(sparse.SparseError, match="block size"):
        sparse.expand(str(src), str(tmp_path / "o.img"))


def test_expand_unknown_chunk_raises(tmp_path):
    src = tmp_path / "s.img"
    bad = struct.pack("<HHII", 0xCAFF, 0, 0, 12)     # 未知 type
    src.write_bytes(_header(0, 1) + bad)
    with pytest.raises(sparse.SparseError, match="未知 sparse chunk"):
        sparse.expand(str(src), str(tmp_path / "o.img"))


def test_expand_total_blocks_mismatch_raises(tmp_path):
    src = tmp_path / "s.img"
    # 声明 total_blks=10，但实际只写 1 块
    out = _header(10, 1, 512) + _raw_chunk(b"ABCD" * 128)
    src.write_bytes(out)
    with pytest.raises(sparse.SparseError, match="总块数不一致"):
        sparse.expand(str(src), str(tmp_path / "o.img"))


def test_expand_raw_length_mismatch_raises(tmp_path):
    src = tmp_path / "s.img"
    # RAW chunk 声明 2 blocks 但 payload 只有 1 block
    src.write_bytes(_header(2, 1) + _chunk(sparse.CHUNK_RAW, 2, b"ABCD" * 128))
    with pytest.raises(sparse.SparseError, match="RAW 长度异常"):
        sparse.expand(str(src), str(tmp_path / "o.img"))
