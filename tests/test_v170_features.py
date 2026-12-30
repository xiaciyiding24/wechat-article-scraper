# -*- coding: utf-8 -*-
"""v1.7.0 回归：索引增强、离线检索→导出闭环、CSV/RSS 台账与精准删除。"""
import csv
import io
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.search_index import SearchIndex, _date_key, tokenize  # noqa: E402
from exporters.catalog_exporter import (  # noqa: E402
    CatalogExporter, CSV_COLUMNS, build_csv, build_rss,
)
import mcp_server  # noqa: E402


def _art(link="https://mp.weixin.qq.com/s/a1", title="基金定投长期收益",
         account="理财公众号", pub_date="2026-12-28", content="基金定投适合长期坚持的投资者，能够平滑成本。",
         author="编辑", word_count=42):
    return {
        "title": title,
        "account": account,
        "author": author,
        "pub_date": pub_date,
        "word_count": word_count,
        "link": link,
        "url": link,
        "content_text": content,
        "snippet": content[:40],
    }


@pytest.fixture
def index(tmp_path):
    return SearchIndex(path=str(tmp_path / "idx.db"))


@pytest.fixture
def mcp():
    return mcp_server


# ---------------------------------------------------------------------------
# SearchIndex: upsert / date / pagination / sorting / facets / fetch / prune
# ---------------------------------------------------------------------------

class TestIndexEnhanced:
    def test_upsert_refreshes_metadata_and_content(self, index):
        link = "https://mp.weixin.qq.com/s/upsert"
        index.index_articles([{"title": "旧标题", "link": link, "account": "旧号"}])
        index.index_articles([_art(link=link, title="新标题原文", account="新号",
                                   content="这篇正文用于测试索引更新后的片段读取。")])
        result = index.search("这篇正文")
        assert result["total"] == 1
        assert result["results"][0]["title"] == "新标题原文"
        assert result["results"][0]["account"] == "新号"
        assert "这篇正文" in result["results"][0]["snippet"]

    def test_title_only_history_then_full_text_upgrades_record(self, index):
        link = "https://mp.weixin.qq.com/s/upgrade"
        index.index_articles([{"title": "历史标题", "link": link}])
        assert index.stats()["facets"]["title_only_count"] == 1
        index.index_articles([_art(link=link, title="历史标题",
                                   content="完整的正文内容现在已经入库了。")])
        assert index.stats()["facets"]["full_text_count"] == 1
        assert index.stats()["facets"]["title_only_count"] == 0
        assert "完整的正文内容" in index.search("正文内容")["results"][0]["snippet"]

    @pytest.mark.parametrize("raw,expected", [
        ("2025年1月5日", "2025-01-05"),
        ("2025/1/5 08:00", "2025-01-05"),
        ("2025.01.05", "2025-01-05"),
        ("2025-01-05T12:30:00", "2025-01-05"),
        ("", ""),
    ])
    def test_date_key_normalization(self, raw, expected):
        assert _date_key(raw) == expected

    def test_chinese_date_filter_works(self, index):
        index.index_articles([_art(link="https://mp.weixin.qq.com/s/cn", pub_date="2025年1月5日")])
        assert index.search("基金定投", start_date="2025-01-01")["total"] == 1
        assert index.search("基金定投", end_date="2025-01-01")["total"] == 0

    def test_pagination_and_true_match_total(self, index):
        index.index_articles([
            _art(link=f"https://mp.weixin.qq.com/s/p{i}", title=f"基金定投第{i}篇")
            for i in range(5)
        ])
        first = index.search("基金定投", limit=2, offset=0, sort_by="title")
        second = index.search("基金定投", limit=2, offset=2, sort_by="title")
        assert first["total"] == 2 and first["matched_total"] == 5
        assert first["has_more"] is True
        assert second["matched_total"] == 5 and second["has_more"] is True
        assert not (set(r["url"] for r in first["results"]) &
                    set(r["url"] for r in second["results"]))

    def test_sort_by_date_and_title(self, index):
        index.index_articles([
            _art(link="https://mp.weixin.qq.com/s/z", title="AAA", pub_date="2026-01-01"),
            _art(link="https://mp.weixin.qq.com/s/a", title="ZZZ", pub_date="2026-12-01"),
        ])
        asc = index.search("基金定投", sort_by="date_asc")
        desc = index.search("基金定投", sort_by="date_desc")
        by_title = index.search("基金定投", sort_by="title")
        assert asc["results"][0]["pub_date"] == "2026-01-01"
        assert desc["results"][0]["pub_date"] == "2026-12-01"
        assert by_title["results"][0]["title"] == "AAA"
        assert asc["sort_by"] == "date_asc"

    def test_stats_facets(self, index):
        index.index_articles([
            _art(link="https://mp.weixin.qq.com/s/f1", account="甲号", pub_date="2025-03-01",
                 content="甲号正文内容足够索引。"),
            _art(link="https://mp.weixin.qq.com/s/f2", account="甲号", pub_date="2026-03-01",
                 content="甲号另一篇正文内容。"),
            {"title": "仅标题", "link": "https://mp.weixin.qq.com/s/f3", "account": "乙号"},
        ])
        facets = index.stats()["facets"]
        assert facets["full_text_count"] == 2
        assert facets["title_only_count"] == 1
        assert {"account": "甲号", "count": 2} in facets["accounts"]
        assert {"year": "2025", "count": 1} in facets["years"]
        assert {"year": "2026", "count": 1} in facets["years"]

    def test_fetch_articles_rebuilds_exporter_records(self, index):
        index.index_articles([_art()])
        rows = index.fetch_articles("基金定投", limit=5)
        assert len(rows) == 1
        row = rows[0]
        assert row["link"] == "https://mp.weixin.qq.com/s/a1"
        assert row["title"] == "基金定投长期收益"
        assert "平滑成本" in row["content_text"]
        assert row["account"] == "理财公众号"
        assert row["word_count"] == 42

    def test_fetch_articles_without_query_lists_all(self, index):
        index.index_articles([_art(link="https://mp.weixin.qq.com/s/x1"),
                              _art(link="https://mp.weixin.qq.com/s/x2", title="完全不同标题",
                                   content="另一段不相关的正文内容。")])
        assert len(index.fetch_articles()) == 2

    def test_prune_dry_run_and_delete(self, index):
        index.index_articles([
            _art(link="https://mp.weixin.qq.com/s/d1", account="甲号", pub_date="2024-01-01"),
            _art(link="https://mp.weixin.qq.com/s/d2", account="乙号", pub_date="2026-01-01"),
        ])
        preview = index.prune(account="甲号", dry_run=True)
        assert preview["matched"] == 1 and preview["removed"] == 0
        assert index.count() == 2
        done = index.prune(account="甲号")
        assert done["removed"] == 1 and index.count() == 1
        assert index.prune(before_date="2025-01-01")["removed"] == 0
        assert index.prune(urls=["https://mp.weixin.qq.com/s/d2"])["removed"] == 1
        assert index.count() == 0

    def test_prune_requires_criterion(self, index):
        assert "error" in index.prune()

    def test_empty_query_still_has_compatible_shape(self, index):
        out = index.search("。？！")
        assert out["total"] == 0 and out["matched_total"] == 0 and out["has_more"] is False


