# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""阿里云 OSS 集成：上传 / 列表 / 签名 / 下载 + 增量上传索引。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from urllib.parse import quote
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .formats import IMAGE_EXTS  # noqa: F401
PREFIX = "qx/"


def rel_from_key(key: str) -> str:
    """从完整对象 key 取回相对路径。

    调用方原先直接写 `key[len("qx/"):]`，把前缀这个设计决定泄漏到了
    controllers 里：改 PREFIX 时那里不会报错，只是静默传出一个错误的 key。
    """
    if not key.startswith(PREFIX):
        raise ValueError(f"对象 key 不在 {PREFIX!r} 前缀下：{key!r}")
    return key[len(PREFIX):]
# 外链有效期由 settings.share_days 决定（上限 7 天）。
# 这里曾有一个 SHARE_EXPIRES 常量，无人使用，已删除以免与设置项漂移。


def app_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA",
                               str(Path.home() / "AppData" / "Local")))
    d = base / "QianXunViewer"
    d.mkdir(parents=True, exist_ok=True)
    return d


ORIGINALS_MAX_BYTES = 2 * 1024 ** 3   # 在线原图临时缓存上限 2GB


def trim_originals(keep: Path | None = None,
                   max_bytes: int = ORIGINALS_MAX_BYTES) -> int:
    """在线原图临时缓存的 LRU 清理，返回删除的文件数。

    看大图时每张原图都会落到 originals/，此前没有任何上限与清理入口
    （实测本机已无声增长到 753MB）。这里按访问时间从旧到新淘汰，
    保留刚用过的那张（keep）以及总量不超过 max_bytes 的部分。"""
    d = app_data_dir() / "originals"
    if not d.exists():
        return 0
    files = []
    total = 0
    try:
        for f in d.iterdir():
            if not f.is_file():
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            total += st.st_size
            files.append((st.st_atime, st.st_size, f))
    except OSError:
        return 0
    if total <= max_bytes:
        return 0
    files.sort()                       # 最久未访问的排在前面
    removed = 0
    for _at, size, f in files:
        if total <= max_bytes:
            break
        if keep is not None and f == keep:
            continue
        try:
            f.unlink()
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


def oss_region(endpoint: str) -> str:
    """从 Endpoint 推导 OSS 地域：oss-cn-qingdao.aliyuncs.com → cn-qingdao。

    推导不出时返回空串（自定义域名 / 加速域名），此时退回 V1 签名。"""
    host = endpoint.strip().split("//")[-1].split("/")[0].lower()
    if not host.endswith("aliyuncs.com"):
        return ""
    seg = host.split(".")[0]
    if not seg.startswith("oss-"):
        return ""
    region = seg[len("oss-"):]
    for suffix in ("-internal", "-vpc", "-intranet"):
        if region.endswith(suffix):
            region = region[: -len(suffix)]
    return "" if region.startswith("accelerate") else region


_ERROR_HINTS = (
    ("v1 signature is forbidden",
     "该 Bucket 只接受 V4 签名：Endpoint 请填地域域名（如 https://oss-cn-qingdao.aliyuncs.com）"),
    ("does not belong to you",
     "地域不匹配或 RAM 权限不足：核对 Bucket 地域与 Endpoint，并授予 oss:ListObjects、oss:GetBucketInfo"),
    ("no right to access this object",
     "对象操作被拒：请给 AccessKey 授予 oss:DeleteObject 等对象级权限"),
    ("put public object acl is not allowed",
     "该 Bucket 开启了「阻止公共访问」，对象不能设为公共读：可改用限时签名外链，"
     "或到 OSS 控制台关闭“阻止公共访问”后重试"),
    ("secondleveldomainforbidden", "Endpoint 与 Bucket 地域不匹配"),
    ("nosuchbucket", "Bucket 不存在：核对名称与地域"),
    ("signaturedoesnotmatch", "AccessKey Secret 不正确"),
    ("invalidaccesskeyid", "AccessKey ID 不存在或已禁用"),
)


