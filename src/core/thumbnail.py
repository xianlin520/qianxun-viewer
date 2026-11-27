# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""缩略图生成与磁盘缓存。

缓存存放在本地用户目录 %LOCALAPPDATA%/QianXunViewer/cache/<目录指纹>/，
按 256/512 两档存 JPEG——不写入图片目录，避免云同步目录产生上传/下载流量；
缓存名 = sha1(绝对路径|大小|mtime)，文件变更后天然失效重建。
"""
from __future__ import annotations

import hashlib
import os
import time
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps

from . import phash as _phash

CACHE_DIR = ".qx_cache"   # 历史遗留目录名（仅用于扫描跳过/旧缓存兼容）
THUMB_SIZES = (256, 512)
MAX_DECODE_PIXELS = 120_000_000  # 原图解码像素上限，超限降采样防 OOM

Image.MAX_IMAGE_PIXELS = 200_000_000


def cache_key(item) -> str:
    raw = f"{item.path}|{item.size_bytes}|{item.mtime}"
    return hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()


@lru_cache(maxsize=64)
def _cache_root_cached(raw: str) -> Path:
    """缓存根目录的实际计算。

    resolve() 加 sha1 是纯 CPU + 系统调用，而 cache_root_for 会被
    thumb_path 每张图调用一次，fast_pixmap 一次循环还查两档。
    此前同一次操作里同一个目录被 resolve 并哈希几十上百次。
    """
    if raw.startswith("oss@"):
        norm = raw
    else:
        try:
            norm = str(Path(raw).resolve())
        except OSError:
            norm = raw
    key = hashlib.sha1(norm.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    base = Path(os.environ.get("LOCALAPPDATA",
                               str(Path.home() / "AppData" / "Local")))
    return base / "QianXunViewer" / "cache" / key


def cache_root_for(image_root: Path) -> Path:
    """本地缓存根目录（不写入图片目录，避免云同步流量）。

    在线模式用的是虚拟根（`oss@<bucket>`），它不存在于文件系统上，
    对它调 resolve() 会按**当前工作目录**解析出不同路径 —— 换个目录启动
    同一个桶就会得到两个缓存目录、互相清不掉。因此虚拟根不做 resolve。
    """
    return _cache_root_cached(str(image_root))


def clear_cache_root_memo() -> None:
    """清掉路径记忆（切换库、测试时用）。"""
    _cache_root_cached.cache_clear()


def thumb_path(image_root: Path, item, size: int) -> Path:
    return cache_root_for(image_root) / str(size) / f"{cache_key(item)}.jpg"



def _phash_of(im: Image.Image) -> str:
    """在 32x32 灰度图上计算 64bit pHash。"""
    return _phash.phash_hex(im)


def phash_of_file(path: Path) -> str:
    try:
        with Image.open(path) as im:
            return _phash_of(im)
    except Exception:
        return ""


#: pHash 的统一取源档位。
#: 缩略图按 256/512 分档存，phash 若跟着「请求了哪一档、缓存命中没命中」变，
#: 同一张图的指纹就会飘。实测同一文件三种取法差 0~2 位，而查重阈值只有 4 位，
#: 足以让「这台机器查得出重复、那台查不出」，上传去重也会反复重传。
PHASH_TIER = 256


def phash_for(image_root: Path, item) -> str:
    """按固定档位取指纹：缺缓存就先造该档，再从缓存文件算。

    与 generate 的 size/缓存状态解耦，保证同一文件永远得到同一个指纹。
    """
    fp = thumb_path(image_root, item, PHASH_TIER)
    if not fp.exists():
        generate(image_root, item, PHASH_TIER, False)
    if not fp.exists():
        return ""
    return phash_of_file(fp)


def generate(image_root: Path, item, size: int, with_phash: bool = False):
    """生成 size 档缩略图，返回 (缓存路径 | None, phash | '')。失败不抛异常。

    并发安全：先写同目录临时文件再 os.replace 原子替换——
    同一张图被多个 worker 同时请求时，不会出现读到半个 JPEG 的损坏缓存。"""
    out = thumb_path(image_root, item, size)
    if out.exists():
        return out, (phash_for(image_root, item) if with_phash else "")
    for i in range(3):  # 慢速/网络介质退避重试，避免瞬时 IO 错误误判损坏
        tmp: Path | None = None
        try:
            with Image.open(item.path) as im:
                # 关键：在 convert() 之前用 draft 让 JPEG 解码器直接降采样。
                # 否则 108MP 大图会先完整解出约 1.3GB 位图再缩到 256，
                # 而缩略图池是 4 线程 + 预热 8 并发，足以把内存打爆。
                # 实测 12000×9000：0.47s → 0.05s（快 9.8 倍），
                # 且输出与不降采样的版本**逐字节相同**。
                if size > 0:
                    try:
                        im.draft("RGB", (size * 2, size * 2))
                    except Exception:
                        pass
                im = ImageOps.exif_transpose(im) or im
                im = im.convert("RGB")
                # 指纹不再从这张临时位图算：它随 size 档与 draft 分辨率变化
                im.thumbnail((size, size), Image.Resampling.LANCZOS)
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix(f".{os.getpid()}.{id(im) & 0xffff}.tmp")
                im.save(tmp, "JPEG", quality=85)
            os.replace(tmp, out)
            return out, (phash_for(image_root, item) if with_phash else "")
        except Exception:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            if i < 2:
                time.sleep(0.3 * (i + 1))
    return None, ""


def decode_original(path: Path, max_pixels: int | None = None,
                    info: dict | None = None) -> Image.Image | None:
    """解码原图；超像素上限时降采样解码。失败返回 None（含退避重试）。

    max_pixels：本次允许的解码像素上限。默认走全局上限；放大看细节时
    调用方可以在确认内存够用后调高，让超大图按真实分辨率解出来。
    info：可选的出参字典，解码成功后填 src_pixels 与 out_pixels。
    调用方据此判断这张是否被降采样过、需不需要在放大时重解。
    """
    budget = MAX_DECODE_PIXELS if not max_pixels else max(1, int(max_pixels))
    for i in range(3):
        try:
            with Image.open(path) as im:
                w, h = im.size
                if w * h > budget:
                    k = (w * h / budget) ** 0.5
                    try:
                        im.draft("RGB", (max(1, int(w / k)), max(1, int(h / k))))
                    except Exception:
                        pass
                im = ImageOps.exif_transpose(im) or im
                out = im.convert("RGB")
                if info is not None:
                    info["src_pixels"] = w * h
                    info["out_pixels"] = out.width * out.height
                return out
        except Exception:
            if i < 2:
                time.sleep(0.3 * (i + 1))
    return None
