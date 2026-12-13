# -*- coding: utf-8 -*-
"""ui.flash_plan 的集成测试。

用一份真实的 ColorOS MT6991 深刷包做 fixture（含 scatter.xml + 66 个镜像 +
super.img）。包路径通过环境变量 MTKFLASHER_PKG 指定；未设置或路径不存在时
相关测试 skip（不伪造数据，保证断言贴合真实 scatter/镜像）。
flash_plan 不碰设备、不碰 Qt，可完全离线测试。
"""
import os

import pytest

from ui import flash_plan as fp

PKG = os.environ.get("MTKFLASHER_PKG", "")

needs_pkg = pytest.mark.skipif(
    not os.path.isdir(PKG), reason="未设置 MTKFLASHER_PKG 或深刷包路径不存在")


# ---------------- preflight：boot 区容量硬校验（H2 回归）----------------
# boot 区（preloader）走 wo 0x0 / w --parttype boot1 裸写，引擎不 clamp 到引导区
# 实际容量，镜像超过引导区大小会溢出覆盖相邻存储 => 硬砖。故 preflight 必须把它
# 当硬错误（errors，拒绝刷写），而非 warnings。这两条不依赖真机包，可离线跑。

def _boot_item(tmp_path, size, name="preloader_a", parttype="boot1"):
    """构造一个已勾选的 boot 区 FlashItem，镜像为 size 字节的临时文件。"""
    img = tmp_path / ("%s.bin" % name)
    img.write_bytes(b"x" * size)
    it = fp.FlashItem(name, str(img), 0x500000, False, parttype, "", set())
    it.selected = True
    return it


def test_preflight_rejects_oversize_boot_image(tmp_path):
    # 镜像 4MB+1 字节 > 引导区容量（backup.PRELOADER_REGION_SIZE）→ 硬错误拒绝
    from ui import backup as bk
    it = _boot_item(tmp_path, bk.PRELOADER_REGION_SIZE + 1)
    errors, _warns = fp.preflight([it])
    assert any("超过引导区容量" in e for e in errors), errors


def test_preflight_allows_fitting_boot_image(tmp_path):
    # 1MB 镜像在 4MB 引导区内 → 不报 boot 容量错误
    it = _boot_item(tmp_path, 0x100000)
    errors, _warns = fp.preflight([it])
    assert not any("引导区" in e for e in errors), errors


def test_preflight_boot_check_applies_to_both_slots(tmp_path):
    # boot1 / boot2 两条槽都要校验（每个槽独立引导区，超限各自拒绝）
    from ui import backup as bk
    a = _boot_item(tmp_path, bk.PRELOADER_REGION_SIZE + 1, "preloader_a", "boot1")
    b = _boot_item(tmp_path, bk.PRELOADER_REGION_SIZE + 1, "preloader_b", "boot2")
    errors, _warns = fp.preflight([a, b])
    assert sum("超过引导区容量" in e for e in errors) == 2


@needs_pkg
def test_find_scatter_locates_xml():
    path = fp.find_scatter(PKG)
    assert path and os.path.isfile(path)
    assert path.endswith(".xml")


@needs_pkg
def test_build_plan_returns_items_and_warnings():
    items, warnings = fp.build_plan(PKG, storage="ufs")
    assert items, "应至少解析出可刷分区"
    assert isinstance(warnings, list)


@needs_pkg
def test_build_plan_items_have_images():
    items, _ = fp.build_plan(PKG, storage="ufs")
    # build_plan 只保留能定位到镜像的分区
    for it in items:
        assert it.image, f"{it.name} 缺镜像"


@needs_pkg
def test_dangerous_partitions_not_selected():
    items, _ = fp.build_plan(PKG, storage="ufs")
    by_name = {it.name: it for it in items}
    # userdata 刷写会清用户数据；oplusreserve2 是一机一码防回滚 —— 默认必须不勾
    for name in ("userdata", "oplusreserve2"):
        if name in by_name:
            assert by_name[name].selected is False, f"{name} 应默认不勾"
            assert by_name[name].danger


@needs_pkg
def test_sparse_images_not_selected():
    items, _ = fp.build_plan(PKG, storage="ufs")
    for it in items:
        if it.sparse:
            assert it.selected is False, f"sparse 镜像 {it.name} 应默认不勾"


@needs_pkg
def test_preloader_items_carry_parttype():
    items, _ = fp.build_plan(PKG, storage="ufs")
    pre = [it for it in items if it.name.startswith("preloader")]
    assert pre, "应有 preloader 引导项"
    for it in pre:
        assert it.parttype in ("boot1", "boot2"), f"{it.name} 应带 boot 区 parttype"
        assert it.selected is False, "preloader 默认不勾（刷错硬砖）"


@needs_pkg
def test_super_item_defaults_unselected():
    items, _ = fp.build_plan(PKG, storage="ufs")
    sup = [it for it in items if it.name == fp.SUPER_NAME]
    assert sup, "应有 super 容器项"
    assert sup[0].selected is False
    assert sup[0].group == "super"


@needs_pkg
def test_ab_slots_present():
    items, _ = fp.build_plan(PKG, storage="ufs")
    names = {it.name for it in items}
    # MT6991 是 A/B 槽设备
    assert any(n.endswith("_a") for n in names)


@needs_pkg
def test_preflight_rejects_missing_image():
    from ui.flash_plan import FlashItem
    missing = FlashItem("ghost", os.path.join(PKG, "IMAGES", "nope.img"),
                        0x1000, False, None, "", set())
    missing.selected = True
    errors, _ = fp.preflight([missing])
    assert any("镜像不存在" in e for e in errors)


@needs_pkg
def test_preflight_rejects_sparse_selected():
    from ui.flash_plan import FlashItem
    sparse = FlashItem("sparse_part", os.path.join(PKG, "IMAGES", "super.img"),
                       0x1000, True, None, "", set())
    sparse.selected = True
    errors, _ = fp.preflight([sparse])
    assert any("sparse" in e for e in errors)


@needs_pkg
def test_preflight_unselected_items_ignored():
    from ui.flash_plan import FlashItem
    ghost = FlashItem("ghost", os.path.join(PKG, "IMAGES", "nope.img"),
                      0x1000, False, None, "", set())
    ghost.selected = False       # 未勾选 -> 不参与校验
    errors, _ = fp.preflight([ghost])
    assert errors == []


@needs_pkg
def test_backup_covers_slot_aware():
    # 备份记 boot_a，待刷分区是 boot（无后缀）-> 槽位感知匹配应判为已覆盖
    assert fp.backup_covers("boot", ["boot_a", "vbmeta_a"])
    assert fp.backup_covers("boot_a", ["boot_a"])
    assert not fp.backup_covers("system", ["boot_a"])
