# -*- coding: utf-8 -*-
"""v1.4.0 回归：批量超限保留、搜狗跳转直取、图片去重、排序、缓存上限、协议协商。"""

import json
import os
import sys
from datetime import datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture
def mcp():
    import mcp_server
    return mcp_server


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class _Searcher:
    """Minimal stand-in for SogouWeChatSearcher."""

    def __init__(self, articles=None):
        self.articles = [dict(a) for a in (articles or [])]
        self.blocked_pages = 0
        self.retries = 0
        self.session = object()

    @property
    def blocked(self):
        return self.blocked_pages > 0

    def search_account_articles(self, account, keyword=None, max_pages=None):
        return [dict(a) for a in self.articles]

    def search_by_keyword(self, keyword, max_pages=None):
        return [dict(a) for a in self.articles]


class _Fetcher:
    """Marks every article as fetched and records batch sizes."""

    def __init__(self):
        self.batches = []

    def enrich_articles(self, articles, session=None):
        self.batches.append(len(articles))
        result = []
        for article in articles:
            copy = dict(article)
            copy["content_text"] = "全文正文"
            copy["word_count"] = 4
            result.append(copy)
        return result


class _RecordingFetcher:
    """Records the URLs handed to fetch_articles without touching the network."""

    def __init__(self):
        self.calls = []

    def fetch_articles(self, urls):
        self.calls.append(list(urls))
        return [{"title": url, "link": url} for url in urls]


def _wire(mcp, monkeypatch, articles, fetcher=None):
    searcher = _Searcher(articles)
    fetcher = fetcher or _Fetcher()
    monkeypatch.setattr(mcp, "_get_searcher", lambda: searcher)
    monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)
    return searcher, fetcher


def _art(title, days_ago=None, link=None, **over):
    article = {
        "title": title,
        "link": link or f"https://mp.weixin.qq.com/s/{title}",
        "account": "测试号",
        "snippet": "摘要",
    }
    if days_ago is not None:
        article["pub_date"] = (datetime.now() - timedelta(days=days_ago)).isoformat()
    article.update(over)
    return article


# ---------------------------------------------------------------------------
# 缺陷 1：batch_scrape 不再丢弃超出 max_articles 的文章
# ---------------------------------------------------------------------------

class TestBatchScrapeKeepsOverflow:
    def test_only_fetch_is_capped_not_the_result_list(self, mcp, monkeypatch):
        articles = [_art(f"第{i}篇", link=f"https://mp.weixin.qq.com/s/{i}")
                    for i in range(1, 6)]
        _, fetcher = _wire(mcp, monkeypatch, articles)
        out = mcp.handle_batch_scrape({
            "account_name": "测试号",
            "max_articles": 2,
            "export_format": "none",
            "record_history": False,
        })

        assert fetcher.batches == [2]
        assert out["total"] == 5
        assert out["pipeline"]["full_text_fetched"] == 2
        assert out["fetch_capped"] == {
            "cap": 2, "fetched": 2, "kept_without_content": 3,
        }
        assert all(a.get("content_text") for a in out["articles"][:2])
        assert all(not a.get("content_text") for a in out["articles"][2:])
        assert "hint" in out

    def test_zero_max_articles_fetches_everything(self, mcp, monkeypatch):
        articles = [_art(f"第{i}篇", link=f"https://mp.weixin.qq.com/s/{i}")
                    for i in range(1, 4)]
        _, fetcher = _wire(mcp, monkeypatch, articles)
        out = mcp.handle_batch_scrape({
            "account_name": "测试号",
            "max_articles": 0,
            "export_format": "none",
            "record_history": False,
        })
        assert fetcher.batches == [3]
        assert "fetch_capped" not in out
        assert out["total"] == 3


# ---------------------------------------------------------------------------
# 缺陷 2：URL 直取支持搜狗 /link 跳转，并去掉规范化重复
# ---------------------------------------------------------------------------

