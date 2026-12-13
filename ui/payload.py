# -*- coding: utf-8 -*-
"""payload.bin 解包：对 vendored payload_dumper 的进程内薄封装（纯逻辑，不碰 Qt）。

输入支持三种（payload_dumper 自动识别前两种）：
    - 独立 payload.bin
    - 含 payload.bin 的 ZIP（OTA 包）
    - http(s):// 远程 URL（走 HttpRangeFileMTIO 边下边解，需服务器支持 Range 请求；
      可带自定义请求头，用于鉴权下载链接）
解包 / 列表都在进程内跑 Dumper，进度经 progress_cb 回调（供 GUI 画真进度条），
中止走 Dumper.cancel() 协作式取消。

httpx 仅 URL 模式需要，做成可选依赖：本地文件路径无需安装；未装时调用方
（GUI）应先用 httpx_available() 判断并置灰 URL 模式，这里也会兜底抛 PayloadError。
"""
import os

from payload_dumper import mtio, http_file
from payload_dumper.dumper import Dumper


class PayloadError(Exception):
    pass


def is_url(source):
    """判断输入是远程 URL（http/https）还是本地路径。"""
    s = str(source or "").strip()
    return s.startswith("http://") or s.startswith("https://")


def httpx_available():
    """URL 模式依赖 httpx；未安装时返回 False（GUI 据此置灰 URL 模式）。"""
    try:
        import httpx  # noqa: F401
        return True
    except Exception:
        return False


def parse_headers(text):
    """把多行 "Key: Value" 文本解析成 dict。

    每行一条，冒号分隔；空行 / 无冒号的行忽略。返回 {} = 不带自定义头。
    纯逻辑、可单测。
    """
    headers = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key:
            headers[key] = value
    return headers


def _open_source(source, headers=None):
    """按输入类型打开数据源：URL → HttpRangeFileMTIO；本地 → MTFile。

    headers 仅 URL 生效。返回打开的 MTIOBase，调用方负责 close()。
    """
    if is_url(source):
        if not httpx_available():
            raise PayloadError(
                "URL 模式需要 httpx：请先 `uv pip install httpx`（或 pip install httpx）。")
        return http_file.HttpRangeFileMTIO(str(source).strip(), headers=headers or None)
    if not os.path.isfile(source):
        raise PayloadError("payload 文件不存在：%s" % source)
    return mtio.MTFile(source, "r")


def scan(source, headers=None):
    """列出 payload 里的分区。

    source: 本地路径或 http(s) URL；headers: URL 模式的自定义请求头（dict）。
    返回 list[dict]：{partition_name, size_in_bytes, size_readable, hash}。
    解析失败（不是 payload.bin / 损坏 / 源不可达）抛 PayloadError。
    """
    f = _open_source(source, headers)
    try:
        # output_files=False：仅列清单，不往 out 写 partitions_info.json；
        # 传一个 no-op progress_cb，走非 enlighten 分支（GUI 进程内无需终端进度条）。
        d = Dumper(f, out="", list_partitions=True, output_files=False,
                   progress_cb=lambda done, total, name: None)
        return list(getattr(d, "partitions_info", []) or [])
    except PayloadError:
        raise
    except Exception as e:
        raise PayloadError("解析 payload 失败：%s" % e)
    finally:
        f.close()


def open_extractor(source, out_dir, names, workers, progress_cb=None, headers=None):
    """创建解包 Dumper（尚未运行）。

    source: 本地路径或 http(s) URL；names: 要解出的分区名列表（空 = 解全部）。
    progress_cb(done_ops, total_ops, partition_name): 进度回调，在工作线程里被调用。
    headers: URL 模式的自定义请求头（dict）。
    返回 Dumper 实例——调用方 d.run() 执行、d.cancel() 中止、finally 里
    d.payloadfile.close() 收尾（cancel 中止时 run() 不会自己关文件）。
    """
    os.makedirs(out_dir, exist_ok=True)
    f = _open_source(source, headers)
    try:
        return Dumper(
            f, out=out_dir,
            images=",".join(names) if names else "",
            workers=max(1, int(workers or 1)),
            progress_cb=progress_cb,
        )
    except Exception as e:
        f.close()
        raise PayloadError("初始化解包失败：%s" % e)


def extracted_files(out_dir, names):
    """返回 out_dir 下已解出的分区镜像绝对路径（只列实际存在的文件）。"""
    out = []
    if not os.path.isdir(out_dir):
        return out
    for n in names:
        p = os.path.join(out_dir, "%s.img" % n)
        if os.path.isfile(p):
            out.append(p)
    return out
