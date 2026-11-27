# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""工作线程层：QRunnable + Qt 信号回传结果，禁止跨线程直接操作 UI。"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Signal
from PySide6.QtGui import QImage

from ..core import duplicates, scanner, thumbnail
from ..core.oss_service import app_data_dir
from ..utils import file_ops


def _emit(sig, *args) -> None:
    """退出期接收端可能先于线程销毁，静默忽略 RuntimeError。"""
    try:
        sig.emit(*args)
    except RuntimeError:
        pass


class ScanSignals(QObject):
    batch = Signal(list, int)      # 本批 items, 累计错误数
    finished = Signal(int, int)    # 总数, 错误数
    failed = Signal(str)


class ScanWorker(QRunnable):
    def __init__(self, root: Path, is_cancelled=None, parallel: int = 8):
        super().__init__()
        self.root = root
        self.is_cancelled = is_cancelled
        self.parallel = parallel
        self.signals = ScanSignals()

    def run(self):
        try:
            total = errors = 0
            for batch, errs in scanner.scan_batches(self.root,
                                                    parallel=self.parallel):
                if self.is_cancelled and self.is_cancelled():
                    return
                errors += errs
                total += len(batch)
                _emit(self.signals.batch, batch, errors)
            _emit(self.signals.finished, total, errors)
        except Exception as exc:  # 目录被占用等
            _emit(self.signals.failed, str(exc))


class ThumbSignals(QObject):
    ready = Signal(str, int, str, str)   # item 路径, 档位, 缓存文件, phash
    failed = Signal(str, int)


class ThumbWorker(QRunnable):
    def __init__(self, image_root: Path, item, size: int, with_phash: bool = False,
                 is_cancelled=None, oss=None):
        super().__init__()
        self.image_root = image_root
        self.item = item
        self.size = size
        self.with_phash = with_phash
        self.is_cancelled = is_cancelled
        self.oss = oss
        self.signals = ThumbSignals()

    def run(self):
        if self.is_cancelled and self.is_cancelled():
            return
        if self.item.remote_key and self.oss is not None:
            # 在线项：下载 OSS IMG 处理结果作为缩略图
            out = thumbnail.thumb_path(self.image_root, self.item, self.size)
            if not out.exists():
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    self.oss.download_to(self.item.remote_key, out,
                                         thumb=self.size)
                except Exception:
                    _emit(self.signals.failed, str(self.item.path), self.size)
                    return
            ph = thumbnail.phash_of_file(out) if self.with_phash else ""
            _emit(self.signals.ready, str(self.item.path), self.size, str(out), ph)
            return
        out, ph = thumbnail.generate(self.image_root, self.item, self.size, self.with_phash)
        if out is not None:
            _emit(self.signals.ready, str(self.item.path), self.size, str(out), ph)
        else:
            _emit(self.signals.failed, str(self.item.path), self.size)


class ResampleSignals(QObject):
    done = Signal(str, object)     # 任务标识, QImage
    failed = Signal(str)