def friendly_error(exc) -> str:
    """把 OSS 报错压成一行并附可操作提示（原始 dict 报错直接展示会很长）。"""
    text = str(exc)
    details = getattr(exc, "details", None)
    # 类型化异常（AccessDenied 等）details 即内层字典；
    # 通用 ServerError 则多包一层 {'status':…, 'details': {…}}。
    if isinstance(details, dict) and isinstance(details.get("details"),
                                               (dict, str)):
        details = details["details"]
    if isinstance(details, dict):
        code = str(details.get("Code") or "")
        msg = str(details.get("Message") or "")
        if code or msg:
            text = ": ".join(x for x in (code, msg) if x)
    else:
        m = re.search(r"'Code':\s*'([^']+)'.*?'Message':\s*'([^']*)'",
                      text, re.S)
        if m:
            text = f"{m.group(1)}: {m.group(2)}"
    low = text.lower().replace(" ", "")
    for needle, hint in _ERROR_HINTS:
        if needle.replace(" ", "") in low:
            return f"{text[:160]}｜提示：{hint}"
    return text[:200]


def is_block_public_error(exc) -> bool:
    """是否为“阻止公共访问”导致的对象公共读被拒（可用限时外链降级）。"""
    return "put public object acl is not allowed" in str(exc).lower()


