"""Direct URL scraper: process user-provided WeChat article URLs."""

import inspect
import re
from typing import Any, Dict, List, Optional

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.utils import (
    is_wechat_article_link, extract_urls, canonicalize_url, get_logger,
)
from .article_fetcher import ArticleFetcher


logger = get_logger("direct-url")


def _accepts_kwarg(func, name: str) -> bool:
    """Whether ``func`` accepts keyword ``name`` (fake fetchers in tests do not)."""
    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


class DirectUrlScraper:
    """Scrape articles from user-provided URLs (single, list, or mixed text)."""

    def __init__(self, fetcher: Optional[ArticleFetcher] = None):
        self.fetcher = fetcher or ArticleFetcher()
        self.last_skipped: List[str] = []

    def _fetch(self, urls: List[str], max_workers: Optional[int] = None):
        if max_workers is not None and _accepts_kwarg(
            self.fetcher.fetch_articles, "max_workers"
        ):
            return self.fetcher.fetch_articles(urls, max_workers=max_workers)
        return self.fetcher.fetch_articles(urls)

    def scrape_urls(self, urls: List[str],
                    max_workers: Optional[int] = None) -> List[Dict[str, Any]]:
        """Scrape articles from a list of URLs.

        Accepts both direct `mp.weixin.qq.com` links and the Sogou
        `/link?url=` redirect that search results return — the fetcher resolves
        the latter's JS two-hop redirect. Non-article links are recorded in
        `last_skipped` instead of failing silently, so the caller can tell the
        user what was dropped. Canonical duplicates are fetched once.
        ``max_workers`` overrides the fetcher's worker count for this call.
        """
        wechat_urls: List[str] = []
        skipped: List[str] = []
        seen: set = set()
        for url in urls:
            if not is_wechat_article_link(url):
                skipped.append(url)
                continue
            key = canonicalize_url(url) or url
            if key in seen:
                continue
            seen.add(key)
            wechat_urls.append(url)

        self.last_skipped = skipped
        if skipped:
            logger.warning(f"跳过 {len(skipped)} 个非微信文章链接")

        if not wechat_urls:
            logger.error("没有找到有效的微信公众号文章链接")
            return []

        return self._fetch(wechat_urls, max_workers=max_workers)

    def scrape_from_text(self, text: str,
                         max_workers: Optional[int] = None) -> List[Dict[str, Any]]:
        """Extract and scrape WeChat article URLs from mixed text."""
        urls = extract_urls(text)
        if not urls:
            logger.warning("文本中未找到 URL")
            return []
        return self.scrape_urls(urls, max_workers=max_workers)

    def scrape_from_file(self, file_path: str,
                         max_workers: Optional[int] = None) -> List[Dict[str, Any]]:
        """Read URLs from a file (one per line or mixed text) and scrape."""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                text = f.read()
        except UnicodeDecodeError:
            with open(file_path, "r", encoding="gbk") as f:
                text = f.read()

        return self.scrape_from_text(text, max_workers=max_workers)