class ResampleWorker(QRunnable):
    """按可见区域重采样。

    实测：4000x3000 的 JPEG 缩到 1600x900，读盘解码加 LANCZOS 约 190ms，
    纯 LANCZOS 也要 140ms。这个量级放在 UI 线程就是肉眼可见的停顿，
    因此固定跑在后台线程，结果用信号送回。

    token 原样带回：调用方可能已经滚到别处，靠它判断结果是否过期。
    """

    def __init__(self, path: str, rect, size, token: str, dpr: float,
                 prescale: int = 1, rotate: int = 0):
        super().__init__()
        self.path = path
        self.rect = tuple(rect)        # (x, y, w, h) 原图坐标系
        self.size = tuple(size)        # 目标设备像素尺寸
        self.token = token
        self.dpr = dpr
        # 大倍率缩小时先做 BOX 平均再 LANCZOS：BOX 是纯平均，比一次
        # LANCZOS 直接跨 10 倍缩小更抗锯齿，也更快
        self.prescale = max(1, int(prescale or 1))
        self.rotate = int(rotate or 0) % 360
        self.signals = ResampleSignals()

    def run(self):
        try:
            from PIL import Image, ImageOps
            x, y, w, h = self.rect
            tw, th = self.size
            with Image.open(self.path) as im:
                ow, oh = im.size
                # EXIF 带旋转时不能走 draft：坐标与显示的图对不上。
                # 正常照片（方向 1）走快路径，少数旋转图退回完整解码。
                orient = 1
                try:
                    orient = im.getexif().get(0x0112, 1) or 1
                except Exception:
                    pass
                if orient not in (1, 0):
                    im = ImageOps.exif_transpose(im) or im
                    k = 1.0
                else:
                    k = 1.0
                    # JPEG 解码级降采样。请求尺寸必须「不大于」目标的一半，
                    # PIL 才会真的降：实测请求 3200 对 4000 宽的原图不生效，
                    # 请求 1600 才降到 2000x1500。所以这里直接请求目标尺寸。
                    if tw < ow:
                        try:
                            im.draft("RGB", (tw, th))
                        except Exception:
                            pass
                        k = ow / max(1, im.width)
                        # 缩放比例必须是整数倍才可靠，非整数说明 draft 未生效
                        if k < 1.01:
                            k = 1.0
                im = im.convert("RGB")
                # 裁剪框按 draft 后的实际尺寸折算，并夹到图内，
                # 否则会裁到图外、补出黑边
                bx0 = max(0, min(im.width - 1, int(round(x / k))))
                by0 = max(0, min(im.height - 1, int(round(y / k))))
                bx1 = max(bx0 + 1, min(im.width, int(round((x + w) / k))))
                by1 = max(by0 + 1, min(im.height, int(round((y + h) / k))))
                im = im.crop((bx0, by0, bx1, by1))
                # 位图要按显示方向摆好：Qt 的 rotate 是顺时针，
                # PIL 的 ROTATE_* 是逆时针，所以 90 度对应 ROTATE_270。
                if self.rotate:
                    if self.rotate == 90:
                        im = im.transpose(Image.Transpose.ROTATE_270)
                    elif self.rotate == 180:
                        im = im.transpose(Image.Transpose.ROTATE_180)
                    elif self.rotate == 270:
                        im = im.transpose(Image.Transpose.ROTATE_90)
                if self.prescale > 1:
                    # BOX 平均，整数倍，没有相位误差
                    im = im.reduce(self.prescale)
                im = im.resize((tw, th), Image.Resampling.LANCZOS)
                raw = im.tobytes("raw", "RGB")
            qimg = QImage(raw, tw, th, tw * 3,
                          QImage.Format.Format_RGB888).copy()
            # 按设备像素出图，标记 DPR 后 1:1 落在屏幕上，不会再被拉一次
            qimg.setDevicePixelRatio(self.dpr)
        except Exception:
            _emit(self.signals.failed, self.token)
            return
        _emit(self.signals.done, self.token, qimg)


class DecodeSignals(QObject):
    ready = Signal(str, object)   # item 路径, QImage
    failed = Signal(str, str)


class DecodeWorker(QRunnable):
    def __init__(self, item, is_cancelled=None, oss=None, max_pixels=None):
        super().__init__()
        self.item = item
        self.is_cancelled = is_cancelled
        self.oss = oss
        # 放大看细节时调用方会调高上限；None 表示用全局默认
        self.max_pixels = max_pixels
        #: 解码完成后填 (原图像素, 实际解出像素)。调用方据此判断
        #: 这一张是否被降采样过，需不需要在放大时重解。
        self.pixels = (0, 0)
        self._info: dict = {}
        self.signals = DecodeSignals()

    def run(self):
        if self.is_cancelled and self.is_cancelled():
            return
        if self.item.remote_key and self.oss is not None:
            dest = app_data_dir() / "originals" / \
                f"{thumbnail.cache_key(self.item)}.orig"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    self.oss.download_to(self.item.remote_key, dest)
            except Exception:
                _emit(self.signals.failed, str(self.item.path), "下载原图失败")
                return
            # 下载可能耗时十几秒，期间用户早翻到别的图了。
            # 解码整幅原图是最贵的一步（108MP 图峰值 1.3GB），值得再判一次。
            if self.is_cancelled and self.is_cancelled():
                return
            im = thumbnail.decode_original(dest, self.max_pixels, self._info)
            # 原图临时缓存无上限会一直涨（本机实测已 753MB），解码完做一次 LRU 淘汰
            try:
                from ..core.oss_service import trim_originals
                trim_originals(keep=dest)
            except Exception:
                pass
        else:
            if self.is_cancelled and self.is_cancelled():
                return
            im = thumbnail.decode_original(self.item.path, self.max_pixels,
                                           self._info)
        if im is None:
            _emit(self.signals.failed, str(self.item.path), "解码失败或文件损坏")
            return
        self.pixels = (int(self._info.get("src_pixels") or im.width * im.height),
                       int(self._info.get("out_pixels") or im.width * im.height))
        data = im.tobytes("raw", "RGB")
        qimg = QImage(data, im.width, im.height, im.width * 3,
                      QImage.Format.Format_RGB888).copy()
        _emit(self.signals.ready, str(self.item.path), qimg)


