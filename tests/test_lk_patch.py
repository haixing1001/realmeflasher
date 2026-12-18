# -*- coding: utf-8 -*-
"""ui.lk_patch 的单测。

覆盖：入参校验（源文件/针脚定义缺失）、重签后大小归一化辅助函数。
真实 LK 镜像的补丁+重签流程依赖具体固件镜像，不在离线单测里跑。
"""
import os

from ui import lk_patch


def test_missing_source(tmp_path):
    rep = lk_patch.patch_lk_image(
        str(tmp_path / "nope.bin"), str(tmp_path / "out.bin"))
    assert rep["ok"] is False
    assert "源文件不存在" in rep["message"]


def test_missing_patch_def(tmp_path):
    src = tmp_path / "lk.bin"
    src.write_bytes(b"\x00" * 16)
    rep = lk_patch.patch_lk_image(
        str(src), str(tmp_path / "out.bin"),
        patches_json=str(tmp_path / "missing.json"))
    assert rep["ok"] is False
    assert "针脚定义缺失" in rep["message"]


def test_normalize_size_pads(tmp_path):
    p = tmp_path / "img.bin"
    p.write_bytes(b"abc")
    lk_patch._normalize_output_size(str(p), 5)
    assert p.read_bytes() == b"abc\x00\x00"


def test_normalize_size_trims_zero_tail(tmp_path):
    p = tmp_path / "img.bin"
    p.write_bytes(b"abc\x00\x00\x00")
    lk_patch._normalize_output_size(str(p), 5)
    assert p.read_bytes() == b"abc\x00\x00"


def test_normalize_size_rejects_nonzero_overflow(tmp_path):
    p = tmp_path / "img.bin"
    p.write_bytes(b"abcdef")
    try:
        lk_patch._normalize_output_size(str(p), 4)
    except ValueError:
        pass
    else:
        raise AssertionError("非零溢出应当拒绝裁剪")
    assert p.read_bytes() == b"abcdef"