# -*- coding: utf-8 -*-
"""LK 补丁：内嵌 lkpatcher 对 MTK LK image v2 打 ARM64 针脚。

针脚定义来自 RMX5062/MT6989 的实测交接包（README 见 assets/lk_patch/），
三个针脚：解锁 fastboot / 去警告 / 伪装锁状态，均为字节级替换，不依赖设备。

实现策略：vendored lkpatcher + liblk + pyasn1（vendor/），纯函数调用、不 subprocess；
路径同时兼容源码树与 PyInstaller 冻结环境（_cfg.RES / sys._MEIPASS）。
合规：仅限自有设备与合法维修场景。
"""
import hashlib
import os
import sys
from typing import Optional


def _vendor_dir() -> str:
    """vendored 依赖目录：冻结时在 _MEIPASS/vendor，源码时在 项目根/vendor。"""
    try:
        from . import config as cfg
        res = cfg.RES
    except Exception:
        res = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(res, "vendor")


def _ensure_vendor():
    d = _vendor_dir()
    if d not in sys.path:
        sys.path.insert(0, d)


def patch_def_path() -> str:
    """内置针脚 JSON 路径。"""
    try:
        from . import config as cfg
        res = cfg.RES
    except Exception:
        res = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(res, "assets", "lk_patch", "patches_rmx5062_arm64.json")


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def patch_lk_image(src: str, out: str, patches_json: Optional[str] = None) -> dict:
    """对 LK image 打补丁并写出，返回报告 dict。

    返回字段：
      ok            是否成功写出
      applied       命中的针脚数
      skipped       未命中的针脚数（上游 ARM32 针脚属正常跳过）
      src_sha256    原镜像 sha256
      out_sha256    补丁后镜像 sha256
      message       人类可读结果/失败原因
    """
    _ensure_vendor()
    patches_json = patches_json or patch_def_path()
    result = {
        "ok": False, "applied": 0, "skipped": 0,
        "src_sha256": "", "out_sha256": "", "message": "",
    }
    if not os.path.isfile(src):
        result["message"] = "源文件不存在：%s" % src
        return result
    if not os.path.isfile(patches_json):
        result["message"] = "针脚定义缺失：%s" % patches_json
        return result

    try:
        from lkpatcher.patcher import LkPatcher
        from lkpatcher.config import PatcherConfig

        result["src_sha256"] = sha256_of(src)
        cfg = PatcherConfig()
        cfg.dry_run = False
        cfg.verify_patch = True
        cfg.allow_incomplete = True
        patcher = LkPatcher(src, patches_json, config=cfg)
        patcher.patch(out)

        # 从 patch_report.json 收集命中统计（patcher 自动写出）
        report_path = os.path.splitext(out)[0] + ".patch_report.json"
        if os.path.isfile(report_path):
            import json
            with open(report_path, "r", encoding="utf-8") as f:
                rep = json.load(f)
            result["applied"] = int(rep.get("applied_patches", 0))
            result["skipped"] = int(rep.get("skipped_patches", 0))

        result["out_sha256"] = sha256_of(out)
        result["ok"] = result["out_sha256"] != result["src_sha256"]
        result["message"] = (
            "LK 补丁完成：命中 %d，跳过 %d（上游 ARM32 针脚属正常）\n"
            "SHA256: %s → %s"
            % (result["applied"], result["skipped"],
               result["src_sha256"][:16], result["out_sha256"][:16])
        )
    except Exception as e:
        result["message"] = "LK 补丁失败：%s: %s" % (type(e).__name__, e)
    return result
