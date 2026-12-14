# -*- coding: utf-8 -*-
"""ui.updater 单元测试（版本解析、最小包选择、SHA256 校验、Zip Slip 防护）。"""
import hashlib
import json
import zipfile

import pytest

from ui import updater


def test_parse_version_and_is_newer():
    assert updater.parse_version("v1.0.1") == (1, 0, 1)
    assert updater.parse_version("v1.0.10") > updater.parse_version("v1.0.2")
    assert updater.is_newer("v1.0.1", "v0.3.0-win-b22") is True
    assert updater.is_newer("v1.0.2", "v1.0.1") is True
    assert updater.is_newer("v1.0.1", "v1.0.1") is False
    assert updater.is_newer("v1.0.1", "v1.0.2") is False


def test_choose_package_prefers_app_delta_when_deps_match():
    local_info = {"tag": "v1.0.1", "deps_hash": "abc123"}
    manifest = {
        "tag": "v1.0.2",
        "deps_hash": "abc123",
        "app_asset": {"name": "iMTKFlasher-app-x64.zip", "url": "https://example.com/app.zip", "size": 5_000_000},
        "full_asset": {"name": "iMTKFlasher-Windows-x64.zip", "url": "https://example.com/full.zip", "size": 110_000_000},
    }
    kind, asset = updater.choose_package(local_info, manifest)
    assert kind == "app"
    assert asset["name"] == "iMTKFlasher-app-x64.zip"


def test_choose_package_falls_back_to_full_when_deps_change_or_missing():
    manifest = {
        "tag": "v1.0.2",
        "deps_hash": "new_hash",
        "app_asset": {"name": "iMTKFlasher-app-x64.zip", "url": "https://example.com/app.zip"},
        "full_asset": {"name": "iMTKFlasher-Windows-x64.zip", "url": "https://example.com/full.zip"},
    }
    kind_diff, asset_diff = updater.choose_package({"deps_hash": "old_hash"}, manifest)
    assert kind_diff == "full"
    assert asset_diff["name"] == "iMTKFlasher-Windows-x64.zip"

    kind_empty, asset_empty = updater.choose_package({"deps_hash": ""}, manifest)
    assert kind_empty == "full"
    assert asset_empty["name"] == "iMTKFlasher-Windows-x64.zip"


def test_verify_sha256(tmp_path):
    f = tmp_path / "sample.bin"
    payload = b"iMTKFlasher update payload"
    f.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    assert updater.verify_sha256(str(f), digest) is True
    assert updater.verify_sha256(str(f), digest.upper()) is True
    assert updater.verify_sha256(str(f), "0" * 64) is False
    assert updater.verify_sha256(str(f), "") is False


def test_extract_staging_valid_and_wrapper_unwrap(tmp_path):
    zip_path = tmp_path / "pkg.zip"
    staging = tmp_path / "staging"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("MTKFlasher/MTKFlasher.exe", b"EXE")
        zf.writestr("MTKFlasher/_internal/version.json", b'{"tag":"v1.0.2"}')

    extracted = updater.extract_staging(str(zip_path), str(staging))
    assert "MTKFlasher.exe" in extracted
    assert "_internal/version.json" in extracted
    assert (staging / "MTKFlasher.exe").read_bytes() == b"EXE"
    assert json.loads((staging / "_internal" / "version.json").read_text())["tag"] == "v1.0.2"


def test_extract_staging_preserves_internal_for_delta_without_exe(tmp_path):
    zip_path = tmp_path / "delta.zip"
    staging = tmp_path / "staging"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("_internal/version.json", b'{"tag":"v1.0.2"}')

    extracted = updater.extract_staging(str(zip_path), str(staging))
    assert extracted == ["_internal/version.json"]
    assert (staging / "_internal" / "version.json").is_file()


@pytest.mark.parametrize(
    "bad_entry",
    [
        "../evil.txt",
        "_internal/../../evil.txt",
        "/etc/passwd",
        "C:/Windows/evil.dll",
        "C:\\evil.dll",
    ],
)
def test_extract_staging_rejects_zip_slip(tmp_path, bad_entry):
    zip_path = tmp_path / "bad.zip"
    staging = tmp_path / "staging"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(bad_entry, b"pwn")

    with pytest.raises(ValueError):
        updater.extract_staging(str(zip_path), str(staging))


def test_local_version_info_reads_version_json(tmp_path, monkeypatch):
    ver_file = tmp_path / "version.json"
    ver_file.write_text(
        json.dumps({"app": "iMTKFlasher", "version": "1.0.5", "tag": "v1.0.5", "deps_hash": "deadbeef"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(updater, "_version_json_candidates", lambda: [str(ver_file)])
    info = updater.local_version_info()
    assert info["tag"] == "v1.0.5"
    assert info["deps_hash"] == "deadbeef"
    assert info["source"] == "version.json"
    assert updater.local_version_display() == "v1.0.5"


def test_normalize_release_to_manifest_fallback():
    rel = {
        "tag_name": "v1.0.3",
        "body": "bugfix",
        "html_url": "https://github.com/haixing1001/realmeflasher/releases/tag/v1.0.3",
        "assets": [
            {
                "name": "iMTKFlasher-Windows-x64.zip",
                "browser_download_url": "https://example.com/full.zip",
                "size": 123456,
                "digest": "sha256:abcdef01",
            }
        ],
    }
    manifest = updater.normalize_release_to_manifest(rel)
    assert manifest["tag"] == "v1.0.3"
    assert manifest["full_asset"]["sha256"] == "abcdef01"
    assert manifest["notes"] == "bugfix"
