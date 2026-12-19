# -*- coding: utf-8 -*-
"""LK 补丁：内嵌 lkpatcher 对 MTK LK image v2 打 ARM64 针脚。

RMX5062 / MT6989（542 版 LK 实测）只保留两个功能：
  spoof_lock       伪回锁：cmdline 写 androidboot.vbmeta.device_state=locked，
                   androidboot/oplusboot 的 verifiedbootstate 由 orange 改走 green
  remove_warnings  去黄字：Orange State 警告函数（打印三行 + 睡 5s）直接返回
改过的 lk 分区哈希已变，打完针脚后必须用 cert bypass(override) 重签 cert2，
否则 preloader 校验失败会反复重启、进不了 fastboot。542 实测重签后镜像比源大 80B
（cert2 加长、后续分区后移，尾部是真实证书数据不能裁），刷入正常。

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


def _normalize_output_size(path: str, target_size: int) -> None:
    """把重签后的镜像裁剪/补齐回原镜像大小。

    cert_bypass 会加长 cert2（override 约 +80 字节），_rebuild_contents 后
    后续分区整体后移，文件末尾的零填充也跟着变长，可能超出原 LK 分区大小。
    这里只允许裁剪全零尾部，保证输出与源镜像等大、可直接刷入 LK 分区。
    """
    with open(path, "rb") as f:
        data = f.read()
    if len(data) == target_size:
        return
    if len(data) > target_size:
        tail = data[target_size:]
        if any(tail):
            raise ValueError(
                "重签后镜像比源镜像大 %d 字节且尾部非零，拒绝裁剪"
                % (len(data) - target_size)
            )
        data = data[:target_size]
    else:
        data = data + b"\x00" * (target_size - len(data))
    with open(path, "wb") as f:
        f.write(data)


def _cert_status(path: str) -> dict:
    """读取镜像各分区的 cert2 校验状态：True=原证书匹配，None=已 bypass，False=不匹配。"""
    _ensure_vendor()
    from liblk.image import LkImage

    im = LkImage(path)
    return {name: part.matches_cert2() for name, part in im.partitions.items()}


def patch_lk_image(src: str, out: str, patches_json: Optional[str] = None,
                   resign: bool = True, cert_bypass: str = "override") -> dict:
    """对 LK image 打补丁、重签证书并写出，返回报告 dict。

    参数：
      resign        是否在打针后重签被修改分区的 cert2（默认 True，必须开启否则无法启动）
      cert_bypass   cert_bypass 策略："override"（默认）或 "wrap"

    返回字段：
      ok            是否成功写出（且证书校验通过）
      applied       命中的针脚数
      skipped       未命中的针脚数（上游 ARM32 针脚属正常跳过）
      resigned      被重签证书的分区名列表
      cert_status   各分区重签后的 cert2 状态
      src_sha256    原镜像 sha256
      out_sha256    补丁后镜像 sha256
      message       人类可读结果/失败原因
    """
    _ensure_vendor()
    patches_json = patches_json or patch_def_path()
    result = {
        "ok": False, "applied": 0, "skipped": 0,
        "resigned": [], "cert_status": {},
        "src_sha256": "", "out_sha256": "", "message": "",
    }
    if not os.path.isfile(src):
        result["message"] = "源文件不存在：%s" % src
        return result
    if not os.path.isfile(patches_json):
        result["message"] = "针脚定义缺失：%s" % patches_json
        return result

    def _discard_output():
        """失败时删除未完成/未重签的产物，避免用户误刷。"""
        for p in (out, os.path.splitext(out)[0] + ".patch_report.json"):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass

    try:
        from lkpatcher.patcher import LkPatcher
        from lkpatcher.config import PatcherConfig

        src_size = os.path.getsize(src)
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

        if result["applied"] <= 0:
            _discard_output()
            result["message"] = "LK 补丁失败：没有命中任何针脚（镜像版本不匹配？）"
            return result

        # 关键步骤：重签被修改分区的 cert2，否则 preloader 验签失败 → 无限重启
        if resign:
            from lkpatcher.cert_bypass import CertBypassMode

            try:
                mode = CertBypassMode(cert_bypass)
            except ValueError:
                raise ValueError("未知的 cert_bypass 策略：%s" % cert_bypass)
            signed = patcher.apply_cert_bypass(mode)
            if not signed:
                raise RuntimeError("cert_bypass 未重签任何分区（补丁未落在带证书的分区？）")
            patcher.image.save(out)
            # override 会把 lk 的 cert2 加长（542 实测 +90B），后续分区整体后移 +80B。
            # 542 原镜像文件尾紧贴最后一个 cert2（无零填充），所以 oversized 尾部是真实证书数据，
            # 不能裁剪；只有纯零填充的镜像才裁回源大小，其余保留 +80B 输出（真机 fastboot 可正常刷入）。
            try:
                _normalize_output_size(out, src_size)
            except ValueError:
                pass
            result["resigned"] = list(signed)

        # 重签后校验：不允许残留任何 cert2 不匹配的分区
        status = _cert_status(out)
        result["cert_status"] = status
        bad = [k for k, v in status.items() if v is False]
        if bad:
            _discard_output()
            result["message"] = (
                "LK 补丁失败：以下分区证书仍不匹配（刷入会无限重启）：%s"
                % ", ".join(bad)
            )
            return result

        result["out_sha256"] = sha256_of(out)
        # 重签后体积可 >= 源镜像（542 实测 +80B），只要不变小且哈希变化即可
        result["ok"] = (result["out_sha256"] != result["src_sha256"]
                        and os.path.getsize(out) >= src_size)
        if not result["ok"]:
            _discard_output()
            result["message"] = "LK 补丁失败：输出与源镜像相同或大小异常"
            return result
        result["message"] = (
            "LK 补丁完成：命中 %d，跳过 %d（上游 ARM32 针脚属正常），"
            "证书已重签：%s\nSHA256: %s → %s"
            % (result["applied"], result["skipped"],
               ", ".join(result["resigned"]) or "无",
               result["src_sha256"][:16], result["out_sha256"][:16])
        )
    except Exception as e:
        _discard_output()
        result["message"] = "LK 补丁失败：%s: %s" % (type(e).__name__, e)
    return result