class TestDirectUrlAcceptsSogouLinks:
    def test_sogou_link_is_fetched_not_skipped(self):
        from scrapers.direct_url import DirectUrlScraper
        fetcher = _RecordingFetcher()
        scraper = DirectUrlScraper(fetcher=fetcher)

        urls = ["https://weixin.sogou.com/link?url=abc",
                "https://mp.weixin.qq.com/s/xyz"]
        result = scraper.scrape_urls(urls)

        assert fetcher.calls == [urls]
        assert scraper.last_skipped == []
        assert len(result) == 2

    def test_non_article_links_are_reported(self):
        from scrapers.direct_url import DirectUrlScraper
        fetcher = _RecordingFetcher()
        scraper = DirectUrlScraper(fetcher=fetcher)

        scraper.scrape_urls(["https://example.com/post",
                             "https://mp.weixin.qq.com/s/ok"])

        assert fetcher.calls == [["https://mp.weixin.qq.com/s/ok"]]
        assert scraper.last_skipped == ["https://example.com/post"]

    def test_canonical_duplicates_fetched_once(self):
        from scrapers.direct_url import DirectUrlScraper
        fetcher = _RecordingFetcher()
        scraper = DirectUrlScraper(fetcher=fetcher)

        scraper.scrape_urls([
            "https://mp.weixin.qq.com/s/abc?chksm=1",
            "https://mp.weixin.qq.com/s/abc?scene=27",
        ])

        assert fetcher.calls == [["https://mp.weixin.qq.com/s/abc?chksm=1"]]


# ---------------------------------------------------------------------------
# 缺陷 3：导出不再重复输出正文里已有的图片
# ---------------------------------------------------------------------------

class TestExportImageDedup:
    def test_helper_returns_only_missing_images(self):
        from core.utils import images_missing_from_markdown
        article = {
            "content_markdown": "正文\n![图一](https://img/1.png)",
            "images": [{"src": "https://img/1.png"}, {"src": "https://img/2.png"}],
        }
        missing = images_missing_from_markdown(article)
        assert [i["src"] for i in missing] == ["https://img/2.png"]

    def test_markdown_note_shows_each_image_once(self, tmp_path):
        from exporters.markdown_exporter import MarkdownExporter
        article = {
            "title": "带图文章",
            "account": "测试号",
            "content_markdown": "正文\n![图一](https://img/1.png)\n![图二](https://img/2.png)",
            "images": [{"src": "https://img/1.png"}, {"src": "https://img/2.png"}],
        }
        out = MarkdownExporter(output_dir=str(tmp_path)).export(
            [article], folder="img", group_by_account=False
        )
        text = open(out["files"][0], encoding="utf-8").read()
        assert text.count("https://img/1.png") == 1
        assert text.count("https://img/2.png") == 1

    def test_zip_markdown_does_not_duplicate_images(self, tmp_path):
        import zipfile
        from exporters.zip_exporter import ZipExporter
        article = {
            "title": "带图文章",
            "content_markdown": "![图一](https://img/1.png)",
            "images": [{"src": "https://img/1.png"}],
        }
        path = ZipExporter(output_dir=str(tmp_path)).export(
            [article], filename="img", formats=["markdown"]
        )
        with zipfile.ZipFile(path) as zf:
            body = zf.read("markdown/001_带图文章.md").decode("utf-8")
        assert body.count("https://img/1.png") == 1

    def test_obsidian_note_does_not_duplicate_images(self, tmp_path):
        from exporters.obsidian_exporter import ObsidianExporter
        article = {
            "title": "带图文章",
            "content_markdown": "![图一](https://img/1.png)",
            "images": [{"src": "https://img/1.png"}],
        }
        out = ObsidianExporter(vault_path=str(tmp_path)).export_articles(
            [article], folder="notes", create_moc=False
        )
        text = open(out["files"][0], encoding="utf-8").read()
        assert text.count("https://img/1.png") == 1


# ---------------------------------------------------------------------------
# 缺陷 4：search_wechat_articles 支持 days
# ---------------------------------------------------------------------------

class TestSearchDays:
    def test_days_filters_old_articles(self, mcp, monkeypatch):
        articles = [_art("今天", days_ago=0), _art("上个月", days_ago=40)]
        _wire(mcp, monkeypatch, articles)
        out = mcp.handle_search({
            "keyword": "AI", "days": 7, "fetch_content": False,
        })
        assert [a["title"] for a in out["articles"]] == ["今天"]
        assert out["query"]["days"] == 7


# ---------------------------------------------------------------------------
# 新增：排序
# ---------------------------------------------------------------------------