# ---------------------------------------------------------------------------
# CatalogExporter: CSV ledger + RSS 2.0 feed
# ---------------------------------------------------------------------------

class TestCatalogExporter:
    def test_build_csv_headers_and_bom(self):
        text = build_csv([_art()])
        assert text.startswith("\ufeff")
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
        assert rows[0] == CSV_COLUMNS
        assert rows[1][0] == "基金定投长期收益"
        assert rows[1][1] == "理财公众号"
        assert rows[1][5] == "https://mp.weixin.qq.com/s/a1"

    def test_csv_neutralizes_formula_injection(self):
        hostile = _art(title="=HYPERLINK(\"http://evil\",\"click\")",
                       account="+SUM(A1:A2)")
        rows = list(csv.reader(io.StringIO(build_csv([hostile]).lstrip("\ufeff"))))
        assert rows[1][0].startswith("'=")
        assert rows[1][1].startswith("'+")

    def test_build_rss_is_well_formed_xml(self):
        xml_text = build_rss([_art()], title="我的订阅", link="https://example.com")
        root = ET.fromstring(xml_text)
        assert root.tag == "rss"
        channel = root.find("channel")
        assert channel.findtext("title") == "我的订阅"
        item = channel.find("item")
        assert item.findtext("title") == "基金定投长期收益"
        assert item.findtext("link") == "https://mp.weixin.qq.com/s/a1"
        assert item.findtext("pubDate")

    def test_rss_escapes_page_text(self):
        xml_text = build_rss([_art(title="A & B <script>alert(1)</script>",
                                   content="含 <img src=x onerror=alert(1)> 的正文")])
        root = ET.fromstring(xml_text)
        assert "<script>" not in xml_text
        assert root.find("channel/item/title").text == "A & B <script>alert(1)</script>"

    def test_export_both_formats(self, tmp_path):
        exporter = CatalogExporter(output_dir=str(tmp_path))
        res = exporter.export([_art()], filename="my_catalog")
        assert Path(res["csv_path"]).is_file()
        assert Path(res["rss_path"]).is_file()
        assert res["article_count"] == 1
        assert res["formats"] == ["csv", "rss"]
        assert Path(res["csv_path"]).read_bytes().startswith(b"\xef\xbb\xbf")

    def test_export_csv_only_and_rss_only(self, tmp_path):
        exporter = CatalogExporter(output_dir=str(tmp_path))
        csv_res = exporter.export([_art()], formats="csv", filename="ledger")
        assert "csv_path" in csv_res and "rss_path" not in csv_res
        rss_res = exporter.export([_art()], formats=["rss"], filename="feed")
        assert "rss_path" in rss_res and "csv_path" not in rss_res

    def test_export_empty_raises(self, tmp_path):
        with pytest.raises(ValueError):
            CatalogExporter(output_dir=str(tmp_path)).export([])

    def test_export_invalid_format_raises(self, tmp_path):
        with pytest.raises(ValueError):
            CatalogExporter(output_dir=str(tmp_path)).export([_art()], formats="pdf")

    def test_export_rejects_escaping_filename(self, tmp_path):
        with pytest.raises(ValueError):
            CatalogExporter(output_dir=str(tmp_path)).export([_art()], filename="../escape")

    def test_export_overwrites_atomically(self, tmp_path):
        exporter = CatalogExporter(output_dir=str(tmp_path))
        exporter.export([_art()], formats=["csv"], filename="fixed")
        exporter.export([_art(title="更新后的标题")], formats=["csv"], filename="fixed")
        text = Path(tmp_path / "fixed.csv").read_text(encoding="utf-8-sig")
        assert "更新后的标题" in text
        assert not list(tmp_path.glob(".catalog_*"))


