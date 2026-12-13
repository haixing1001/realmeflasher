# -*- coding: utf-8 -*-
"""ui.config 的单测。

覆盖：DA/Auth 自动探测的优先级与模糊匹配、ensure_dirs 的建目录与幂等、
源码模式下的路径不变量（WORK 在 BASE 下、LOADER_DIR 指向 vendored Loader）。
冻结分支（data 定位到 exe 旁、资源走 _MEIPASS）用 importlib.reload 单独验证。
config.py 不碰设备、不碰 Qt。
"""
import importlib
import os
import sys

import pytest

from ui import config


# ---------------- 源码模式路径不变量 ----------------

def test_base_is_project_root():
    # BASE = ui/config.py 上两级 = 项目根（含 main.py、mtk.py）
    assert os.path.isfile(os.path.join(config.BASE, "main.py"))
    assert os.path.isfile(os.path.join(config.BASE, "mtk.py"))


def test_work_under_base():
    assert config.WORK == os.path.join(config.BASE, "data")
    assert config.DIR_READ == os.path.join(config.WORK, "read")
    assert config.DIR_LOG == os.path.join(config.WORK, "logs")


def test_source_mode_res_eq_base():
    # 非冻结时 RES == BASE（资源就在源码树里）
    if getattr(sys, "frozen", False):
        pytest.skip("冻结环境下源码路径不变量不适用")
    assert config.RES == config.BASE


def test_loader_dir_points_to_vendored():
    assert config.LOADER_DIR == os.path.join(config.RES, "mtkclient", "Loader")


def test_mtk_py_points_to_engine():
    assert config.MTK_PY == os.path.join(config.RES, "mtk.py")


# ---------------- ensure_dirs ----------------

def test_ensure_dirs_creates_all(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORK", str(tmp_path / "data"))
    monkeypatch.setattr(config, "DIR_READ", str(tmp_path / "data" / "read"))
    monkeypatch.setattr(config, "DIR_LOG", str(tmp_path / "data" / "logs"))
    config.ensure_dirs()
    assert os.path.isdir(config.WORK)
    assert os.path.isdir(config.DIR_READ)
    assert os.path.isdir(config.DIR_LOG)


def test_ensure_dirs_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORK", str(tmp_path / "data"))
    monkeypatch.setattr(config, "DIR_READ", str(tmp_path / "data" / "read"))
    monkeypatch.setattr(config, "DIR_LOG", str(tmp_path / "data" / "logs"))
    config.ensure_dirs()
    config.ensure_dirs()      # 重复调用不报错
    assert os.path.isdir(config.WORK)


# ---------------- autodetect_da / autodetect_auth ----------------

@pytest.fixture
def loader_dir(tmp_path, monkeypatch):
    """造一个临时 Loader 目录，把 config.LOADER_DIR 指过去。"""
    d = tmp_path / "Loader"
    d.mkdir()
    monkeypatch.setattr(config, "LOADER_DIR", str(d))
    return d


def test_autodetect_da_prefers_oplus(loader_dir):
    (loader_dir / "AllInOne_DA.bin").write_bytes(b"x")
    (loader_dir / "OPLUS_DA_mt6991.bin").write_bytes(b"x")
    # OPLUS 优先于 AllInOne
    assert config.autodetect_da().endswith("OPLUS_DA_mt6991.bin")


def test_autodetect_da_falls_back_to_allinone(loader_dir):
    (loader_dir / "MTK_DA_V6.bin").write_bytes(b"x")
    (loader_dir / "AllInOne_DA_2625.bin").write_bytes(b"x")
    assert config.autodetect_da().endswith("AllInOne_DA_2625.bin")


def test_autodetect_da_case_insensitive(loader_dir):
    (loader_dir / "oplus_da_mt6893.bin").write_bytes(b"x")
    assert config.autodetect_da().endswith("oplus_da_mt6893.bin")


def test_autodetect_da_none_matches_returns_empty(loader_dir):
    (loader_dir / "unrelated.bin").write_bytes(b"x")
    assert config.autodetect_da() == ""


def test_autodetect_da_missing_dir_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOADER_DIR", str(tmp_path / "nope"))
    assert config.autodetect_da() == ""


def test_autodetect_auth_finds_auth(loader_dir):
    (loader_dir / "OPLUS_mt6991.auth").write_bytes(b"x")
    (loader_dir / "OPLUS_DA_mt6991.bin").write_bytes(b"x")
    assert config.autodetect_auth().endswith("OPLUS_mt6991.auth")


def test_autodetect_auth_prefers_mt6991_over_other_auth(loader_dir):
    (loader_dir / "AAA_other.auth").write_bytes(b"x")
    (loader_dir / "OPLUS_mt6991.auth").write_bytes(b"x")
    assert config.autodetect_auth().endswith("OPLUS_mt6991.auth")


def test_autodetect_auth_none_returns_empty(loader_dir):
    (loader_dir / "DA.bin").write_bytes(b"x")
    assert config.autodetect_auth() == ""


def test_resolve_preset_oppo_mt6989_preloader_clears_auth(loader_dir):
    (loader_dir / "OPPO_MT6989_DA_2023.bin").write_bytes(b"da")
    (loader_dir / "OPPO_MT6989_BROM.auth").write_bytes(b"auth")
    p = config.resolve_preset("oppo_mt6989_pl_2023")
    assert p is not None
    assert p["da"].endswith("OPPO_MT6989_DA_2023.bin")
    assert p["auth"] == ""
    assert p["mode"] == "com"
    assert p["skip_meid"] is True


def test_resolve_preset_oppo_mt6989_brom_includes_auth(loader_dir):
    (loader_dir / "OPPO_MT6989_DA_2023.bin").write_bytes(b"da")
    (loader_dir / "OPPO_MT6989_BROM.auth").write_bytes(b"auth")
    p = config.resolve_preset("oppo_mt6989_brom")
    assert p is not None
    assert p["da"].endswith("OPPO_MT6989_DA_2023.bin")
    assert p["auth"].endswith("OPPO_MT6989_BROM.auth")
    assert p["mode"] == "com"


def test_resolve_preset_unknown_returns_none():
    assert config.resolve_preset("nonexistent_preset") is None


def test_autodetect_skips_directories(loader_dir):
    # 同名目录不应被当成文件命中
    (loader_dir / "OPLUS_DA_dir.bin").mkdir()
    assert config.autodetect_da() == ""


# ---------------- 冻结分支（importlib.reload 验证 data 定位到 exe 旁）----------------

def test_frozen_branch_resolves_data_next_to_exe(tmp_path, monkeypatch):
    """模拟冻结：sys.frozen=True + 伪造 sys.executable/_MEIPASS，重载后 data 应在 exe 旁。"""
    fake_exe_dir = tmp_path / "app"
    fake_exe_dir.mkdir()
    internal = fake_exe_dir / "_internal"
    internal.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe_dir / "MTKFlasher.exe"))
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)

    reloaded = importlib.reload(config)
    try:
        # data 在 exe 旁（不在 _internal 缓存里）
        assert reloaded.BASE == str(fake_exe_dir)
        assert reloaded.WORK == str(fake_exe_dir / "data")
        # 只读资源走 _MEIPASS
        assert reloaded.RES == str(internal)
        assert reloaded.LOADER_DIR == str(internal / "mtkclient" / "Loader")
        # 冻结下 PYTHON_EXE 指向 _MEIPASS 根的 python
        expected_py = "python.exe" if os.name == "nt" else "python"
        assert reloaded.PYTHON_EXE == str(internal / expected_py)
    finally:
        importlib.reload(config)      # 恢复源码模式，避免污染其它测试
