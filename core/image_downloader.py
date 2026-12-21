"""Download article images locally and rewrite Markdown to point at them.

WeChat serves images from mmbiz.qpic.cn with Referer checks, so a saved
Markdown file usually shows broken images. Downloading them next to the note
makes an export readable offline.

Downloads run on a bounded thread pool (``max_workers``, default 4): image
CDNs are the slowest part of an export and one slow picture must not hold up
the rest. Each worker uses its own ``requests.Session`` (shared sessions are
not thread-safe); failures stay per-image and never abort the batch.
"""

import hashlib
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.utils import get_logger, sanitize_filename, ensure_dir, USER_AGENTS, resolve_export_dir, article_id_from_url
from core.concurrency import map_concurrent, resolve_workers

logger = get_logger("image-downloader")

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

_EXT_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
}


def _extension(url: str, content_type: str = "") -> str:
    content_type = (content_type or "").split(";")[0].strip().lower()
    if content_type in _EXT_BY_CONTENT_TYPE:
        return _EXT_BY_CONTENT_TYPE[content_type]
    path = urlparse(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def image_filename(url: str, index: int, content_type: str = "") -> str:
    """Stable, human-ordered filename for one image URL."""
    digest = hashlib.md5(url.encode()).hexdigest()[:10]
    return f"{index:03d}_{digest}{_extension(url, content_type)}"


class ImageDownloader:
    """Fetch article images into a local folder (concurrently)."""

    def __init__(
        self,
        output_dir: Optional[str] = None,
        timeout: int = 20,
        max_images: int = 30,
        proxy: Optional[str] = None,
        min_bytes: int = 1024,
        max_workers: int = 4,
    ):
        self.output_dir = Path(output_dir) if output_dir else resolve_export_dir()
        self.timeout = timeout
        self.max_images = max_images
        self.proxy = proxy
        # WeChat serves a 1px placeholder for hotlink-blocked requests.
        self.min_bytes = min_bytes
        self.max_workers = max(1, int(max_workers or 1))
        self._local = threading.local()
        self.session = requests.Session() if HAS_REQUESTS else None
        if self.session is not None:
            self.session.headers.update({
                "User-Agent": USER_AGENTS[0],
                "Referer": "https://mp.weixin.qq.com/",
            })
            if proxy:
                self.session.proxies = {"http": proxy, "https": proxy}

    def _resolve_session(self):
        """Session for the current thread.

        A caller-injected non-``requests`` session (tests, custom clients) is
        used as-is, and single-threaded mode uses the configured session
        directly. Otherwise each worker thread gets its own clone with the
        same headers/proxies, because ``requests.Session`` is not thread-safe.
        """
        sess = self.session
        if sess is None or not HAS_REQUESTS or not isinstance(sess, requests.Session):
            return sess
        if self.max_workers <= 1:
            return sess
        local = getattr(self._local, "session", None)
        if local is None:
            local = requests.Session()
            local.headers.update(sess.headers)
            local.proxies = dict(sess.proxies)
            self._local.session = local
        return local

    def download(self, url: str, target_dir: Path, index: int = 1) -> Optional[str]:
        """Download one image. Returns the local path, or None on failure."""
        sess = self._resolve_session()
        if sess is None:
            logger.warning("requests 未安装，跳过图片下载")
            return None
        if not url or url.startswith("data:"):
            return None
        try:
            resp = sess.get(url, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.content
            if len(payload) < self.min_bytes:
                logger.info(f"跳过占位图({len(payload)}B): {url[:60]}")
                return None
            name = image_filename(url, index, resp.headers.get("Content-Type", ""))
            path = Path(target_dir) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            return str(path)
        except Exception as e:
            logger.warning(f"图片下载失败 {url[:60]}: {e}")
            return None

    def _download_batch(
        self, tasks: List[Tuple[str, Path, int]]
    ) -> List[Optional[str]]:
        """Download ``(url, target_dir, index)`` tasks concurrently, in order."""
        if not tasks:
            return []
        workers = resolve_workers(self.max_workers, len(tasks))
        outcomes = map_concurrent(
            lambda task: self.download(*task), tasks, max_workers=workers
        )
        paths: List[Optional[str]] = []
        for (url, _target, _index), outcome in zip(tasks, outcomes):
            if outcome.error is not None:
                logger.warning(f"图片下载异常 {url[:60]}: {outcome.error}")
                paths.append(None)
            else:
                paths.append(outcome.value)
        return paths

    def _article_dir(self, article: Dict[str, Any],
                     folder_name: Optional[str] = None) -> Path:
        """Target folder for one article's images."""
        title = article.get("title") or folder_name or "article"
        base = folder_name or title
        if not folder_name:
            # Same-title articles would otherwise share one folder and mix
            # their images on disk.
            link = article.get("link") or article.get("url") or ""
            if link:
                base = f"{title}-{article_id_from_url(link)[:8]}"
        return ensure_dir(self.output_dir / sanitize_filename(base, max_len=50))

    @staticmethod
    def _tasks_for(images: List[Any], target: Path, limit: int) -> List[Tuple[str, Path, int]]:
        tasks: List[Tuple[str, Path, int]] = []
        for i, image in enumerate(images[:limit], 1):
            src = image.get("src", "") if isinstance(image, dict) else str(image)
            tasks.append((src, target, i))
        return tasks

    def download_article_images(
        self,
        article: Dict[str, Any],
        folder_name: Optional[str] = None,
        rewrite_markdown: bool = True,
    ) -> Dict[str, Any]:
        """Download every image of one article into its own subfolder."""
        images = article.get("images") or []
        title = article.get("title") or folder_name or "article"
        target = self._article_dir(article, folder_name)

        tasks = self._tasks_for(images, target, self.max_images)
        paths = self._download_batch(tasks)

        mapping: Dict[str, str] = {}
        failures = 0
        for (src, _dir, _index), local in zip(tasks, paths):
            if local:
                mapping[src] = os.path.relpath(local, target)
            else:
                failures += 1

        result = {
            "title": title,
            "image_dir": str(target),
            "downloaded": len(mapping),
            "failed": failures,
            "total": len(images),
            "mapping": mapping,
        }

        if rewrite_markdown and mapping:
            result["content_markdown"] = rewrite_image_links(
                article.get("content_markdown", ""), mapping
            )
        return result

    def download_for_articles(
        self,
        articles: List[Dict[str, Any]],
        max_articles: int = 20,
    ) -> Dict[str, Any]:
        """Bulk download; each article gets its own image folder.

        All images across the selected articles share one worker pool, so a
        batch of one-image articles is as parallel as a single multi-image
        article (no nested pools).
        """
        plans = []
        all_tasks: List[Tuple[str, Path, int]] = []
        for article in articles[:max_articles]:
            if not article.get("images"):
                continue
            target = self._article_dir(article)
            tasks = self._tasks_for(article.get("images") or [], target, self.max_images)
            all_tasks.extend(tasks)
            plans.append((article, target, len(tasks)))

        paths = self._download_batch(all_tasks)

        folders: Dict[str, str] = {}
        downloaded = 0
        failed = 0
        cursor = 0
        for article, target, count in plans:
            chunk = paths[cursor:cursor + count]
            cursor += count
            ok = sum(1 for path in chunk if path)
            downloaded += ok
            failed += count - ok
            folders[article.get("title") or "article"] = str(target)
        return {
            "articles_processed": len(folders),
            "images_downloaded": downloaded,
            "images_failed": failed,
            "folders": folders,
        }


def rewrite_image_links(markdown: str, mapping: Dict[str, str]) -> str:
    """Swap remote image URLs for the local relative paths we just saved."""
    if not markdown:
        return markdown
    for src, local in mapping.items():
        markdown = markdown.replace(src, local)
    return markdown


def extract_image_urls(markdown_or_html: str) -> List[str]:
    """Pull image URLs out of Markdown/HTML text (data: URIs ignored)."""
    urls = re.findall(r'!?\[[^\]]*\]\((https?://[^)\s]+)\)', markdown_or_html)
    urls += re.findall(r'<img[^>]+(?:data-src|src)="(https?://[^"]+)"', markdown_or_html)
    result = []
    for url in urls:
        if url not in result:
            result.append(url)
    return result