# ---------------------------------------------------------------------------
# MCP v1.7 surface
# ---------------------------------------------------------------------------

class TestMcpV170Surface:
    def test_tools_list_contains_three_new_tools(self, mcp):
        names = {t["name"] for t in mcp.TOOLS}
        assert {"export_indexed_articles", "export_articles_catalog",
                "delete_indexed_articles"} <= names

    def test_tool_count_is_32(self, mcp):
        assert len(mcp.TOOLS) == 32

    def test_tool_handlers_match_tool_names(self, mcp):
        assert set(mcp.TOOL_HANDLERS) == {t["name"] for t in mcp.TOOLS}

    def test_skill_stats_version_and_facets(self, mcp):
        stats = mcp.handle_skill_stats({})
        assert stats["version"] == "1.7.0"
        assert stats["tool_count"] == 32
        assert "facets" in stats["index"]

    def test_search_index_pagination_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [
            _art(link=f"https://mp.weixin.qq.com/s/m{i}", title=f"基金定投{i}")
            for i in range(3)
        ]})
        out = mcp.call_tool("search_indexed_articles", {
            "query": "基金定投", "limit": 2, "offset": 1, "sort_by": "title",
        })
        assert out["total"] == 2 and out["matched_total"] == 3
        assert out["has_more"] is False
        assert out["offset"] == 1

    def test_export_indexed_rag_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        out = mcp.call_tool("export_indexed_articles", {
            "query": "基金定投", "format": "rag", "filename": "from_index",
        })
        assert out["matched"] == 1 and out["chunk_count"] >= 1
        assert Path(out["rag_path"]).is_file()

    def test_export_indexed_epub_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        out = mcp.call_tool("export_indexed_articles", {
            "query": "基金定投", "format": "epub", "filename": "book_from_index",
        })
        assert out["matched"] == 1 and Path(out["epub_path"]).is_file()

    def test_export_indexed_markdown_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        out = mcp.call_tool("export_indexed_articles", {
            "query": "基金定投", "format": "markdown", "filename": "md_from_index",
        })
        assert out["matched"] == 1 and out["article_count"] >= 1

    def test_export_indexed_zip_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        out = mcp.call_tool("export_indexed_articles", {
            "query": "基金定投", "format": "zip", "filename": "zip_from_index",
        })
        assert out["matched"] == 1 and Path(out["zip_path"]).is_file()

    def test_export_indexed_csv_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        out = mcp.call_tool("export_indexed_articles", {
            "query": "基金定投", "format": "csv", "filename": "csv_from_index",
        })
        assert out["matched"] == 1 and Path(out["csv_path"]).is_file()

    def test_export_indexed_no_match_returns_hint(self, mcp):
        out = mcp.call_tool("export_indexed_articles", {"query": "不存在的词"})
        assert out["error"] and "index_articles" in out["hint"]

    def test_export_indexed_invalid_format(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        assert "error" in mcp.call_tool("export_indexed_articles", {"format": "pdf"})

    def test_export_catalog_from_articles(self, mcp):
        out = mcp.call_tool("export_articles_catalog", {
            "articles": [_art()], "formats": "both", "filename": "cat_articles",
        })
        assert out["article_count"] == 1
        assert Path(out["csv_path"]).is_file() and Path(out["rss_path"]).is_file()

    def test_export_catalog_from_index(self, mcp):
        mcp.call_tool("index_articles", {"articles": [_art()]})
        out = mcp.call_tool("export_articles_catalog", {
            "from_index": True, "formats": "csv", "filename": "cat_index",
        })
        assert out["article_count"] == 1
        assert "基金定投长期收益" in Path(out["csv_path"]).read_text(encoding="utf-8-sig")

    def test_export_catalog_from_history(self, mcp):
        mcp.call_tool("filter_new_articles", {"articles": [_art()], "record": True})
        out = mcp.call_tool("export_articles_catalog", {
            "from_history": True, "formats": "rss", "filename": "cat_history",
            "title": "历史订阅",
        })
        assert out["article_count"] == 1
        assert "历史订阅" in Path(out["rss_path"]).read_text(encoding="utf-8")

    def test_export_catalog_empty_error(self, mcp):
        assert "error" in mcp.call_tool("export_articles_catalog", {})

    def test_delete_indexed_via_dispatch(self, mcp):
        mcp.call_tool("index_articles", {"articles": [
            _art(link="https://mp.weixin.qq.com/s/del1", account="甲号"),
            _art(link="https://mp.weixin.qq.com/s/del2", account="乙号"),
        ]})
        preview = mcp.call_tool("delete_indexed_articles", {"account": "甲号", "dry_run": True})
        assert preview["matched"] == 1 and preview["removed"] == 0
        deleted = mcp.call_tool("delete_indexed_articles", {"account": "甲号"})
        assert deleted["removed"] == 1 and deleted["remaining"] == 1
        assert mcp.call_tool("get_index_status", {})["total_articles"] == 1

    def test_delete_indexed_no_criteria(self, mcp):
        assert "error" in mcp.call_tool("delete_indexed_articles", {})

    def test_batch_scrape_auto_index(self, mcp, monkeypatch):
        fake_articles = [_art()]

        class FakeSearcher:
            session = None
            blocked = False
            blocked_pages = 0
            retries = 0

            def search_account_articles(self, name, **kwargs):
                return list(fake_articles)

        class FakeFetcher:
            def enrich_articles(self, articles, **kwargs):
                return list(articles)

        monkeypatch.setattr(mcp, "_get_searcher", lambda: FakeSearcher())
        monkeypatch.setattr(mcp, "_get_fetcher", lambda: FakeFetcher())
        out = mcp.call_tool("batch_scrape", {
            "account_name": "理财公众号", "export_format": "none", "auto_index": True,
        })
        assert out["pipeline"]["indexed"] == 1
        assert mcp.call_tool("search_indexed_articles", {"query": "基金定投"})["total"] == 1

    def test_check_subscriptions_index_new(self, mcp, monkeypatch):
        store = mcp._get_subs()
        store.add("测试订阅", accounts=["理财公众号"], days=7)

        class FakeSearcher:
            session = None
            blocked = False
            blocked_pages = 0
            retries = 0

            def search_account_articles(self, name, **kwargs):
                return [_art()]

        monkeypatch.setattr(mcp, "_get_searcher", lambda: FakeSearcher())
        out = mcp.call_tool("check_subscriptions", {"index_new": True})
        assert out["subscriptions"][0]["indexed"] == 1
        assert mcp.call_tool("search_indexed_articles", {"query": "基金定投"})["total"] == 1

    def test_stdio_lists_32_tools_and_dispatches_new_tool(self, tmp_path):
        env = dict(
            __import__("os").environ,
            PYTHONDONTWRITEBYTECODE="1",
            WECHAT_SCRAPER_DATA_DIR=str(tmp_path / "data"),
            WECHAT_SCRAPER_EXPORT_DIR=str(tmp_path / "exports"),
        )
        proc = subprocess.Popen(
            [sys.executable, "mcp_server.py"], cwd=str(ROOT),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, text=True, encoding="utf-8", bufsize=1,
        )
        try:
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "index_articles", "arguments": {"articles": [_art()]}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "export_indexed_articles",
                            "arguments": {"query": "基金定投", "format": "csv"}}},
            ]
            for req in reqs:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            frames = [json.loads(proc.stdout.readline()) for _ in reqs]
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        assert len(frames[0]["result"]["tools"]) == 32
        payload = json.loads(frames[2]["result"]["content"][0]["text"])
        assert payload["matched"] == 1
        assert Path(payload["csv_path"]).is_file()


