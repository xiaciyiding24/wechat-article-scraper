"""Fetch full article content from WeChat article URLs."""

import copy
import json
import threading
import time
import random
from typing import Any, Dict, List, Optional
from pathlib import Path

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.utils import (
    RateLimiter, get_logger, USER_AGENTS,
    is_wechat_url, is_wechat_article_link, article_id_from_url, canonicalize_url,
    is_sogou_link_url, resolve_sogou_redirect,
    sanitize_filename, save_json, merge_article, parse_pub_date, detect_blocked,
    file_size_str, fetch_with_retry,
    DEFAULT_DATA_DIR, resolve_state_dir,
)
from core.concurrency import AbortedError, map_concurrent, resolve_workers
from core.article_parser import parse_article_html, extract_article_meta_from_html
from core.dedup import Deduplicator


logger = get_logger("article-fetcher")

# Error message for URLs skipped by the circuit breaker.
ABORT_MESSAGE = "aborted: 连续命中验证/限流页，已停止后续请求"


class ArticleFetcher:
    """Fetch and parse full WeChat article content from URLs.

    Multi-threaded by default: ``fetch_articles`` / ``enrich_articles`` spread
    URLs over a bounded thread pool while the shared :class:`RateLimiter`
    keeps the request *start* rate unchanged, so concurrency hides network
    latency instead of raising the load on Sogou / WeChat.  Every shared
    structure (stats, cache directory, cookie jar, in-flight URL table) is
    guarded, and a circuit breaker stops the batch after repeated captcha
    pages.
    """

    def __init__(
        self,
        rate_limit_min: float = 2.0,
        rate_limit_max: float = 5.0,
        proxy: Optional[str] = None,
        save_raw_html: bool = False,
        cache_dir: Optional[Path] = None,
        cache_max_age_days: Optional[float] = None,
        cache_max_entries: Optional[int] = None,
        timeout: int = 20,
        retry_max_attempts: int = 3,
        retry_backoff: float = 2.0,
        retry_max_wait: float = 60.0,
        retry_jitter: float = 0.5,
        max_workers: int = 4,
        abort_after_blocked: int = 3,
    ):
        if not HAS_REQUESTS:
            raise ImportError("需要安装 requests: pip install requests")

        self.limiter = RateLimiter(rate_limit_min, rate_limit_max)
        self.proxy = proxy
        self.save_raw_html = save_raw_html
        self.timeout = timeout
        self.retry_max_attempts = retry_max_attempts
        self.retry_backoff = retry_backoff
        self.retry_max_wait = retry_max_wait
        self.retry_jitter = retry_jitter
        self.max_workers = max(1, int(max_workers or 1))
        # 0 disables the circuit breaker.
        self.abort_after_blocked = max(0, int(abort_after_blocked or 0))
        # 缓存是纯文本 JSON，放在 data 目录；导出产物才走 tempdir。
        self.cache_dir = Path(cache_dir) if cache_dir else (resolve_state_dir() / "cache")
        self.cache_max_age_days = cache_max_age_days
        self.cache_max_entries = cache_max_entries
        self.session = requests.Session()
        self._setup_session()
        self._local = threading.local()
        self._stats_lock = threading.Lock()
        self.stats = {"requested": 0, "cache_hits": 0, "fetched": 0, "failed": 0,
                      "retries": 0}
        self._cache_lock = threading.RLock()
        self._saves_since_prune = 0
        self._flight_lock = threading.Lock()
        self._inflight: Dict[str, Dict[str, Any]] = {}

    # -- counters --

    def _bump(self, key: str, amount: int = 1) -> None:
        """Thread-safe stats increment (``stats[k] += 1`` loses updates)."""
        if not amount:
            return
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + amount

    # -- sessions --

    def _setup_session(self):
        self.session.headers.update({
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        })
        if self.proxy:
            self.session.proxies = {"http": self.proxy, "https": self.proxy}

    def _clone_session(self, template: "requests.Session") -> "requests.Session":
        """Per-thread clone sharing the template's cookie jar.

        ``requests.Session`` is not documented as thread-safe (its header dict
        and connection pool are shared mutable state). Clones carry the same
        headers/proxies and the *same* cookie jar, so cookies set by the Sogou
        search workers are visible to every fetch worker.
        """
        clone = requests.Session()
        clone.headers.update(template.headers)
        clone.proxies = dict(template.proxies)
        clone.cookies = template.cookies
        return clone

    def _thread_session(self, session=None):
        """Session for the current thread.

        Injected non-``requests`` clients (test fakes, custom clients) are
        used as-is. Real sessions are used directly in single-threaded mode
        and cloned per thread once workers are enabled.
        """
        sess = session if session is not None else self.session
        if not HAS_REQUESTS or not isinstance(sess, requests.Session):
            return sess
        if self.max_workers <= 1:
            return sess
        bucket = getattr(self._local, "sessions", None)
        if bucket is None:
            bucket = {}
            self._local.sessions = bucket
        key = id(sess)
        clone = bucket.get(key)
        if clone is None:
            clone = self._clone_session(sess)
            bucket[key] = clone
        return clone

    def _get(self, sess, url: str, rate_limit: bool = True,
             stop_event: Optional[threading.Event] = None, **kwargs) -> "requests.Response":
        """GET that retries transient failures only (429/5xx/timeouts).

        Every attempt (including retries) passes through the shared rate
        limiter, so a retry cannot jump the queue and stampede the site.
        """
        attempts = [0]

        def send():
            attempts[0] += 1
            if rate_limit:
                self.limiter.wait(stop_event=stop_event)
            return sess.get(url, timeout=self.timeout, allow_redirects=True, **kwargs)

        try:
            response, _ = fetch_with_retry(
                send,
                max_attempts=self.retry_max_attempts,
                backoff=self.retry_backoff,
                max_wait=self.retry_max_wait,
                jitter=self.retry_jitter,
                logger=logger,
                stop_event=stop_event,
            )
        finally:
            # Counted in `finally`: an all-attempts-failed request is exactly
            # the case the counter has to report.
            self._bump("retries", max(0, attempts[0] - 1))
        return response

    # -- single flight --

    def _claim_flight(self, url: str):
        """Return ``(flight, is_leader)`` for a URL being fetched right now.

        Two workers asking for the same URL at once would both miss the cache
        and both hit the network; the follower waits for the leader's result
        instead. The follower gets a deep copy so callers cannot mutate the
        shared record.
        """
        with self._flight_lock:
            flight = self._inflight.get(url)
            if flight is None:
                flight = {"event": threading.Event(), "result": None}
                self._inflight[url] = flight
                return flight, True
            return flight, False

    def _await_flight(self, flight) -> Optional[Dict[str, Any]]:
        timeout = max(60.0, self.timeout * (self.retry_max_attempts + 2) * 2.0)
        if not flight["event"].wait(timeout):
            return None
        result = flight["result"]
        return copy.deepcopy(result) if result is not None else None

    def _release_flight(self, url: str, flight, article: Optional[Dict[str, Any]]) -> None:
        flight["result"] = copy.deepcopy(article) if article is not None else None
        with self._flight_lock:
            if self._inflight.get(url) is flight:
                del self._inflight[url]
        flight["event"].set()

    # -- fetching --

    def fetch_article(self, url: str, session=None,
                      stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
        """Fetch and parse a single article (thread-safe).

        Args:
            url: WeChat article URL.
            session: optional requests.Session to use instead of this
                fetcher's own. Sogou only releases a `/link?url=` redirect to a
                client carrying the cookies from the search page, so pass the
                searcher's session or it answers with the antispider wall.
            stop_event: optional circuit-breaker event; once set, this call
                returns an ``aborted`` error article without sending requests.

        Returns:
            Article dict with title, content, images, etc.
        """
        self._bump("requested")

        # Cache check happens before any rate-limit wait: serving a cached
        # article used to sleep 2-5 s first, which made cache hits as slow as
        # network fetches.
        cached = self._load_cache(url)
        if cached:
            self._bump("cache_hits")
            logger.info(f"缓存命中: {cached.get('title', url[:50])}")
            return cached

        flight, is_leader = self._claim_flight(url)
        if not is_leader:
            shared = self._await_flight(flight)
            if shared is not None:
                self._bump("cache_hits")
                logger.info(f"合并并发请求: {shared.get('title', url[:50])}")
                return shared
            # Leader never produced a result (timed out); fetch independently
            # with a private flight so we do not disturb the leader's state.
            flight = {"event": threading.Event(), "result": None}

        article: Optional[Dict[str, Any]] = None
        try:
            article = self._fetch_uncached(url, session=session, stop_event=stop_event)
        finally:
            self._release_flight(url, flight, article)
        return article

    def _fetch_uncached(self, url: str, session=None,
                        stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
        sess = self._thread_session(session)
        try:
            resp = self._get(sess, url, stop_event=stop_event)
            resp.raise_for_status()
            resp.encoding = "utf-8"
            html = resp.text

            # Sogou /link is a JS wrapper page, not an HTTP redirect.
            if is_sogou_link_url(resp.url or url):
                target = resolve_sogou_redirect(html)
                if target:
                    logger.info(f"搜狗跳转目标: {target[:60]}")
                    # The target is mp.weixin.qq.com rather than Sogou, so it
                    # is not spaced against Sogou's rate budget a second time.
                    resp = self._get(sess, target, rate_limit=False,
                                     stop_event=stop_event, headers={"Referer": url})
                    resp.raise_for_status()
                    resp.encoding = "utf-8"
                    html = resp.text
                else:
                    logger.warning(f"未能从搜狗跳转页解析出目标: {url[:60]}")
        except AbortedError:
            self._bump("failed")
            logger.warning(f"已中止，跳过: {url[:60]}")
            return self._error_article(url, ABORT_MESSAGE)
        except Exception as e:
            self._bump("failed")
            logger.error(f"获取失败 {url[:60]}: {e}")
            return self._error_article(url, str(e))

        if detect_blocked(html):
            self._bump("failed")
            logger.warning(f"目标站点返回验证/限流页: {url[:60]}")
            return self._error_article(url, "blocked: 返回验证页，请降速或配置代理")

        self._bump("fetched")

        # Parse
        article = parse_article_html(html, url)

        # Enhance with meta extraction
        meta = extract_article_meta_from_html(html)
        for field in ("title", "author", "account", "pub_date", "summary"):
            if not article.get(field) and meta.get(field):
                article[field] = meta[field]
        if not article.get("summary") and meta.get("description"):
            article["summary"] = meta["description"]
        # Sogou links are redirects; prefer the page's canonical mp.weixin URL.
        canonical = meta.get("canonical_url") or resp.url
        if canonical and is_wechat_url(canonical):
            article["link"] = canonical
        pub = parse_pub_date(article.get("pub_date"))
        if pub:
            article["pub_date"] = pub.isoformat()
        article["source"] = "direct"
        article["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        # Save to cache
        self._save_cache(url, article)
        # Sogou tokens change every search, so also cache under the stable
        # article URL or the next run re-fetches the same page.
        resolved = article.get("link", "")
        if resolved and resolved != url and is_wechat_url(resolved):
            self._save_cache(resolved, article)

        # Save raw HTML if configured
        if self.save_raw_html:
            raw_path = self.cache_dir / "raw" / f"{article_id_from_url(url)}.html"
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            raw_path.write_text(html, encoding="utf-8")

        logger.info(f"已获取: {article.get('title', url[:50])} ({article.get('word_count', 0)} 字)")
        return article

    def _fetch_many(self, urls: List[str], session=None,
                    max_workers: Optional[int] = None) -> List[Dict[str, Any]]:
        """Fetch URLs concurrently, returning one article per URL in order.

        Worker exceptions become error articles instead of cancelling the
        batch. A circuit breaker sets the shared stop event once
        ``abort_after_blocked`` captcha pages pile up (reset by a successful
        fetch); URLs not started yet return ``aborted`` error articles.
        """
        if not urls:
            return []
        configured = self.max_workers if max_workers is None else max_workers
        workers = resolve_workers(configured, len(urls))
        stop_event = threading.Event()
        streak_lock = threading.Lock()
        streak = {"blocked": 0}

        def task(url: str) -> Dict[str, Any]:
            if stop_event.is_set():
                return self._error_article(url, ABORT_MESSAGE)
            logger.info(f"正在获取: {url[:60]}")
            article = self.fetch_article(url, session=session, stop_event=stop_event)
            err = str(article.get("error") or "")
            with streak_lock:
                if err.startswith("blocked"):
                    streak["blocked"] += 1
                    if (self.abort_after_blocked
                            and streak["blocked"] >= self.abort_after_blocked):
                        stop_event.set()
                elif not err:
                    streak["blocked"] = 0
            return article

        outcomes = map_concurrent(task, urls, max_workers=workers, stop_event=stop_event)
        articles: List[Dict[str, Any]] = []
        for url, outcome in zip(urls, outcomes):
            if outcome.error is not None:
                if isinstance(outcome.error, AbortedError):
                    articles.append(self._error_article(url, ABORT_MESSAGE))
                else:
                    articles.append(self._error_article(
                        url, f"{type(outcome.error).__name__}: {outcome.error}"
                    ))
            else:
                articles.append(outcome.value)
        return articles

    def fetch_articles(
        self,
        urls: List[str],
        deduplicate: bool = True,
        session=None,
        max_workers: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch multiple articles from URLs (concurrently, order preserved).

        Args:
            urls: List of WeChat article URLs.
            deduplicate: Whether to remove duplicates.
            session: optional shared requests.Session (see fetch_article).
            max_workers: override the instance worker count for this call.

        Returns:
            List of article dicts.
        """
        # Canonical URL dedup before any request: tracking-param variants of
        # one article used to be downloaded twice and only then discarded.
        unique_urls: List[str] = []
        seen = set()
        for url in urls:
            key = canonicalize_url(url) or url
            if key in seen:
                continue
            seen.add(key)
            unique_urls.append(url)

        fetched = self._fetch_many(unique_urls, session=session, max_workers=max_workers)

        # Scoped to this call: the fetcher is a process-wide singleton, so
        # reusing one Deduplicator would make the second batch drop titles
        # already seen in the first — articles vanish with no error at all.
        dedup = Deduplicator()
        articles: List[Dict[str, Any]] = []
        for article in fetched:
            if deduplicate and dedup.is_duplicate(article):
                logger.info(f"跳过重复: {article.get('title', article.get('link', '')[:50])}")
                continue
            if deduplicate:
                dedup.mark_seen(article)
            articles.append(article)
        return articles

    def enrich_articles(
        self,
        articles: List[Dict[str, Any]],
        keep_search_meta: bool = True,
        session=None,
        max_workers: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Enrich articles that have URLs but no content (concurrently).

        A failed fetch keeps the original search metadata (title, snippet,
        account, pub_date) instead of overwriting it with an empty article.
        Sogou `/link?url=` redirects are followed too — they are what search
        results actually return.  Articles sharing one canonical link are
        fetched once and the result is merged into each of them.
        """
        result: List[Optional[Dict[str, Any]]] = [None] * len(articles)
        pending: List[str] = []
        targets: Dict[str, List[int]] = {}

        for index, article in enumerate(articles):
            if article.get("content_text"):
                result[index] = article
                continue
            link = article.get("link", "")
            if not (link and is_wechat_article_link(link)):
                result[index] = article
                continue
            key = canonicalize_url(link) or link
            if key not in targets:
                targets[key] = []
                pending.append(link)
            targets[key].append(index)

        fetched_by_key: Dict[str, Dict[str, Any]] = {}
        if pending:
            fetched = self._fetch_many(pending, session=session, max_workers=max_workers)
            fetched_by_key = dict(zip(targets.keys(), fetched))

        for key, indices in targets.items():
            fetched_article = fetched_by_key[key]
            for index in indices:
                article = articles[index]
                link = article.get("link", "")
                if fetched_article.get("error"):
                    logger.warning(
                        f"全文获取失败，保留搜索结果: {article.get('title', link[:50])}"
                    )
                    result[index] = article
                    continue
                if keep_search_meta:
                    merged = merge_article(article, copy.deepcopy(fetched_article))
                else:
                    merged = copy.deepcopy(fetched_article)
                merged["link"] = fetched_article.get("link") or link
                merged["search_link"] = link
                result[index] = merged
        return result  # type: ignore[return-value]

    # -- Cache --

    def _cache_path(self, url: str) -> Path:
        return self.cache_dir / f"{article_id_from_url(url)}.json"

    def _load_cache(self, url: str) -> Optional[Dict[str, Any]]:
        path = self._cache_path(url)
        if not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if self.cache_max_age_days is not None:
            try:
                import datetime as _dt
                mtime = _dt.datetime.fromtimestamp(path.stat().st_mtime)
                age_days = (_dt.datetime.now() - mtime).total_seconds() / 86400
                if age_days > self.cache_max_age_days:
                    logger.info(f"缓存过期({age_days:.1f}天): {url[:50]}")
                    return None
            except OSError:
                return None
        if data.get("error"):
            return None  # never serve a cached failure
        # Hand out a copy: callers mutate the article (merge_article writes
        # link/search_link) and the cache file is shared between threads.
        return copy.deepcopy(data)

    def _save_cache(self, url: str, article: Dict[str, Any]):
        try:
            with self._cache_lock:
                save_json(article, self._cache_path(url))
                self._saves_since_prune += 1
                prune_now = self._prune_due_locked()
            if prune_now:
                self._prune_cache()
        except Exception as e:
            logger.warning(f"缓存保存失败: {e}")

    def _prune_due_locked(self) -> bool:
        """Whether enough saves accumulated to pay for a directory scan."""
        limit = self.cache_max_entries
        if not limit or limit <= 0:
            return False
        every = max(1, min(25, int(limit) // 10 or 1))
        if self._saves_since_prune < every:
            return False
        self._saves_since_prune = 0
        return True

    def _prune_cache(self) -> int:
        """Drop the oldest entries once the cache exceeds `cache_max_entries`.

        A long-running skill otherwise grows data/cache without bound; the
        newest N pages are the ones an incremental crawl is most likely to
        re-read.  ``_save_cache`` only triggers this every few saves: scanning
        the directory on every article was a measurable cost at 500+ entries.
        """
        limit = self.cache_max_entries
        if not limit or limit <= 0 or not self.cache_dir.exists():
            return 0

        def _mtime(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        with self._cache_lock:
            files = sorted(self.cache_dir.glob("*.json"), key=_mtime)
            excess = len(files) - int(limit)
            removed = 0
            for path in files[:max(0, excess)]:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
        if removed:
            logger.info(f"缓存超过 {limit} 条，已清理最旧 {removed} 条")
        return removed

    def clear_cache(self) -> int:
        """Delete all cached articles. Returns the number of entries removed."""
        import shutil
        with self._cache_lock:
            removed = 0
            if self.cache_dir.exists():
                removed = len(list(self.cache_dir.glob("*.json")))
                shutil.rmtree(self.cache_dir, ignore_errors=True)
        if removed:
            logger.info(f"缓存已清除（{removed} 条）")
        return removed

    def cache_status(self) -> Dict[str, Any]:
        """Report cache size and fetch counters — no network access."""
        files = list(self.cache_dir.glob("*.json")) if self.cache_dir.exists() else []
        total_bytes = 0
        for f in files:
            try:
                total_bytes += f.stat().st_size
            except OSError:
                continue
        with self._stats_lock:
            counters = dict(self.stats)
        return {
            "cache_dir": str(self.cache_dir),
            "entries": len(files),
            "size_bytes": total_bytes,
            "size_human": file_size_str(total_bytes),
            "max_age_days": self.cache_max_age_days,
            "max_entries": self.cache_max_entries,
            "counters": counters,
        }

    def _error_article(self, url: str, error: str) -> Dict[str, Any]:
        return {
            "title": "",
            "link": url,
            "account": "",
            "author": "",
            "pub_date": None,
            "content_text": "",
            "content_markdown": "",
            "images": [],
            "word_count": 0,
            "source": "direct",
            "error": error,
        }
