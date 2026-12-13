# -*- coding: utf-8 -*-
"""ui.backup 的单测。

覆盖：分区语义分类（group/critical/factory_reset/槽位归一）、safe_filename、
active_slot_from_misc（用真实 misc.bin）、preloader raw 命名、verify_backup 与
match_target 的校验分支。backup.py 不碰设备、不碰 Qt（除 restore 落盘）。
分类错 = 危险分区被默认勾选；校验错 = 恢复时覆盖校验失败仍执行。
"""
import os

import pytest

from ui import backup as bk

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
MISC = os.path.join(FIXTURES, "misc.bin")


# ---------------- 语义分组 group_of ----------------

@pytest.mark.parametrize("name,group", [
    ("nvram", "critical"), ("nvdata", "critical"), ("persist", "critical"),
    ("seccfg", "critical"), ("frp", "critical"), ("misc", "critical"),
    ("oplusreserve2", "critical"), ("otp", "critical"),
    ("boot_a", "boot"), ("vendor_boot_b", "boot"), ("lk", "boot"),
    ("preloader_a", "boot"),
    ("system", "system"), ("vendor", "system"), ("super", "system"),
    ("modem", "modem"), ("md1img", "modem"),
    ("userdata", "userdata"), ("cache", "userdata"),
    ("unknown_part", "other"),
])
def test_group_of(name, group):
    assert bk.group_of(name) == group


def test_group_of_slot_suffix_normalized():
    # _a/_b 槽后缀应归一化到基名再分组
    assert bk.group_of("nvram_a") == "critical"
    assert bk.group_of("boot_b") == "boot"


# ---------------- is_critical / default_selected ----------------

def test_is_critical():
    assert bk.is_critical("nvram")
    assert bk.is_critical("persist")
    assert not bk.is_critical("userdata")
    assert not bk.is_critical("boot_a")


def test_default_selected_covers_critical_and_boot():
    assert bk.default_selected("nvram")          # critical
    assert bk.default_selected("boot_a")         # boot
    assert not bk.default_selected("userdata")   # 用户数据默认不备
    assert not bk.default_selected("system")     # system 默认不备


# ---------------- factory reset ----------------

@pytest.mark.parametrize("name", ["userdata", "userdata_b", "cache", "metadata"])
def test_is_factory_reset(name):
    assert bk.is_factory_reset(name)


def test_persist_not_factory_reset():
    # persist 在 MTK 上存基带/RF 持久数据，绝不当 userdata 处理
    assert not bk.is_factory_reset("persist")


# ---------------- safe_filename ----------------

def test_safe_filename_normal():
    assert bk.safe_filename("boot_a") == "boot_a.bin"


def test_safe_filename_replaces_illegal_chars():
    assert bk.safe_filename("oplusreserve1") == "oplusreserve1.bin"
    assert bk.safe_filename("a/b:c*d") == "a_b_c_d.bin"


def test_safe_filename_empty():
    assert bk.safe_filename("") == "partition.bin"


# ---------------- active_slot_from_misc（真实 misc.bin）----------------

def test_active_slot_from_real_misc():
    # 真机 MT6991 misc.bin @0x800 = "_a"
    slot = bk.active_slot_from_misc(MISC)
    assert slot in ("_a", "_b")


def test_active_slot_misc_a(tmp_path):
    misc = tmp_path / "misc.bin"
    misc.write_bytes(b"\x00" * 0x800 + b"_a")
    assert bk.active_slot_from_misc(str(misc)) == "_a"


def test_active_slot_misc_b(tmp_path):
    misc = tmp_path / "misc.bin"
    misc.write_bytes(b"\x00" * 0x800 + b"_b")
    assert bk.active_slot_from_misc(str(misc)) == "_b"


def test_active_slot_empty_returns_empty(tmp_path):
    misc = tmp_path / "misc.bin"
    misc.write_bytes(b"\x00" * 0x900)      # 全 0 = 无槽位信息
    assert bk.active_slot_from_misc(str(misc)) == ""


# ---------------- preloader raw 命名 ----------------

def test_is_preloader_raw():
    assert bk.is_preloader_raw("preloader_raw_boot1")
    assert not bk.is_preloader_raw("preloader_a")


def test_preloader_raw_boot():
    assert bk.preloader_raw_boot("preloader_raw_boot1") == "boot1"
    assert bk.preloader_raw_boot("preloader_a") == ""


def test_slot2boot_mapping():
    assert bk.SLOT2BOOT["_a"] == "boot1"
    assert bk.SLOT2BOOT["_b"] == "boot2"


# ---------------- sha256_file ----------------

def test_sha256_file(tmp_path):
    f = tmp_path / "x.bin"
    f.write_bytes(b"hello")
    import hashlib
    assert bk.sha256_file(str(f)) == hashlib.sha256(b"hello").hexdigest()


# ---------------- verify_backup ----------------

def _make_backup(tmp_path, sha256, size=None):
    """建一个备份目录：boot_a.bin 内容 b"hello" + manifest。"""
    data = b"hello"
    f = tmp_path / "boot_a.bin"
    f.write_bytes(data)
    import hashlib
    item = bk.BackupItem("boot_a", "boot_a.bin", len(data),
                         sha256 or hashlib.sha256(data).hexdigest())
    return bk.Manifest(items=[item]), tmp_path


def test_verify_backup_ok(tmp_path):
    manifest, directory = _make_backup(tmp_path, sha256=None)
    assert bk.verify_backup(manifest, directory) == []


def test_verify_backup_missing_file(tmp_path):
    manifest, _ = _make_backup(tmp_path, sha256=None)
    (tmp_path / "boot_a.bin").unlink()
    errors = bk.verify_backup(manifest, tmp_path)
    assert any("缺少文件" in e for e in errors)


def test_verify_backup_sha_mismatch(tmp_path):
    manifest, directory = _make_backup(tmp_path, sha256="deadbeef")
    errors = bk.verify_backup(manifest, directory)
    assert any("SHA256" in e for e in errors)


def test_verify_backup_size_mismatch(tmp_path):
    data = b"hello"
    (tmp_path / "boot_a.bin").write_bytes(data)
    import hashlib
    item = bk.BackupItem("boot_a", "boot_a.bin", len(data) + 5,
                         hashlib.sha256(data).hexdigest())
    manifest = bk.Manifest(items=[item])
    errors = bk.verify_backup(manifest, tmp_path)
    assert any("大小不一致" in e for e in errors)


# ---------------- match_target ----------------

def _manifest_with(sector=512, total=1000, guid="AA-BB", model="MT6991"):
    return bk.Manifest(sector_size=sector, total_sectors=total,
                       disk_guid=guid, model=model)


def test_match_target_ok():
    assert bk.match_target(_manifest_with(), {"sector_size": 512,
                                              "total_sectors": 1000,
                                              "disk_guid": "aa-bb",
                                              "model": "mt6991"}) == []


def test_match_target_sector_mismatch():
    errors = bk.match_target(_manifest_with(sector=512),
                             {"sector_size": 4096})
    assert any("扇区" in e for e in errors)


def test_match_target_guid_allzero_skipped():
    # MTK 磁盘 GUID 恒为全 0，应跳过 GUID 校验而非误拒
    m = _manifest_with(guid="00000000-0000-0000-0000-000000000000")
    assert bk.match_target(m, {"disk_guid": "11111111-1111-1111-1111-111111111111"}) == []


def test_match_target_model_mismatch():
    errors = bk.match_target(_manifest_with(model="MT6991"), {"model": "MT6893"})
    assert any("机型" in e for e in errors)