class HashSignals(QObject):
    finished = Signal(list)   # 重复组 list[list[ImageItem]]
    progress = Signal(int, int)   # 补指纹进度 已完成, 总数
    failed = Signal(str)


class HashWorker(QRunnable):
    """pHash 比对；缺指纹项先补算（本地生成/在线下载缩略图）。"""

    def __init__(self, items, threshold: int = 4, image_root=None,
                 oss=None, is_cancelled=None):
        super().__init__()
        self.items = items
        self.threshold = threshold
        self.image_root = image_root
        self.oss = oss
        self.is_cancelled = is_cancelled
        self.signals = HashSignals()

    def _fill_phash(self, item) -> str:
        # 指纹一律取自 PHASH_TIER 这一档：换档位或换缓存状态都不该改变结果
        if self.image_root is not None and not item.remote_key:
            return thumbnail.phash_for(self.image_root, item)
        # 1) 已有缩略图缓存：直接算指纹（在线项）
        if self.image_root is not None:
            fp = thumbnail.thumb_path(self.image_root, item, thumbnail.PHASH_TIER)
            if fp.exists():
                ph = thumbnail.phash_of_file(fp)
                if ph:
                    return ph
        # 2) 在线项：下载 OSS IMG 256 档缩略图后算（顺带落缓存）
        if item.remote_key and self.oss is not None and self.image_root is not None:
            out = thumbnail.thumb_path(self.image_root, item, thumbnail.PHASH_TIER)
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                self.oss.download_to(item.remote_key, out,
                                     thumb=thumbnail.PHASH_TIER)
                return thumbnail.phash_of_file(out)
            except Exception:
                return ""
        # 3) 本地项兜底：按固定档生成后取指纹（顺带落缓存）
        if not item.remote_key and self.image_root is not None:
            return thumbnail.phash_for(self.image_root, item)
        return ""

    def run(self):
        try:
            todo = [it for it in self.items if not it.phash and not it.corrupted]
            for i, it in enumerate(todo):
                if self.is_cancelled and self.is_cancelled():
                    return
                ph = self._fill_phash(it)
                if ph:
                    it.phash = ph
                _emit(self.signals.progress, i + 1, len(todo))
            _emit(self.signals.finished,
                  duplicates.find_groups(self.items, self.threshold,
                                         is_cancelled=self.is_cancelled))
        except Exception as exc:
            _emit(self.signals.failed, str(exc))


class ListSignals(QObject):
    batch = Signal(list)          # [(key, size, mtime, w, h), ...]
    finished = Signal(int)
    failed = Signal(str)


class ListWorker(QRunnable):
    """在线库列表：列对象 + 并发取宽高。"""

    def __init__(self, oss, is_cancelled=None):
        super().__init__()
        self.oss = oss
        self.is_cancelled = is_cancelled
        self.signals = ListSignals()

    def run(self):
        try:
            rows = self.oss.list_images()
            for i in range(0, len(rows), 64):
                if self.is_cancelled and self.is_cancelled():
                    return
                _emit(self.signals.batch, rows[i:i + 64])
            _emit(self.signals.finished, len(rows))
        except Exception as exc:
            _emit(self.signals.failed, str(exc))


class UploadSignals(QObject):
    progress = Signal(int, int, str)   # 完成, 总数, 当前文件名
    finished = Signal(int, int)        # 成功上传数, 失败数
    failed = Signal(str)