class TestSortArticles:
    def test_date_desc_puts_undated_last(self):
        from core.filters import sort_articles
        articles = [
            {"title": "无日期"},
            {"title": "旧", "pub_date": "2025-01-01"},
            {"title": "新", "pub_date": "2025-03-01"},
        ]
        assert [a["title"] for a in sort_articles(articles, "date_desc")] == \
            ["新", "旧", "无日期"]

    def test_date_asc_puts_undated_first(self):
        from core.filters import sort_articles
        articles = [
            {"title": "旧", "pub_date": "2025-01-01"},
            {"title": "无日期"},
            {"title": "新", "pub_date": "2025-03-01"},
        ]
        assert [a["title"] for a in sort_articles(articles, "date_asc")] == \
            ["无日期", "旧", "新"]

    def test_words_and_title_modes(self):
        from core.filters import sort_articles
        articles = [
            {"title": "b", "word_count": 10},
            {"title": "a", "word_count": 99},
        ]
        assert [a["title"] for a in sort_articles(articles, "words")] == ["a", "b"]
        assert [a["title"] for a in sort_articles(articles, "title")] == ["a", "b"]

    def test_unknown_mode_keeps_order(self):
        from core.filters import sort_articles
        articles = [{"title": "b"}, {"title": "a"}]
        assert sort_articles(articles, "nonsense") is articles

    def test_filter_tool_applies_sort_before_limit(self, mcp):
        out = mcp.handle_filter({
            "articles": [
                {"title": "b", "pub_date": "2025-01-01"},
                {"title": "a", "pub_date": "2025-02-01"},
            ],
            "sort_by": "title",
            "limit": 1,
        })
        assert [a["title"] for a in out["articles"]] == ["a"]


class TestSearchSortParameter:
    def test_sort_by_is_applied(self, mcp, monkeypatch):
        articles = [_art("旧", days_ago=30), _art("新", days_ago=1)]
        _wire(mcp, monkeypatch, articles)
        out = mcp.handle_search({
            "keyword": "AI", "fetch_content": False, "sort_by": "date_desc",
        })
        assert [a["title"] for a in out["articles"]] == ["新", "旧"]

    def test_schema_documents_new_search_params(self, mcp):
        tool = next(t for t in mcp.TOOLS if t["name"] == "search_wechat_articles")
        props = tool["inputSchema"]["properties"]
        for key in ("days", "keep_undated", "sort_by"):
            assert key in props


# ---------------------------------------------------------------------------
# 新增：fetch_limit 负数不再是切片怪谈
# ---------------------------------------------------------------------------

class TestFetchLimitClamp:
    def test_negative_limit_means_no_cap(self, mcp, monkeypatch):
        articles = [_art(f"第{i}篇", link=f"https://mp.weixin.qq.com/s/{i}")
                    for i in range(3)]
        _, fetcher = _wire(mcp, monkeypatch, articles)
        out = mcp.handle_search({
            "keyword": "AI", "fetch_content": True, "fetch_limit": -5,
        })
        assert fetcher.batches == [3]
        assert "fetch_capped" not in out
        assert out["total"] == 3


# ---------------------------------------------------------------------------
# 新增：缓存条数上限
# ---------------------------------------------------------------------------

class TestCachePrune:
    def test_keeps_only_newest_entries(self, tmp_path):
        from core.utils import save_json
        from scrapers.article_fetcher import ArticleFetcher

        fetcher = ArticleFetcher(cache_dir=tmp_path, cache_max_entries=3)
        for i in range(5):
            url = f"https://mp.weixin.qq.com/s/{i}"
            path = fetcher._cache_path(url)
            save_json({"title": str(i)}, path)
            os.utime(path, (1000 + i, 1000 + i))

        assert fetcher._prune_cache() == 2

        titles = {
            json.loads(p.read_text(encoding="utf-8"))["title"]
            for p in tmp_path.glob("*.json")
        }
        assert titles == {"2", "3", "4"}

    def test_prune_is_noop_without_limit(self, tmp_path):
        from core.utils import save_json
        from scrapers.article_fetcher import ArticleFetcher

        fetcher = ArticleFetcher(cache_dir=tmp_path)
        for i in range(3):
            save_json({"title": str(i)},
                      fetcher._cache_path(f"https://mp.weixin.qq.com/s/{i}"))

        assert fetcher._prune_cache() == 0
        assert len(list(tmp_path.glob("*.json"))) == 3

    def test_cache_status_reports_limit(self, tmp_path):
        from scrapers.article_fetcher import ArticleFetcher
        fetcher = ArticleFetcher(cache_dir=tmp_path, cache_max_entries=10)
        assert fetcher.cache_status()["max_entries"] == 10