# ---------------------------------------------------------------------------
# Binary-free package guard (cover.png upload rejection)
# ---------------------------------------------------------------------------

class TestBinaryFreePackage:
    def test_no_binary_files_in_shipped_tree(self):
        import clean

        bad = []
        for dirpath, dirs, files in __import__("os").walk(ROOT):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".pytest_cache", ".git"}]
            for f in files:
                p = Path(dirpath) / f
                if clean._is_repo_only(p.relative_to(ROOT).as_posix()):
                    continue
                if f.lower().endswith(clean.ARTIFACT_SUFFIXES):
                    bad.append(str(p))
        assert not bad, f"技能包内禁止二进制文件: {bad}"

    def test_clean_and_zip_reject_png(self, tmp_path, monkeypatch):
        import shutil
        import clean

        fake = tmp_path / "skill"
        shutil.copytree(ROOT, fake, ignore=shutil.ignore_patterns(
            "__pycache__", ".pytest_cache", "*.pyc", "*.zip", ".git"))
        assets = fake / "assets"
        assets.mkdir(exist_ok=True)
        (assets / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        monkeypatch.setattr(clean, "PROJECT_ROOT", str(fake))
        monkeypatch.setattr(clean, "PACKAGE_NAME", "skill")
        assert any("cover.png" in p for p in clean.check())
        archive = clean.build_zip(dest_dir=str(tmp_path / "out"))
        with __import__("zipfile").ZipFile(archive) as zf:
            assert not [n for n in zf.namelist() if n.lower().endswith(".png")]
            assert "skill/SKILL.md" in zf.namelist()

    def test_no_disallowed_dotfiles_in_shipped_tree(self):
        import clean
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import check_workbuddy as wb

        bad = []
        for dirpath, dirs, files in __import__("os").walk(ROOT):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".pytest_cache", ".git"}]
            for f in files:
                p = Path(dirpath) / f
                if clean._is_repo_only(p.relative_to(ROOT).as_posix()):
                    continue
                if f in clean.DISALLOWED_NAMES or f in wb.DISALLOWED_NAMES:
                    bad.append(str(p))
        assert not bad, f"技能包内含禁止上传的元数据文件: {bad}"

    def test_clean_and_zip_reject_gitignore(self, tmp_path, monkeypatch):
        import shutil
        import clean

        fake = tmp_path / "skill"
        shutil.copytree(ROOT, fake, ignore=shutil.ignore_patterns(
            "__pycache__", ".pytest_cache", "*.pyc", "*.zip", ".git"))
        (fake / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        monkeypatch.setattr(clean, "PROJECT_ROOT", str(fake))
        monkeypatch.setattr(clean, "PACKAGE_NAME", "skill")
        assert any(".gitignore" in p for p in clean.check())
        archive = clean.build_zip(dest_dir=str(tmp_path / "out"))
        with __import__("zipfile").ZipFile(archive) as zf:
            assert not [n for n in zf.namelist() if n.endswith(".gitignore")]
            assert "skill/SKILL.md" in zf.namelist()

    def test_no_extensionless_metadata_in_shipped_tree(self):
        import clean
        bad = []
        for dirpath, dirs, files in __import__("os").walk(ROOT):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".pytest_cache", ".git"}]
            for f in files:
                p = Path(dirpath) / f
                if clean._is_repo_only(p.relative_to(ROOT).as_posix()):
                    continue
                if "." not in f and not f.startswith("."):
                    bad.append(str(p))
        assert not bad, f"技能包内含无扩展名文件（上传被拒）: {bad}"

    def test_clean_and_zip_reject_license(self, tmp_path, monkeypatch):
        import shutil
        import clean

        fake = tmp_path / "skill"
        shutil.copytree(ROOT, fake, ignore=shutil.ignore_patterns(
            "__pycache__", ".pytest_cache", "*.pyc", "*.zip", ".git"))
        (fake / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        monkeypatch.setattr(clean, "PROJECT_ROOT", str(fake))
        monkeypatch.setattr(clean, "PACKAGE_NAME", "skill")
        assert any("LICENSE" in p for p in clean.check())
        archive = clean.build_zip(dest_dir=str(tmp_path / "out"))
        with __import__("zipfile").ZipFile(archive) as zf:
            assert not [n for n in zf.namelist() if n.endswith("/LICENSE")]
            assert "skill/SKILL.md" in zf.namelist()
