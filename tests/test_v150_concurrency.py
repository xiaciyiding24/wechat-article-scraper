# -*- coding: utf-8 -*-
"""v1.5.0 并发回归：线程安全限速、并发抓取、异常隔离、熔断、单飞、缓存原子写。"""

import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.concurrency import (
    AbortedError, TaskResult, map_concurrent, resolve_workers,
)
from core.utils import RateLimiter, fetch_with_retry, get_logger, save_json


ARTICLE_TMPL = """<html><head>
<meta property="og:title" content="{title}">
<meta property="og:url" content="{url}">
</head><body><div id="js_content"><p>正文 {title}</p></div></body></html>"""


class Resp:
    def __init__(self, status=200, text="", headers=None, url=""):
        self.status_code = status
        self._text = text
        self.headers = dict(headers or {})
        self.url = url
        self.encoding = "utf-8"

    @property
    def text(self):
        return self._text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class SlowSession:
    """Thread-safe fake session: every URL yields an article named after it."""

    def __init__(self, delay=0.0, fail_urls=(), blocked_urls=()):
        self.delay = delay
        self.fail_urls = set(fail_urls)
        self.blocked_urls = set(blocked_urls)
        self.calls = []
        self.headers = {}
        self.proxies = {}
        self._lock = threading.Lock()

    def get(self, url, timeout=None, allow_redirects=True, headers=None):
        with self._lock:
            self.calls.append(url)
        if self.delay:
            time.sleep(self.delay)
        if url in self.fail_urls:
            raise RuntimeError("simulated network failure")
        if url in self.blocked_urls:
            return Resp(200, "<html>antispider 请输入验证码</html>", url=url)
        title = url.rsplit("/", 1)[-1] or "article"
        return Resp(200, ARTICLE_TMPL.format(title=title, url=url), url=url)


class SeqSession:
    """Queue of responses for retry tests."""

    def __init__(self, items):
        self.items = list(items)
        self.calls = []
        self.headers = {}
        self.proxies = {}

    def get(self, url, timeout=None, allow_redirects=True, headers=None):
        self.calls.append(url)
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def mcp():
    import mcp_server
    return mcp_server


@pytest.fixture
def make_fetcher(tmp_path):
    from scrapers.article_fetcher import ArticleFetcher

    def _make(**overrides):
        options = dict(rate_limit_min=0, rate_limit_max=0,
                       cache_dir=tmp_path / "cache")
        options.update(overrides)
        return ArticleFetcher(**options)

    return _make


# ---------------------------------------------------------------------------
# RateLimiter: thread-safe slot reservation
# ---------------------------------------------------------------------------

class TestRateLimiterConcurrency:
    def test_slots_are_spaced_across_threads(self):
        limiter = RateLimiter(min_delay=0.03, max_delay=0.03)
        stamps = []
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            limiter.wait()
            with lock:
                stamps.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        stamps.sort()
        gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
        assert len(gaps) == 3
        assert all(gap >= 0.02 for gap in gaps), gaps

    def test_first_call_is_immediate(self):
        limiter = RateLimiter(min_delay=2.0, max_delay=2.0)
        started = time.monotonic()
        limiter.wait()
        assert time.monotonic() - started < 0.3

    def test_stop_event_interrupts_wait(self):
        limiter = RateLimiter(min_delay=5.0, max_delay=5.0)
        limiter.wait()  # reserves the first slot, next slot is 5 s away
        stop = threading.Event()
        stop.set()
        started = time.monotonic()
        limiter.wait(stop_event=stop)
        assert time.monotonic() - started < 0.5

    def test_zero_delay_never_sleeps(self):
        limiter = RateLimiter(min_delay=0, max_delay=0)
        started = time.monotonic()
        for _ in range(20):
            limiter.wait()
        assert time.monotonic() - started < 0.2

    def test_max_below_min_is_clamped(self):
        limiter = RateLimiter(min_delay=0.5, max_delay=0.1)
        assert limiter.max_delay == 0.5


# ---------------------------------------------------------------------------
# map_concurrent: order, exception isolation, degradation
# ---------------------------------------------------------------------------

