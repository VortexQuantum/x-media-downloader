"""下载媒体文件到本地存储。"""

import os
import re
import hashlib
import time
import socket
import logging
import requests
from typing import Optional, Callable
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

CONTENT_TYPE_MAP = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
}


def ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)


def filename_from_url(url: str, tweet_id: str, media_type: str) -> str:
    """从 URL 和元数据生成唯一文件名。"""
    parsed = urlparse(url)
    path_part = parsed.path

    ext = _ext_from_path(path_part)
    if not ext:
        ext = _ext_from_query(parsed.query)
    if not ext:
        ext = ".jpg" if media_type in ("photo", "image") else ".mp4"

    url_hash = hashlib.md5(url.encode()).hexdigest()[:8]
    return f"{tweet_id}_{url_hash}{ext}"


def _ext_from_path(path: str) -> str:
    m = re.search(r"\.(\w{3,4})(?:\?|$)", path)
    if m and m.group(1).lower() in ("jpg", "jpeg", "png", "gif", "webp", "mp4"):
        ext = m.group(1).lower()
        return ".jpg" if ext == "jpeg" else f".{ext}"
    return ""


def _ext_from_query(query: str) -> str:
    m = re.search(r"format=(\w+)", query)
    if m and m.group(1).lower() in ("jpg", "jpeg", "png", "gif", "webp"):
        ext = m.group(1).lower()
        return ".jpg" if ext == "jpeg" else f".{ext}"
    return ""


def download_media(url: str, dest_dir: str, tweet_id: str,
                   media_type: str, retries: int = 2,
                   progress_cb: Callable = None) -> Optional[str]:
    """下载媒体文件。重试2次，失败跳过。

    - 每次尝试使用独立 requests.Session，避免连接复用与关闭后复用问题
    - 下载先写入 .part 临时文件，完成后原子改名，避免残缺文件污染
    - 视频流式下载中断后支持 HTTP Range 断点续传

    Args:
        progress_cb: 可选进度回调 (bytes_done, total_bytes)
    """
    ensure_dir(dest_dir)
    fname = filename_from_url(url, tweet_id, media_type)
    filepath = os.path.join(dest_dir, fname)

    if os.path.exists(filepath):
        return filepath

    part_path = filepath + ".part"
    is_image = media_type in ("photo", "image")

    for attempt in range(1, retries + 2):
        # Fresh session per attempt to avoid reusing closed/stale connections
        session = requests.Session()
        try:
            if is_image:
                timeout = 120
                stream = False
            else:
                timeout = (30, 300)
                stream = True

            headers = {}
            existing_bytes = 0
            if stream and os.path.exists(part_path):
                existing_bytes = os.path.getsize(part_path)
                if existing_bytes > 0:
                    headers["Range"] = f"bytes={existing_bytes}-"

            get_kwargs = {"timeout": timeout, "stream": stream}
            if headers:
                get_kwargs["headers"] = headers

            resp = session.get(url, **get_kwargs)

            if resp.status_code == 416 and existing_bytes > 0:
                _cleanup(part_path)
                existing_bytes = 0
                resp = session.get(url, timeout=timeout, stream=stream)

            resp.raise_for_status()

            # Correct extension if Content-Type differs
            final_path = filepath
            ct = resp.headers.get("Content-Type", "").split(";")[0].strip()
            if ct in CONTENT_TYPE_MAP and not final_path.endswith(CONTENT_TYPE_MAP[ct]):
                final_path = final_path.rsplit(".", 1)[0] + CONTENT_TYPE_MAP[ct]

            if stream:
                resuming = (resp.status_code == 206 and existing_bytes > 0)
                content_len = int(resp.headers.get("content-length", 0))
                total = (existing_bytes + content_len) if (resuming and content_len > 0) else content_len
                mode = "ab" if resuming else "wb"
                downloaded = existing_bytes if resuming else 0

                # Set socket timeout for each read
                try:
                    raw = resp.raw
                    if hasattr(raw, '_fp'):
                        raw._fp.timeout = 300  # urllib3 per-read timeout
                except Exception:
                    pass

                with open(part_path, mode) as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb and total > 0:
                            progress_cb(downloaded, total)
                    if progress_cb:
                        progress_cb(downloaded, max(downloaded, total))
            else:
                total = len(resp.content)
                with open(part_path, "wb") as f:
                    f.write(resp.content)
                if progress_cb:
                    progress_cb(total, total)

            os.replace(part_path, final_path)
            return final_path

        except requests.exceptions.Timeout as e:
            if attempt <= retries:
                if is_image:
                    _cleanup(part_path)
                logger.warning(f"超时, 10s 后重试 ({attempt}/{retries})")
                time.sleep(10)
            else:
                _cleanup(part_path)
                logger.error(f"超时 {retries} 次后放弃")
                return None

        except requests.exceptions.RequestException as e:
            if attempt <= retries:
                if is_image:
                    _cleanup(part_path)
                logger.warning(f"失败, 10s 后重试 ({attempt}/{retries}): {e}")
                time.sleep(10)
            else:
                _cleanup(part_path)
                logger.error(f"重试 {retries} 次后放弃: {e}")
                return None

        except Exception as e:
            _cleanup(part_path)
            logger.error(f"异常, 跳过: {e}")
            return None

        finally:
            session.close()

    _cleanup(part_path)
    return None


def _cleanup(filepath: str):
    """Clean up partial downloads."""
    try:
        if os.path.exists(filepath):
            os.remove(filepath)
    except Exception:
        pass