class UploadWorker(QRunnable):
    """多线程增量上传；tasks: [(local, rel, ck), ...]。"""

    def __init__(self, oss, index, tasks, is_cancelled=None, threads: int = 4):
        super().__init__()
        self.oss = oss
        self.index = index
        self.tasks = tasks
        self.is_cancelled = is_cancelled
        self.threads = max(1, threads)
        self.signals = UploadSignals()

    def run(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        lock = threading.Lock()
        counter = {"done": 0, "up": 0, "fail": 0, "dirty": 0}
        total = len(self.tasks)

        def one(task):
            # key 由控制器算好放进任务：哈希模式下它不含文件名，
            # worker 不再自己拼，避免两处规则漂移
            local, key, ck = task
            if self.is_cancelled and self.is_cancelled():
                return
            ok = False
            try:
                self.oss.upload(local, key)
                st = local.stat()
                with lock:
                    self.index.put(ck, key, st.st_size, st.st_mtime)
                    counter["dirty"] += 1
                ok = True
            except Exception:
                ok = False
            with lock:
                counter["done"] += 1
                counter["up"] += 1 if ok else 0
                counter["fail"] += 0 if ok else 1
                d = counter["done"]
                # 批量落盘：每 20 张或最后一次才写文件，
                # 避免千张库每传一张就重写整个索引 JSON
                flush = counter["dirty"] >= 20 or d == total
                if flush:
                    counter["dirty"] = 0
                    try:
                        self.index.save()     # 锁内：与 index.put 互斥
                    except Exception:
                        pass
            _emit(self.signals.progress, d, total, local.name)

        try:
            with ThreadPoolExecutor(self.threads) as ex:
                list(ex.map(one, self.tasks))
        except Exception as exc:
            # 此前 run() 全程无兜底：索引写盘或任何 one() 未覆盖的异常会逃出
            # 线程，finished/failed 都不发，界面进度条永远停在 N/total，
            # 「上传成功但没落索引」的条目下次还会重传。
            _emit(self.signals.failed, f"上传中断：{exc}")
            return
        finally:
            # 中断/取消时也要保住已成功的索引；save 必须与 put 互斥，
            # 否则序列化途中别的线程插入新键会丢条目甚至抛异常。
            with lock:
                try:
                    self.index.save()
                except Exception:
                    pass
        _emit(self.signals.finished, counter["up"], counter["fail"])


class FavoriteSyncSignals(QObject):
    finished = Signal(int, int)   # 上传成功条数, 失败条数


class FavoriteSyncWorker(QRunnable):
    """收藏同步：在后台线程推送/拉取，避免网络请求卡住 UI。

    items: 要推送的 [{key, favorite, updated_at}]
    pull : 是否顺带拉取云端列表（结果挂在 self.pulled 上供回调读取）
    """

    def __init__(self, srv, items=None, pull: bool = False):
        super().__init__()
        self.srv = srv
        self.items = items or []
        self.pull = pull
        self.pulled: list = []
        self.pull_error = ""
        self.signals = FavoriteSyncSignals()

    def run(self):
        sent = failed = 0
        # 分批推送（服务端单次上限 500，这里按 200 更稳妥）
        for i in range(0, len(self.items), 200):
            chunk = self.items[i:i + 200]
            ok, _ = self.srv.push_favorites(chunk)
            if ok:
                sent += len(chunk)
            else:
                failed += len(chunk)
        if self.pull:
            ok, data = self.srv.pull_all_favorites()
            if ok:
                self.pulled = data
            else:
                self.pull_error = str(data)
        _emit(self.signals.finished, sent, failed)


class MoveSignals(QObject):
    finished = Signal(str, str)   # 原路径, 新路径
    failed = Signal(str, str)

class MoveWorker(QRunnable):
    def __init__(self, src: Path, image_root: Path, restore: bool = False):
        super().__init__()
        self.src = src
        self.image_root = image_root
        self.restore = restore
        self.signals = MoveSignals()

    def run(self):
        try:
            if self.restore:
                dst = file_ops.restore_from_remove(self.src, self.image_root)
            else:
                dst = file_ops.move_to_remove(self.src, self.image_root)
            _emit(self.signals.finished, str(self.src), str(dst))
        except Exception as exc:
            _emit(self.signals.failed, str(self.src), str(exc))


class OnlineDeleteSignals(QObject):
    finished = Signal(list)   # 已删除的 item 路径 str 列表
    failed = Signal(str, str)


class OnlineDeleteWorker(QRunnable):
    """删除云端对象（不可逆）；调用方需先经 UI 确认。"""

    def __init__(self, oss, items, is_cancelled=None):
        super().__init__()
        self.oss = oss
        self.items = items
        self.is_cancelled = is_cancelled
        self.signals = OnlineDeleteSignals()

    def run(self):
        done = []
        for it in self.items:
            if self.is_cancelled and self.is_cancelled():
                break
            try:
                self.oss.delete_object(it.remote_key)
                done.append(str(it.path))
            except Exception as exc:
                _emit(self.signals.failed, str(it.path), str(exc))
        _emit(self.signals.finished, done)