class TestMapConcurrent:
    def test_preserves_input_order(self):
        def func(value):
            time.sleep((5 - value) * 0.01)
            return value * 2

        results = map_concurrent(func, range(5), max_workers=4)
        assert [r.value for r in results] == [0, 2, 4, 6, 8]
        assert all(r.ok for r in results)

    def test_exception_is_isolated_per_item(self):
        def func(value):
            if value == 2:
                raise ValueError("bad item")
            return value

        results = map_concurrent(func, range(5), max_workers=4)
        assert len(results) == 5
        assert isinstance(results[2].error, ValueError)
        assert [r.value for i, r in enumerate(results) if i != 2] == [0, 1, 3, 4]

    def test_single_worker_runs_inline_on_caller_thread(self):
        names = []

        def func(value):
            names.append(threading.current_thread().name)
            return value

        results = map_concurrent(func, [1, 2, 3], max_workers=1)
        assert [r.value for r in results] == [1, 2, 3]
        assert set(names) == {threading.current_thread().name}

    def test_stop_event_short_circuits_remaining_items(self):
        stop = threading.Event()

        def func(value):
            if value == 1:
                stop.set()
            return value

        results = map_concurrent(func, [1, 2, 3], max_workers=1, stop_event=stop)
        assert results[0].value == 1
        assert isinstance(results[1].error, AbortedError)
        assert isinstance(results[2].error, AbortedError)

    def test_empty_input_returns_empty(self):
        assert map_concurrent(lambda x: x, [], max_workers=4) == []

    def test_worker_count_is_clamped(self):
        assert resolve_workers(0, 5) == 1
        assert resolve_workers(None, 5) == 1
        assert resolve_workers("garbage", 5) == 1
        assert resolve_workers(999, 3) == 3
        assert resolve_workers(4, 1) == 1
        assert resolve_workers(1000, 100) == 32

    def test_pool_failure_falls_back_to_inline(self, monkeypatch):
        import core.concurrency as cc

        def boom(*args, **kwargs):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(cc, "ThreadPoolExecutor", boom)
        results = map_concurrent(lambda x: x + 1, [1, 2, 3], max_workers=3)
        assert [r.value for r in results] == [2, 3, 4]


# ---------------------------------------------------------------------------
# fetch_with_retry: stop_event support
# ---------------------------------------------------------------------------

class TestFetchWithRetryStop:
    def test_preset_stop_event_aborts_before_send(self):
        stop = threading.Event()
        stop.set()
        called = []

        with pytest.raises(AbortedError):
            fetch_with_retry(lambda: called.append(1) or Resp(200),
                             max_attempts=3, stop_event=stop)
        assert called == []

    def test_stop_event_interrupts_backoff_sleep(self):
        stop = threading.Event()
        queue = [Resp(429), Resp(200, "ok")]
        timer = threading.Timer(0.05, stop.set)
        timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(AbortedError):
                fetch_with_retry(lambda: queue.pop(0), max_attempts=3,
                                 backoff=10.0, jitter=0, stop_event=stop)
        finally:
            timer.cancel()
        assert time.monotonic() - started < 1.0
        assert len(queue) == 1  # second attempt was never sent

    def test_custom_sleeper_still_honored(self):
        waits = []
        queue = [Resp(503), Resp(200, "ok")]
        resp, attempts = fetch_with_retry(
            lambda: queue.pop(0), max_attempts=2, backoff=1.0, jitter=0,
            sleeper=waits.append,
        )
        assert resp.status_code == 200 and attempts == 2
        assert waits == [1.0]


# ---------------------------------------------------------------------------
# ArticleFetcher: concurrent batch fetching
# ---------------------------------------------------------------------------