class OssIndex:
    """本地增量上传索引：sha1(路径|大小|mtime) -> {key, size, mtime, at}。

    按 Bucket 分文件存放，换桶后不会误用旧桶的记录。"""

    def __init__(self, bucket: str = "") -> None:
        safe = "".join(c if c.isalnum() or c in "-._" else "_" for c in bucket)
        name = f"oss_index_{safe}.json" if safe else "oss_index.json"
        self.path = app_data_dir() / name
        self.data: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        try:
            self.data = json.loads(self.path.read_text("utf-8"))
            if not isinstance(self.data, dict):
                self.data = {}
        except Exception:
            # 文件损坏时备份而不是静默丢弃：用户至少要能从 .corrupt 里找回线索
            try:
                if self.path.exists():
                    self.path.replace(
                        self.path.with_suffix(self.path.suffix + ".corrupt"))
            except OSError:
                pass
            self.data = {}

    def save(self) -> None:
        """原子写入：先写临时文件再 os.replace。

        原来的 write_text 会先截断目标文件，上传中被强杀/断电就会留下半个
        JSON，下次 load() 解析失败按「空索引」处理 —— 用户会静默地全库重传。"""
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
            os.replace(tmp, self.path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def make_key(rel: str, mode: str = "hash") -> str:
        """本地相对路径 → 云端对象 key。

        mode="hash"（默认）：key 只由相对路径的哈希与扩展名组成，
        云端控制台、短链记录、服务端日志里都看不到目录名与文件名。
        同一相对路径在任何机器上哈希相同，跨机去重与「同图不重传」照旧成立。

        mode="path"：保留旧行为，key 等于相对路径，便于在 OSS 控制台按目录浏览。
        这是显式选择，不是默认值。
        """
        posix = Path(rel).as_posix()
        if mode != "hash":
            return PREFIX + posix
        digest = hashlib.sha1(posix.encode("utf-8")).hexdigest()[:24]
        return f"{PREFIX}h/{digest}{Path(posix).suffix.lower()}"

    def get(self, ck: str):
        return self.data.get(ck)

    def put(self, ck: str, key: str, size: int, mtime: float) -> None:
        self.data[ck] = {"key": key, "size": size, "mtime": mtime,
                         "at": int(time.time())}


class OssLibrary:
    """OSS 操作封装（oss2 延迟导入，未配置在线功能时不要求安装）。"""

    def __init__(self, endpoint: str, bucket: str, ak_id: str,
                 ak_secret: str) -> None:
        import oss2
        self._oss2 = oss2
        self.endpoint = endpoint
        self.bucket_name = bucket
        self.region = oss_region(endpoint)
        if self.region and hasattr(oss2, "AuthV4"):
            # 新开通/新建的 Bucket 仅接受 V4 签名（旧桶同样兼容 V4）
            auth = oss2.AuthV4(ak_id, ak_secret)
        else:
            auth = oss2.Auth(ak_id, ak_secret)
        # 超时必设：不设时底层默认不限，网络不通会长时间挂住工作线程。
        timeout = dict(connect_timeout=5, read_timeout=20)
        try:
            self.bucket = oss2.Bucket(auth, endpoint, bucket,
                                      region=self.region or None, **timeout)
        except TypeError:   # 老版本 oss2 不接受 region / timeout 参数
            try:
                self.bucket = oss2.Bucket(auth, endpoint, bucket,
                                          region=self.region or None)
            except TypeError:
                self.bucket = oss2.Bucket(auth, endpoint, bucket)

    def test(self) -> str:
        self._gate()
        info = self.bucket.get_bucket_info()
        return getattr(info, "name", self.bucket_name) or self.bucket_name

    def head(self, key: str) -> bool:
        self._gate()
        try:
            self.bucket.head_object(key)
            return True
        except Exception:
            return False

    def _gate(self) -> None:
        """所有会连对象存储的入口先过这里。

        2026-11-27：此前只有 list_keys / download_to / upload 三处设了闸，
        test / head / list_images / make_public / revoke_public / delete_object
        全部漏掉——本地模式下「测试连接」照常把 AK 发到远端、列举整个桶、
        甚至真删云端对象，与「不依赖调用方自觉」的设计承诺相反。
        新增任何碰 self.bucket 的方法，第一行都要调它。
        """
        from . import netguard
        netguard.require("oss", self.endpoint)

    def list_keys(self) -> set:
        """一次列举全部对象 key（上传前去重用）。

        **失败必须抛出，不要返回空集合。** 返回空集合会被上传逻辑当成
        「云端什么都没有」，于是整库重判为未上传、全量重传并覆盖同名对象。
        同一文件里的 resolve_cloud_key 早就刻意避免了这个降级，这里跟上。
        """
        self._gate()
        return {o.key for o in self._oss2.ObjectIterator(self.bucket)}

    def list_images(self, max_workers: int = 8) -> list:
        """返回 [(key, size, last_modified, width, height)]。

        列举整个 Bucket（任意文件夹下的图片都纳入），
        跳过目录占位对象与非图片文件。"""
        self._gate()
        objs = [o for o in self._oss2.ObjectIterator(self.bucket)
                if not o.key.endswith("/")
                and Path(o.key).suffix.lower() in IMAGE_EXTS]

        def info(o):
            try:
                r = self.bucket.get_object(
                    o.key, params={"x-oss-process": "image/info"})
                d = json.loads(r.read())
                w = int(d["ImageWidth"]["value"])
                h = int(d["ImageHeight"]["value"])
            except Exception:
                w = h = 0
            return (o.key, o.size, o.last_modified, w, h)

        with ThreadPoolExecutor(max_workers) as ex:
            return list(ex.map(info, objs))

    @staticmethod
    def _process(size: int) -> str | None:
        if not size:
            return None
        return f"image/resize,m_lfit,w_{size},h_{size}/format,jpg"

    def sign(self, key: str, expires: int = 3600, thumb: int = 0) -> str:
        params = {"x-oss-process": self._process(thumb)} if thumb else None
        return self.bucket.sign_url("GET", key, expires, params=params,
                                    slash_safe=True)

    def public_url(self, key: str) -> str:
        """对象公共读后的永久直链（需先 make_public）。"""
        host = self.bucket.endpoint.split("//", 1)[-1].rstrip("/")
        return f"https://{self.bucket_name}.{host}/{quote(key, safe='/')}"

    def make_public(self, key: str) -> None:
        """单个对象设为公共读（桶可保持私有）。"""
        self._gate()
        self.bucket.put_object_acl(key, self._oss2.OBJECT_ACL_PUBLIC_READ)

    def revoke_public(self, key: str) -> None:
        """撤回公共读（对象 ACL 恢复继承桶权限）。"""
        self._gate()
        self.bucket.put_object_acl(key, self._oss2.OBJECT_ACL_DEFAULT)

    def delete_object(self, key: str) -> None:
        """删除云端对象（不可逆，调用方需自行确认）。"""
        self._gate()
        self.bucket.delete_object(key)

    def download_to(self, key: str, dest: Path, thumb: int = 0) -> None:
        self._gate()
        self.bucket.get_object_to_file(key, str(dest),
                                       process=self._process(thumb))

    def upload(self, local: Path, key: str, cb=None) -> None:
        self._gate()
        self._oss2.resumable_upload(self.bucket, key, str(local),
                                    part_size=8 * 1024 * 1024, num_threads=2,
                                    progress_callback=cb)