# ---------------------------------------------------------------------------
# 新增：去重前的长度预筛
# ---------------------------------------------------------------------------

class TestDedupPrefilter:
    def test_length_mismatch_skips_similarity(self):
        from core.dedup import titles_could_match
        assert not titles_could_match("短标题", "这是一个非常非常非常长的标题内容", 0.9)
        assert titles_could_match("微信公众号文章爬取工具", "微信公众号文章爬取工具v2", 0.8)

    def test_similar_titles_still_detected(self):
        from core.dedup import Deduplicator
        dedup = Deduplicator(similarity_threshold=0.8)
        dedup.mark_seen({"title": "微信公众号文章爬取工具发布", "link": "https://a/1"})
        assert dedup.is_duplicate(
            {"title": "微信公众号文章爬取工具正式发布", "link": "https://a/2"}
        )

    def test_whitespace_variants_are_not_prefiltered_away(self):
        from core.dedup import Deduplicator
        dedup = Deduplicator(similarity_threshold=0.9)
        dedup.mark_seen({"title": "AI 芯片 深度 解读", "link": "https://a/1"})
        assert dedup.is_duplicate(
            {"title": "AI芯片深度解读", "link": "https://a/2"}
        )


# ---------------------------------------------------------------------------
# 新增：MCP 协议版本协商
# ---------------------------------------------------------------------------

class TestProtocolNegotiation:
    def _init(self, mcp, params):
        return mcp.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params,
        })["result"]["protocolVersion"]

    def test_echoes_known_client_version(self, mcp):
        assert self._init(mcp, {"protocolVersion": "2025-03-26"}) == "2025-03-26"

    def test_unknown_version_falls_back_to_newest(self, mcp):
        assert self._init(mcp, {"protocolVersion": "2099-01-01"}) == \
            mcp.SUPPORTED_PROTOCOL_VERSIONS[0]

    def test_missing_version_falls_back_to_newest(self, mcp):
        assert self._init(mcp, {}) == mcp.SUPPORTED_PROTOCOL_VERSIONS[0]


# ---------------------------------------------------------------------------
# 新增：数据目录 config 回退与优雅降级
# ---------------------------------------------------------------------------

class TestStateDirConfig:
    def test_config_state_dir_is_honored(self, tmp_path, monkeypatch):
        from core.utils import resolve_state_dir
        monkeypatch.delenv("WECHAT_SCRAPER_DATA_DIR", raising=False)
        out = resolve_state_dir({"data": {"state_dir": str(tmp_path / "cfg")}})
        assert out == tmp_path / "cfg"

    def test_env_beats_config(self, tmp_path, monkeypatch):
        from core.utils import resolve_state_dir
        monkeypatch.setenv("WECHAT_SCRAPER_DATA_DIR", str(tmp_path / "env"))
        out = resolve_state_dir({"data": {"state_dir": str(tmp_path / "cfg")}})
        assert out == tmp_path / "env"


class TestGracefulWithoutRequests:
    def test_search_returns_results_when_fetch_backend_missing(self, mcp, monkeypatch):
        monkeypatch.setattr(mcp, "_get_searcher",
                            lambda: _Searcher([_art("标题")]))

        def boom():
            raise ImportError("需要安装 requests")

        monkeypatch.setattr(mcp, "_get_fetcher", boom)
        out = mcp.handle_search({"keyword": "AI", "fetch_content": True})
        assert out["total"] == 1
        assert "requests" in out["warning"]

    def test_self_check_survives_missing_requests(self, mcp, monkeypatch):
        def boom():
            raise ImportError("需要安装 requests")

        monkeypatch.setattr(mcp, "_get_fetcher", boom)
        out = mcp.handle_skill_stats({})
        assert out["version"] == mcp.SERVER_VERSION
        assert "requests" in out["cache_error"]


# ---------------------------------------------------------------------------
# schema 同步
# ---------------------------------------------------------------------------

class TestV140Schema:
    def test_download_schema_declares_max_articles(self, mcp):
        tool = next(t for t in mcp.TOOLS if t["name"] == "download_article_images")
        assert "max_articles" in tool["inputSchema"]["properties"]

    def test_filter_schema_declares_sort_by(self, mcp):
        tool = next(t for t in mcp.TOOLS if t["name"] == "filter_articles")
        assert "sort_by" in tool["inputSchema"]["properties"]