class TestConcurrentFetchArticles:
    def test_parallel_fetch_overlaps_latency(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/p{i}" for i in range(4)]
        fetcher = make_fetcher(max_workers=4)
        fetcher.session = SlowSession(delay=0.2)

        started = time.monotonic()
        articles = fetcher.fetch_articles(urls)
        elapsed = time.monotonic() - started

        assert [a["title"] for a in articles] == ["p0", "p1", "p2", "p3"]
        assert elapsed < 0.65, f"4 个 0.2s 的请求应并发完成，实际 {elapsed:.2f}s"

    def test_single_worker_stays_sequential(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/s{i}" for i in range(3)]
        fetcher = make_fetcher(max_workers=1)
        session = SlowSession(delay=0.1)
        fetcher.session = session

        started = time.monotonic()
        articles = fetcher.fetch_articles(urls)
        elapsed = time.monotonic() - started

        assert len(articles) == 3
        assert elapsed >= 0.27
        assert session.calls == urls

    def test_stats_are_exact_under_concurrency(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/n{i}" for i in range(12)]
        fetcher = make_fetcher(max_workers=6)
        fetcher.session = SlowSession(delay=0.01)

        articles = fetcher.fetch_articles(urls)

        assert len(articles) == 12
        assert fetcher.stats["fetched"] == 12
        assert fetcher.stats["requested"] == 12
        assert fetcher.stats["failed"] == 0
        assert fetcher.stats["retries"] == 0

    def test_one_failure_does_not_cancel_the_batch(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/f{i}" for i in range(4)]
        fetcher = make_fetcher(max_workers=4)
        fetcher.session = SlowSession(fail_urls={urls[1]})

        articles = fetcher.fetch_articles(urls)

        assert len(articles) == 4
        assert articles[1].get("error") and "simulated network failure" in articles[1]["error"]
        assert [a["title"] for i, a in enumerate(articles) if i != 1] == ["f0", "f2", "f3"]
        assert fetcher.stats["failed"] == 1
        assert fetcher.stats["fetched"] == 3

    def test_canonical_duplicate_urls_are_fetched_once(self, make_fetcher):
        fetcher = make_fetcher(max_workers=4)
        session = SlowSession()
        fetcher.session = session

        articles = fetcher.fetch_articles([
            "https://mp.weixin.qq.com/s/dup?chksm=1",
            "https://mp.weixin.qq.com/s/dup?scene=27",
        ])

        assert len(articles) == 1
        assert len(session.calls) == 1

    def test_same_url_single_flight(self, make_fetcher):
        url = "https://mp.weixin.qq.com/s/flight"
        fetcher = make_fetcher(max_workers=4)
        session = SlowSession(delay=0.2)
        fetcher.session = session
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait()
            results.append(fetcher.fetch_article(url))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert session.calls == [url]
        assert fetcher.stats["fetched"] == 1
        assert fetcher.stats["cache_hits"] == 1
        assert [a["title"] for a in results] == ["flight", "flight"]
        assert results[0] is not results[1]
        results[0]["title"] = "mutated"
        assert results[1]["title"] == "flight"

    def test_retries_are_spaced_by_the_limiter(self, make_fetcher):
        url = "https://mp.weixin.qq.com/s/retry"
        fetcher = make_fetcher(
            rate_limit_min=0.05, rate_limit_max=0.05,
            retry_max_attempts=2, retry_backoff=0.0, retry_jitter=0.0,
        )
        session = SeqSession([
            Resp(503),
            Resp(200, ARTICLE_TMPL.format(title="retry", url=url), url=url),
        ])
        fetcher.session = session

        started = time.monotonic()
        article = fetcher.fetch_article(url)
        elapsed = time.monotonic() - started

        assert article["title"] == "retry"
        assert len(session.calls) == 2
        assert fetcher.stats["retries"] == 1
        assert elapsed >= 0.04, "重试也必须重新排限速槽位"

    def test_worker_sessions_are_thread_local_and_share_cookies(self, make_fetcher):
        fetcher = make_fetcher(max_workers=4)
        template = fetcher.session
        seen = {}

        def grab(key):
            seen[key] = fetcher._thread_session()

        threads = [threading.Thread(target=grab, args=(key,)) for key in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert seen["a"] is not template and seen["b"] is not template
        assert seen["a"] is not seen["b"]
        assert seen["a"].cookies is template.cookies
        assert seen["a"].headers["User-Agent"] == template.headers["User-Agent"]

    def test_single_worker_uses_the_session_directly(self, make_fetcher):
        fetcher = make_fetcher(max_workers=1)
        assert fetcher._thread_session() is fetcher.session

    def test_injected_fake_session_is_not_cloned(self, make_fetcher):
        fetcher = make_fetcher(max_workers=4)
        fake = SlowSession()
        assert fetcher._thread_session(fake) is fake


# ---------------------------------------------------------------------------
# ArticleFetcher: enrich_articles concurrency
# ---------------------------------------------------------------------------

def _search_article(title, link):
    return {"title": title, "link": link, "account": "测试号",
            "snippet": "搜索摘要", "pub_date": None,
            "content_text": "", "content_markdown": "", "images": [],
            "word_count": 0}


class TestConcurrentEnrich:
    def test_enrich_preserves_order_and_merges_metadata(self, make_fetcher):
        arts = [_search_article(f"标题{i}", f"https://mp.weixin.qq.com/s/e{i}")
                for i in range(4)]
        fetcher = make_fetcher(max_workers=4)
        fetcher.session = SlowSession(delay=0.1)

        started = time.monotonic()
        out = fetcher.enrich_articles(arts)
        elapsed = time.monotonic() - started

        assert elapsed < 0.35
        # 抓取到的标题覆盖搜索标题（merge_article 语义），但顺序与搜索元数据保留
        assert [a["title"] for a in out] == ["e0", "e1", "e2", "e3"]
        assert [a["search_link"] for a in out] == [a["link"] for a in arts]
        assert all(a["content_text"] for a in out)
        assert all(a["account"] == "测试号" for a in out)
        assert all(a["snippet"] == "搜索摘要" for a in out)

    def test_shared_canonical_link_is_fetched_once(self, make_fetcher):
        arts = [
            _search_article("甲", "https://mp.weixin.qq.com/s/same?chksm=1"),
            _search_article("乙", "https://mp.weixin.qq.com/s/same?scene=2"),
            _search_article("丙", "https://mp.weixin.qq.com/s/other"),
        ]
        fetcher = make_fetcher(max_workers=4)
        session = SlowSession()
        fetcher.session = session

        out = fetcher.enrich_articles(arts)

        assert len(session.calls) == 2
        assert all(a["content_text"] for a in out)
        assert [a["search_link"] for a in out] == [a["link"] for a in arts]
        assert [a["title"] for a in out] == ["same?chksm=1", "same?chksm=1", "other"]

    def test_failed_fetch_keeps_search_metadata(self, make_fetcher):
        arts = [
            _search_article("坏的", "https://mp.weixin.qq.com/s/bad"),
            _search_article("好的", "https://mp.weixin.qq.com/s/good"),
        ]
        fetcher = make_fetcher(max_workers=4)
        fetcher.session = SlowSession(blocked_urls={arts[0]["link"]})

        out = fetcher.enrich_articles(arts)

        assert out[0]["title"] == "坏的" and out[0]["account"] == "测试号"
        assert not out[0].get("content_text")
        assert out[1]["content_text"]

    def test_articles_with_content_or_foreign_links_are_not_fetched(self, make_fetcher):
        fetcher = make_fetcher(max_workers=4)
        session = SlowSession()
        fetcher.session = session
        arts = [
            {"title": "已有正文", "link": "https://mp.weixin.qq.com/s/x",
             "content_text": "正文"},
            {"title": "外链", "link": "https://example.com/x"},
        ]
        out = fetcher.enrich_articles(arts)
        assert session.calls == []
        assert out[0] is arts[0] and out[1] is arts[1]


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

class TestCircuitBreaker:
    def test_consecutive_blocked_pages_abort_remaining(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/b{i}" for i in range(6)]
        fetcher = make_fetcher(max_workers=2, abort_after_blocked=2)
        session = SlowSession(blocked_urls=set(urls))
        fetcher.session = session

        articles = fetcher.fetch_articles(urls, deduplicate=False)

        assert len(articles) == 6
        assert all(a.get("error") for a in articles)
        blocked = [a for a in articles if a["error"].startswith("blocked")]
        aborted = [a for a in articles if a["error"].startswith("aborted")]
        assert len(blocked) >= 2
        assert len(aborted) >= 2
        assert len(session.calls) <= 4, "熔断后不应继续请求剩余链接"

    def test_abort_after_blocked_zero_disables_breaker(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/z{i}" for i in range(4)]
        fetcher = make_fetcher(max_workers=2, abort_after_blocked=0)
        session = SlowSession(blocked_urls=set(urls))
        fetcher.session = session

        articles = fetcher.fetch_articles(urls, deduplicate=False)

        assert len(session.calls) == 4
        assert all(a["error"].startswith("blocked") for a in articles)

    def test_success_resets_the_blocked_streak(self, make_fetcher):
        urls = [f"https://mp.weixin.qq.com/s/m{i}" for i in range(5)]
        blocked = {urls[0], urls[2], urls[3]}
        fetcher = make_fetcher(max_workers=1, abort_after_blocked=2)
        session = SlowSession(blocked_urls=blocked)
        fetcher.session = session

        articles = fetcher.fetch_articles(urls, deduplicate=False)

        # blocked, ok(reset), blocked, blocked(2 -> abort), 第 5 个不再请求
        assert len(session.calls) == 4
        assert articles[1]["title"] == "m1"
        assert articles[4]["error"].startswith("aborted")


# ---------------------------------------------------------------------------
# Sogou searcher: concurrent pages, locked counters, thread-local sessions
# ---------------------------------------------------------------------------

def _page_article(page):
    return {"title": f"p{page}", "link": f"https://weixin.sogou.com/link?url={page}",
            "account": "测试号", "snippet": "", "pub_date": None,
            "content_text": "", "content_markdown": "", "images": [], "word_count": 0}


class TestSogouConcurrency:
    def _searcher(self, **overrides):
        from scrapers.sogou_search import SogouWeChatSearcher

        options = dict(rate_limit_min=0, rate_limit_max=0)
        options.update(overrides)
        return SogouWeChatSearcher(**options)

    def test_pages_are_fetched_concurrently_in_order(self):
        searcher = self._searcher(max_workers=2)
        called = []
        lock = threading.Lock()

        def fake(query, page=1, article_type="article"):
            with lock:
                called.append(page)
            time.sleep(0.1)
            return [_page_article(page)]

        searcher.search_articles = fake
        started = time.monotonic()
        arts = searcher.search_by_keyword("AI", max_pages=4)
        elapsed = time.monotonic() - started

        assert [a["title"] for a in arts] == ["p1", "p2", "p3", "p4"]
        assert sorted(called) == [1, 2, 3, 4]
        assert elapsed < 0.35, f"两页一组并发应约 0.2s，实际 {elapsed:.2f}s"

    def test_empty_page_stops_the_walk(self):
        searcher = self._searcher(max_workers=2)
        called = []
        lock = threading.Lock()

        def fake(query, page=1, article_type="article"):
            with lock:
                called.append(page)
            return [] if page == 3 else [_page_article(page)]

        searcher.search_articles = fake
        arts = searcher.search_by_keyword("AI", max_pages=5)

        assert [a["title"] for a in arts] == ["p1", "p2"]
        assert sorted(called) == [1, 2, 3, 4], "第 3 页为空后，同组第 4 页丢弃，第 5 页不再请求"

    def test_no_double_sleep_between_pages(self):
        searcher = self._searcher(max_workers=1)
        searcher.search_articles = lambda query, page=1, article_type="article": [
            _page_article(page)
        ]
        started = time.monotonic()
        arts = searcher.search_by_keyword("AI", max_pages=3)
        elapsed = time.monotonic() - started

        assert len(arts) == 3
        assert elapsed < 0.8, "限速器已经控制间隔，翻页之间不应再额外 sleep 2-5 秒"

    def test_raise_on_block_propagates_from_worker(self):
        from scrapers.sogou_search import SogouBlocked

        searcher = self._searcher(max_workers=2, raise_on_block=True)

        def fake(query, page=1, article_type="article"):
            if page == 2:
                raise SogouBlocked("命中验证页")
            return [_page_article(page)]

        searcher.search_articles = fake
        with pytest.raises(SogouBlocked):
            searcher.search_by_keyword("AI", max_pages=2)

    def test_blocked_counter_is_exact_under_threads(self):
        class CaptchaSession:
            headers = {}
            proxies = {}

            def __init__(self):
                self.calls = 0
                self._lock = threading.Lock()

            def get(self, url, timeout=None):
                with self._lock:
                    self.calls += 1
                return Resp(200, "<html>antispider 请输入验证码</html>")

        searcher = self._searcher(max_workers=1)
        session = CaptchaSession()
        searcher.session = session

        threads = [
            threading.Thread(target=searcher.search_articles, args=("AI",), kwargs={"page": i})
            for i in range(1, 9)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert session.calls == 8
        assert searcher.blocked is True
        assert searcher.blocked_pages == 8

    def test_worker_sessions_are_distinct_and_share_cookie_jar(self):
        searcher = self._searcher(max_workers=2)
        own = searcher.session
        main = searcher._get_session()
        assert main is not own
        assert main.cookies is own.cookies
        assert searcher._get_session() is main

        seen = {}

        def grab(key):
            seen[key] = searcher._get_session()

        threads = [threading.Thread(target=grab, args=(key,)) for key in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert seen["a"] is not main and seen["b"] is not main
        assert seen["a"] is not seen["b"]
        for sess in (main, seen["a"], seen["b"]):
            assert sess.cookies is own.cookies
            assert sess.headers.get("User-Agent")

    def test_injected_session_is_used_as_is(self):
        searcher = self._searcher()
        fake = SeqSession([])
        searcher.session = fake
        assert searcher._get_session() is fake


# ---------------------------------------------------------------------------
# ImageDownloader: concurrent image downloads
# ---------------------------------------------------------------------------

class ThreadSafeImageSession:
    def __init__(self, delay=0.0, payload=b"\x89PNG" + b"x" * 3000, fail_urls=()):
        self.delay = delay
        self.payload = payload
        self.fail_urls = set(fail_urls)
        self.calls = []
        self.headers = {}
        self.proxies = {}
        self._lock = threading.Lock()

    def get(self, url, timeout=None):
        with self._lock:
            self.calls.append(url)
        if self.delay:
            time.sleep(self.delay)
        if url in self.fail_urls:
            raise RuntimeError("image cdn down")

        payload = self.payload

        class R:
            content = payload
            headers = {"Content-Type": "image/png"}

            @staticmethod
            def raise_for_status():
                return None

        return R()


class TestImageDownloaderConcurrency:
    def _downloader(self, tmp_path, session, **overrides):
        from core.image_downloader import ImageDownloader

        options = dict(output_dir=str(tmp_path / "out"), max_workers=4)
        options.update(overrides)
        downloader = ImageDownloader(**options)
        downloader.session = session
        return downloader

    def test_images_are_downloaded_concurrently(self, tmp_path):
        session = ThreadSafeImageSession(delay=0.1)
        downloader = self._downloader(tmp_path, session, max_workers=4)
        article = {
            "title": "多图文章",
            "images": [{"src": f"https://img/{i}.png"} for i in range(4)],
            "content_markdown": "",
        }

        started = time.monotonic()
        result = downloader.download_article_images(article)
        elapsed = time.monotonic() - started

        assert result["downloaded"] == 4 and result["failed"] == 0
        assert len(result["mapping"]) == 4
        assert elapsed < 0.3, f"4 张 0.1s 的图片应并发完成，实际 {elapsed:.2f}s"
        assert all((tmp_path / "out" / result["image_dir"].split(os.sep)[-1] / name).exists()
                   for name in result["mapping"].values())

    def test_one_bad_image_does_not_abort_the_rest(self, tmp_path):
        session = ThreadSafeImageSession(fail_urls={"https://img/1.png"})
        downloader = self._downloader(tmp_path, session, max_workers=4)
        article = {
            "title": "含坏图",
            "images": [{"src": f"https://img/{i}.png"} for i in range(3)],
        }
        result = downloader.download_article_images(article)
        assert result["downloaded"] == 2
        assert result["failed"] == 1

    def test_bulk_download_flattens_all_articles_into_one_pool(self, tmp_path):
        session = ThreadSafeImageSession(delay=0.1)
        downloader = self._downloader(tmp_path, session, max_workers=6)
        articles = [
            {"title": f"文章{i}", "link": f"https://mp.weixin.qq.com/s/a{i}",
             "images": [{"src": f"https://img/{i}-{j}.png"} for j in range(2)]}
            for i in range(3)
        ]

        started = time.monotonic()
        out = downloader.download_for_articles(articles)
        elapsed = time.monotonic() - started

        assert out["articles_processed"] == 3
        assert out["images_downloaded"] == 6
        assert out["images_failed"] == 0
        assert len(out["folders"]) == 3
        assert elapsed < 0.35

    def test_worker_sessions_are_thread_local(self, tmp_path):
        from core.image_downloader import ImageDownloader

        downloader = ImageDownloader(output_dir=str(tmp_path / "out"), max_workers=4)
        template = downloader.session
        seen = {}

        def grab(key):
            seen[key] = downloader._resolve_session()

        threads = [threading.Thread(target=grab, args=(key,)) for key in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert seen["a"] is not template and seen["b"] is not template
        assert seen["a"] is not seen["b"]
        assert seen["a"].headers.get("Referer") == "https://mp.weixin.qq.com/"

        single = ImageDownloader(output_dir=str(tmp_path / "out"), max_workers=1)
        assert single._resolve_session() is single.session

        fake = ThreadSafeImageSession()
        downloader.session = fake
        assert downloader._resolve_session() is fake


# ---------------------------------------------------------------------------
# cache: atomic writes, copy on read, no limiter cost on hits
# ---------------------------------------------------------------------------

class TestCacheConcurrency:
    def test_cache_hit_does_not_wait_for_the_limiter(self, make_fetcher):
        url = "https://mp.weixin.qq.com/s/cached"
        fetcher = make_fetcher(rate_limit_min=1.0, rate_limit_max=1.0)
        fetcher._save_cache(url, {"title": "缓存文章", "link": url})

        started = time.monotonic()
        article = fetcher.fetch_article(url)
        elapsed = time.monotonic() - started

        assert article["title"] == "缓存文章"
        assert fetcher.stats["cache_hits"] == 1
        assert elapsed < 0.3

    def test_cache_hit_returns_a_copy(self, make_fetcher):
        url = "https://mp.weixin.qq.com/s/copy"
        fetcher = make_fetcher()
        fetcher._save_cache(url, {"title": "原始标题", "link": url})

        first = fetcher.fetch_article(url)
        first["title"] = "被调用方改掉"
        second = fetcher.fetch_article(url)

        assert second["title"] == "原始标题"

    def test_save_json_is_atomic_under_concurrent_writers(self, tmp_path):
        folder = tmp_path / "atomic"
        path = folder / "state.json"
        errors = []
        barrier = threading.Barrier(8)

        def writer(index):
            barrier.wait()
            try:
                for _ in range(5):
                    save_json({"writer": index, "blob": "x" * 500}, path)
                    json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert json.loads(path.read_text(encoding="utf-8"))["writer"] in range(8)
        assert [p.name for p in folder.iterdir()] == ["state.json"]

    def test_cache_prune_runs_every_n_saves(self, make_fetcher):
        fetcher = make_fetcher(cache_max_entries=100)
        for i in range(9):
            fetcher._save_cache(f"https://mp.weixin.qq.com/s/k{i}", {"title": str(i)})
        assert fetcher._saves_since_prune == 9
        fetcher._save_cache("https://mp.weixin.qq.com/s/k9", {"title": "9"})
        assert fetcher._saves_since_prune == 0

    def test_prune_keeps_newest_under_small_limit(self, make_fetcher):
        fetcher = make_fetcher(cache_max_entries=3)
        for i in range(6):
            fetcher._save_cache(f"https://mp.weixin.qq.com/s/q{i}", {"title": str(i)})
            time.sleep(0.01)
        remaining = sorted(p.name for p in (fetcher.cache_dir).glob("*.json"))
        assert len(remaining) <= 4  # 每 N 次保存清理一次，最多短暂超出


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------

class TestSharedHelpers:
    def test_logger_setup_is_idempotent_under_threads(self):
        name = "was-concurrency-test-logger"
        logger = logging.getLogger(name)
        logger.handlers.clear()
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            get_logger(name)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(logger.handlers) == 1

    def test_deduplicator_is_usable_from_worker_threads(self):
        from core.dedup import Deduplicator

        dedup = Deduplicator()
        barrier = threading.Barrier(8)
        errors = []

        def worker(index):
            barrier.wait()
            try:
                article = {"title": f"独立标题{index}",
                           "link": f"https://mp.weixin.qq.com/s/t{index}",
                           "content_text": f"独立正文{index}"}
                if not dedup.is_duplicate(article):
                    dedup.mark_seen(article)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert dedup.stats["checked"] == 8
        assert dedup.stats["duplicates"] == 0
        assert dedup.stats["seen_links"] == 8


# ---------------------------------------------------------------------------
# MCP wiring
# ---------------------------------------------------------------------------

class _WireSearcher:
    def __init__(self, articles=None):
        self.articles = list(articles or [])
        self.blocked_pages = 0
        self.retries = 0
        self.session = object()

    @property
    def blocked(self):
        return self.blocked_pages > 0

    def search_account_articles(self, account, keyword=None, max_pages=None):
        return [dict(a) for a in self.articles]

    def search_by_keyword(self, keyword, max_pages=None, account_filter=None):
        return [dict(a) for a in self.articles]


class _WorkersFetcher:
    def __init__(self):
        self.seen = []

    def enrich_articles(self, articles, session=None, max_workers=None):
        self.seen.append(max_workers)
        return [dict(a, content_text="全文", word_count=2) for a in articles]


class _LegacyFetcher:
    """Old signature without max_workers, like existing test doubles."""

    def __init__(self):
        self.calls = 0

    def enrich_articles(self, articles, session=None):
        self.calls += 1
        return [dict(a, content_text="全文", word_count=2) for a in articles]


def _art(title="标题", link="https://mp.weixin.qq.com/s/x"):
    return {"title": title, "link": link, "account": "测试号", "snippet": "摘要"}


class TestMcpConcurrency:
    def test_config_workers_are_wired_into_instances(self, mcp, monkeypatch):
        monkeypatch.setattr(mcp, "_config", {
            "sogou": {"rate_limit_min": 0, "rate_limit_max": 0, "max_workers": 3},
            "fetch": {"rate_limit_min": 0, "rate_limit_max": 0,
                      "max_workers": 5, "abort_after_blocked": 2},
            "net": {},
        })
        monkeypatch.setattr(mcp, "_searcher", None)
        monkeypatch.setattr(mcp, "_fetcher", None)

        searcher = mcp._get_searcher()
        fetcher = mcp._get_fetcher()

        assert searcher.max_workers == 3
        assert fetcher.max_workers == 5
        assert fetcher.abort_after_blocked == 2

    def test_search_forwards_concurrency_to_fetcher(self, mcp, monkeypatch):
        fetcher = _WorkersFetcher()
        monkeypatch.setattr(mcp, "_get_searcher", lambda: _WireSearcher([_art()]))
        monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)

        out = mcp.handle_search({"keyword": "AI", "concurrency": 2})

        assert fetcher.seen == [2]
        assert out["total"] == 1

    def test_search_without_override_uses_config_workers(self, mcp, monkeypatch):
        fetcher = _WorkersFetcher()
        monkeypatch.setattr(mcp, "_get_searcher", lambda: _WireSearcher([_art()]))
        monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)

        mcp.handle_search({"keyword": "AI"})

        assert fetcher.seen == [None]

    def test_legacy_fetcher_signature_still_works(self, mcp, monkeypatch):
        fetcher = _LegacyFetcher()
        monkeypatch.setattr(mcp, "_get_searcher", lambda: _WireSearcher([_art()]))
        monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)

        out = mcp.handle_search({"keyword": "AI", "concurrency": 4})

        assert fetcher.calls == 1
        assert out["total"] == 1
        assert out["articles"][0]["content_text"] == "全文"

    def test_batch_scrape_forwards_concurrency(self, mcp, monkeypatch):
        fetcher = _WorkersFetcher()
        monkeypatch.setattr(mcp, "_get_searcher", lambda: _WireSearcher([_art()]))
        monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)

        mcp.handle_batch_scrape({
            "account_name": "测试号", "export_format": "none",
            "record_history": False, "concurrency": 1,
        })

        assert fetcher.seen == [1]

    def test_fetch_tool_forwards_concurrency(self, mcp, make_fetcher, monkeypatch):
        urls = ["https://mp.weixin.qq.com/s/h1", "https://mp.weixin.qq.com/s/h2"]
        fetcher = make_fetcher(max_workers=1)
        fetcher.session = SlowSession(delay=0.2)
        monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)

        started = time.monotonic()
        out = mcp.handle_fetch({"urls": urls, "concurrency": 2})
        elapsed = time.monotonic() - started

        assert out["total"] == 2
        assert elapsed < 0.35, "concurrency=2 应覆盖实例的 max_workers=1"

    def test_image_tool_forwards_concurrency(self, mcp, monkeypatch):
        created = []

        class SpyDownloader:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                created.append(self)

            def download_for_articles(self, articles, max_articles=20):
                return {"articles_processed": 0, "images_downloaded": 0,
                        "images_failed": 0, "folders": {}}

        monkeypatch.setattr(mcp, "ImageDownloader", SpyDownloader)
        monkeypatch.setattr(mcp, "_config", {"fetch": {}, "image": {"max_workers": 2}})

        mcp.handle_download_images({"articles": [_art()], "concurrency": 6})
        mcp.handle_download_images({"articles": [_art()]})

        assert created[0].kwargs["max_workers"] == 6
        assert created[1].kwargs["max_workers"] == 2

    def test_skill_stats_reports_concurrency(self, mcp, monkeypatch):
        monkeypatch.setattr(mcp, "_config", {
            "sogou": {"max_workers": 2}, "fetch": {"max_workers": 4,
                                                   "abort_after_blocked": 3},
            "image": {"max_workers": 4}, "net": {},
        })
        out = mcp.handle_skill_stats({})
        assert out["concurrency"] == {
            "sogou_max_workers": 2,
            "fetch_max_workers": 4,
            "abort_after_blocked": 3,
            "image_max_workers": 4,
        }

    def test_schema_declares_concurrency(self, mcp):
        for name in ("search_wechat_articles", "fetch_wechat_article",
                     "batch_scrape", "download_article_images", "scrape_from_file"):
            tool = next(t for t in mcp.TOOLS if t["name"] == name)
            assert "concurrency" in tool["inputSchema"]["properties"], name

    def test_shipped_config_declares_concurrency(self):
        from core.utils import load_config

        cfg = load_config()
        assert cfg["sogou"]["max_workers"] >= 1
        assert cfg["fetch"]["max_workers"] >= 1
        assert cfg["fetch"]["abort_after_blocked"] >= 0
        assert cfg["image"]["max_workers"] >= 1
