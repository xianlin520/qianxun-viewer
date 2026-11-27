# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""把打包产物上传到 Gitee Release。

用法（在项目根目录）：

    ./.venv/Scripts/python.exe scripts/release_upload.py <release_id> <文件> [<文件> ...]

令牌从 `.secrets/gitee_token.txt` 读，不入库、不打印。
单个文件上传是串行的：Gitee 对并发附件上传不友好，并发容易拿不到 id。
"""
from __future__ import annotations

import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWNER_REPO = "qianxun-cloud/qianxun-viewer"
API = "https://gitee.com/api/v5"


def token() -> str:
    p = ROOT / ".secrets" / "gitee_token.txt"
    if not p.exists():
        sys.exit(f"找不到令牌文件：{p}")
    return p.read_text("utf-8").strip()


def upload(release_id: str, path: Path, tok: str) -> str:
    url = f"{API}/repos/{OWNER_REPO}/releases/{release_id}/attach_files"
    boundary = "----qx" + uuid.uuid4().hex
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

    parts: list[bytes] = []
    for name, value in (("access_token", tok),):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n".encode())
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{path.name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode())
    parts.append(path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"User-Agent": "qx-release",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=1800) as r:
        data = json.loads(r.read().decode())
    return data.get("id") or data.get("name") or "?"


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    release_id, files = sys.argv[1], [Path(a) for a in sys.argv[2:]]
    tok = token()
    for f in files:
        if not f.exists():
            sys.exit(f"文件不存在：{f}")
    for f in files:
        size_mb = f.stat().st_size / 1e6
        print(f"上传 {f.name}  {size_mb:.1f} MB ...", flush=True)
        try:
            ok = upload(release_id, f, tok)
        except urllib.error.HTTPError as exc:
            print("  失败", exc.code, exc.read().decode("utf-8", "replace")[:200])
            sys.exit(1)
        print(f"  OK  id={ok}  {f.name}", flush=True)


if __name__ == "__main__":
    main()
