# -*- coding: utf-8 -*-
"""ui.session 的解析器单测。

fixture 是一份真实的 mtkclient server 日志（tests/fixtures/server.log，MT6991
实机连接 + 读取分区表）。重点验证：设备字段解析、握手重试、进度百分比、GPT
分区表（XML-DA 冒号格式）、以及 clean() 对 ANSI 码的处理。
session.py 不碰设备、不碰 Qt，可完全离线测试。
"""
import os

import pytest

from ui import session as sess

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "server.log")


def _log_text():
    with open(FIXTURE, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _feed_all(kind="connect"):
    s = sess.Session(kind=kind)
    s.feed(_log_text())
    return s


# ---------------- clean() ----------------

def test_clean_strips_ansi():
    assert sess.clean("\x1b[31mStatus\x1b[0m") == "Status"


def test_clean_strips_control_chars():
    assert sess.clean("a\x00b\x08c\x7fd") == "abcd"


def test_clean_keeps_normal_text():
    assert sess.clean("Device detected :)") == "Device detected :)"


# ---------------- 设备字段解析（真实日志行）----------------

def test_chip_parsed():
    s = _feed_all()
    assert s.device["chip"] == "MT6991(Dimensity 9400 Ultra)"


def test_hwcode_parsed():
    s = _feed_all()
    assert s.device["hwcode"] == "0x1357"


def test_hwver_and_swver_parsed():
    s = _feed_all()
    assert s.device["hwver"] == "0xca01"
    assert s.device["swver"] == "0x1"


def test_sbc_daa_parsed():
    s = _feed_all()
    assert s.device["sbc"] == "True"
    assert s.device["daa"] == "True"


def test_mode_parsed():
    s = _feed_all()
    assert s.device["mode"] == "regular"


def test_port_parsed_serial_and_usb():
    s1 = sess.Session(kind="connect")
    evs1 = s1.feed("Detected 0x22d9:0x0006 device at: COM7\n")
    assert s1.device["port"] == "COM7"
    assert {"type": "device", "field": "port", "value": "COM7"} in evs1

    s2 = sess.Session(kind="connect")
    evs2 = s2.feed("Detected MTK serial port (MediaTek PreLoader) at: COM9\n")
    assert s2.device["port"] == "COM9"
    assert {"type": "device", "field": "port", "value": "COM9"} in evs2

    s3 = sess.Session(kind="connect")
    evs3 = s3.feed("Detected USB 0xe8d:0x2000 device\n")
    assert s3.device["port"] == "WinUSB (0xe8d:0x2000)"
    assert {"type": "device", "field": "port", "value": "WinUSB (0xe8d:0x2000)"} in evs3


def test_summary_combines_fields():
    s = _feed_all()
    text = s.summary()
    assert "MT6991" in text
    assert "0x1357" in text


# ---------------- 握手 / 步骤 ----------------

def test_handshake_fail_recorded_as_warning():
    s = _feed_all()
    assert any("握手失败" in w for w in s.warnings)


def test_waiting_recorded_as_warning():
    s = _feed_all()
    assert any("下载模式" in w for w in s.warnings)


def test_connect_steps_all_present():
    s = _feed_all()
    keys = [r["key"] for r in s.step_rows()]
    assert keys == ["handshake", "target", "da1", "da2", "sla", "gpt"]


# ---------------- 进度百分比 ----------------

def test_upload_progress_tracked():
    s = _feed_all()
    # 日志里有 DA 上传进度，最高到 100%
    assert s.progress == 100


def test_progress_event_emitted():
    s = sess.Session(kind="connect")
    events = s.feed("Progress: |████| 42.5% Upload: (0x1/0x2)\n")
    pcts = [e["value"] for e in events if e["type"] == "progress"]
    assert 42 in pcts


def test_progress_not_confused_by_plain_number():
    s = sess.Session()
    events = s.feed("HW code: 0x1357\n")
    assert not [e for e in events if e["type"] == "progress"]


# ---------------- GPT 分区表 ----------------

def test_gpt_partitions_parsed():
    s = _feed_all()
    # 实机 MT6991 共 97 个分区
    assert s.partition_count == 97
    assert "misc" in s.partition_meta
    assert "vbmeta_a" in s.partition_meta


def test_partition_meta_fields():
    s = _feed_all()
    m = s.partition_meta["misc"]
    assert m["offset"] == 0x8000
    assert m["size"] == 0x80000
    assert m["type"] == "EFI_BASIC_DATA"


def test_partition_sizes_recorded():
    s = _feed_all()
    assert s.partition_sizes["misc"] == 0x80000


def test_duplicate_partition_counted_once():
    s = _feed_all()
    # 同名分区第二次出现不再计数
    assert s.partition_count == len(set(s.partitions))


# ---------------- 错误 / 完成 ----------------

def test_da_fail_sets_failed():
    s = sess.Session()
    s.feed("Failed to upload da\n")
    assert s.failed
    assert any("DA 加载失败" in e for e in s.errors)


def test_finish_nonzero_marks_fail():
    s = sess.Session()
    s._set("da2", "running")
    s.finish(rc=1)
    assert s.failed
    assert s.step_map["da2"].status == "fail"


def test_finish_timeout_marks_fail():
    s = sess.Session()
    s._set("handshake", "running")
    s.finish(rc=0, timed_out=True)
    assert s.failed
    assert s.step_map["handshake"].status == "fail"


def test_finish_ok_marks_remaining_ok():
    s = _feed_all()
    s.finish(rc=0)
    assert s.finished_ok
    assert all(r["status"] == "ok" for r in s.step_rows())
