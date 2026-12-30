# -*- coding: utf-8 -*-
"""v1.6.0 回归：本地全文索引（FTS5 bigram）、RAG 语料包、EPUB 电子书、主题订阅查新。"""

import json
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.search_index import (
    SearchIndex, default_index_path, extract_index_text, tokenize, _match_query,
)
from core.subscriptions import SubscriptionStore
from exporters.rag_exporter import (
    RagExporter, chunk_article, article_body,
)
from exporters.epub_exporter import EpubExporter, markdown_to_xhtml
from scrapers.sogou_search import SogouBlocked


@pytest.fixture
def mcp():
    import mcp_server
    return mcp_server


def _art(title="基金定投入门", link="https://mp.weixin.qq.com/s/abc123",
         account="理财公众号", pub_date="2026-12-28", content=None, **extra):
    article = {
        "title": title,
        "link": link,
        "account": account,
        "pub_date": pub_date,
        "content_text": content or "基金定投是普通投资者最好的入门方式，坚持长期持有才能摊平成本。",
        "snippet": "基金定投入门摘要",
    }
    article.update(extra)
    return article


class TestTokenize:
    def test_cjk_runs_become_bigrams(self):
        assert tokenize("基金定投") == ["基金", "金定", "定投"]

    def test_single_cjk_char_stays_itself(self):
        assert tokenize("金") == ["金"]

    def test_ascii_words_lowercased(self):
        assert tokenize("RAG Guide 2026") == ["rag", "guide", "2026"]

    def test_mixed_text(self):
        tokens = tokenize("用Python做RAG检索")
        assert "python" in tokens and "rag" in tokens
        assert "检索" in tokens  # 两字词整体是一个 bigram

    def test_empty_and_punctuation_only(self):
        assert tokenize("") == []
        assert tokenize("。！？,、、") == []

    def test_match_query_and_by_default(self):
        query = _match_query("基金 定投")
        assert query.count('"') == 4  # 两个短语各自带引号
        assert " OR " not in query

    def test_match_query_or_mode(self):
        assert " OR " in _match_query("基金 定投", match_any=True)

    def test_match_query_empty_is_falsey(self):
        assert not _match_query("。？！")

    def test_extract_index_text_prefers_plain_text(self):
        art = _art(content_markdown="# 标题 **粗体** [链](https://x.com/a)正文")
        art["content_text"] = "纯文本正文"
        assert extract_index_text(art) == "纯文本正文"

    def test_extract_index_text_strips_markdown_residue(self):
        art = _art()
        del art["content_text"]
        art["content_markdown"] = "# 标题\n\n**粗体** 与 [链接文字](https://x.com/a)"
        text = extract_index_text(art)
        assert "#" not in text and "**" not in text and "](https" not in text

    def test_extract_index_text_falls_back_to_snippet(self):
        art = _art()
        art["content_text"] = ""
        art["content_markdown"] = ""
        assert extract_index_text(art) == art["snippet"]


class TestSearchIndex:
    def _index(self, tmp_path):
        return SearchIndex(path=str(tmp_path / "idx.db"))

    def test_roundtrip_chinese_search(self, tmp_path):
        idx = self._index(tmp_path)
        out = idx.index_articles([
            _art(),
            _art(title="美股见闻", link="https://mp.weixin.qq.com/s/xyz",
                 account="美股社", content="美联储加息预期升温，科技股承压。"),
        ])
        assert out["indexed"] == 2 and out["total"] == 2

        hits = idx.search("基金定投")
        assert hits["total"] >= 1
        assert hits["results"][0]["title"] == "基金定投入门"
        assert "基金定投" in hits["results"][0]["snippet"]

    def test_title_only_history_rows_are_searchable(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([_art(content="")])
        assert idx.search("基金定投")["total"] == 1

    def test_upsert_same_link_does_not_duplicate(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([_art()])
        idx.index_articles([_art(content="更新后的正文内容讲资产配置。")])
        assert idx.count() == 1
        hits = idx.search("资产配置")
        assert hits["total"] == 1, "重复索引后应能搜到更新后的正文"

    def test_articles_without_link_or_text_are_skipped(self, tmp_path):
        idx = self._index(tmp_path)
        out = idx.index_articles([
            {"title": "无链接"},
            {"link": "https://mp.weixin.qq.com/s/ok", "title": "。"},
            _art(),
        ])
        assert out["indexed"] == 1 and out["skipped"] == 2

    def test_bm25_title_match_ranks_first(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([
            _art(title="其他文章", link="https://mp.weixin.qq.com/s/a1",
                 content="文末提一句基金定投。"),
            _art(title="基金定投入门详解", link="https://mp.weixin.qq.com/s/a2",
                 content="基金定投是普通投资者最好的入门方式，坚持长期持有才能摊平成本。"),
        ])
        hits = idx.search("基金定投")
        assert hits["results"][0]["title"] == "基金定投入门详解"

    def test_account_filter(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([_art(), _art(title="同名词文章", account="别的号",
                                         link="https://mp.weixin.qq.com/s/o1")])
        hits = idx.search("基金定投", account="别的号")
        assert hits["total"] == 1 and hits["results"][0]["account"] == "别的号"

    def test_date_range_filter(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([
            _art(pub_date="2026-01-01", link="https://mp.weixin.qq.com/s/old"),
            _art(pub_date="2026-12-28", link="https://mp.weixin.qq.com/s/new"),
        ])
        assert idx.search("基金定投", start_date="2026-12-01")["total"] == 1
        assert idx.search("基金定投", end_date="2026-06-30")["total"] == 1
        hits = idx.search("基金定投", days=7)
        assert hits["total"] == 1 and hits["results"][0]["pub_date"] == "2026-12-28"

    def test_match_any_widens_recall(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([
            _art(link="https://mp.weixin.qq.com/s/f1", content="只谈基金的文章。"),
            _art(title="债券笔记", link="https://mp.weixin.qq.com/s/f2",
                 content="只谈债券的文章。"),
        ])
        both = idx.search("基金 债券")
        only_one = idx.search("基金 债券", match_any=True)
        assert both["total"] == 0 and only_one["total"] == 2

    def test_empty_query_returns_hint(self, tmp_path):
        idx = self._index(tmp_path)
        out = idx.search("。？！")
        assert out["total"] == 0 and out["results"] == [] and out.get("hint")

    def test_limit(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([
            _art(link=f"https://mp.weixin.qq.com/s/l{i}") for i in range(5)
        ])
        assert idx.search("基金定投", limit=2)["total"] == 2

    def test_remove_and_clear(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([_art(), _art(title="另一篇", link="https://mp.weixin.qq.com/s/r2")])
        assert idx.remove(["https://mp.weixin.qq.com/s/r2"]) == 1
        assert idx.count() == 1
        assert idx.clear() == 1
        assert idx.count() == 0

    def test_stats_shape(self, tmp_path):
        idx = self._index(tmp_path)
        idx.index_articles([_art()])
        stats = idx.stats()
        assert stats["total_articles"] == 1
        assert stats["accounts"] == ["理财公众号"]
        assert stats["fts5_available"] is True
        assert stats["date_range"]["earliest"] == "2026-12-28"

    def test_default_index_path_env_overrides(self, tmp_path, monkeypatch):
        pinned = tmp_path / "pinned" / "my.db"
        monkeypatch.setenv("WECHAT_SCRAPER_INDEX_PATH", str(pinned))
        assert default_index_path() == pinned

    def test_default_index_path_follows_data_dir(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WECHAT_SCRAPER_INDEX_PATH", raising=False)
        monkeypatch.setenv("WECHAT_SCRAPER_DATA_DIR", str(tmp_path / "data"))
        assert default_index_path() == tmp_path / "data" / "search_index.db"

    def test_fts5_available_probe(self):
        assert SearchIndex.fts5_available() is True


def _parse_epub_xml(data: bytes, name: str):
    """Parse one file from our own EPUB with billion-laughs guards.

    Guards per scanner guidance: reject any ENTITY declaration outright, only
    accept a DOCTYPE without an internal subset ([...]), cap the input size.
    """
    if len(data) > 1_000_000:
        raise AssertionError(f"{name} 超过 1MB，超出解析守卫范围")
    probe = data.lower()
    if b"<!entity" in probe:
        raise AssertionError(f"{name} 含实体声明，拒绝解析")
    doctype_pos = probe.find(b"<!doctype")
    if doctype_pos >= 0:
        tag_end = probe.find(b">", doctype_pos)
        if probe.find(b"[", doctype_pos, tag_end) >= 0:
            raise AssertionError(f"{name} 的 DOCTYPE 带内部子集，拒绝解析")
    return ET.fromstring(data)


class TestRagChunking:
    def test_paragraphs_group_into_chunks(self):
        para_a = ("第一段讲基金定投的基础概念和适合人群，说明为什么普通投资者适合用定投的方式参与市场，"
                  "解释定投如何通过分批买入摊平持有成本，也提到这类方式对上班族的现实意义，内容足够长，"
                  "单独一个块装不下两段。")
        para_b = ("第二段讲具体的操作步骤和常见误区，包括如何选择标的、如何设定扣款频率、"
                  "如何在高估与低估的阶段调整每期投入的金额，也谈到止盈纪律为什么比择时更重要，"
                  "这一段同样具备独立的完整语义，与前文合并会超出块上限。")
        para_c = "第三段收尾总结全文要点并给出行动建议。"
        body = f"{para_a}\n\n{para_b}\n\n{para_c}"
        art = _art(content=body)
        chunks = chunk_article(art, 200, 50)
        assert len(chunks) >= 2
        assert all(len(c) <= 200 for c in chunks)

    def test_tiny_paragraph_glued_to_neighbour(self):
        body = "这是一个足够长的段落，包含很多有效信息，可以独立成为一个块而不被合并逻辑处理掉。\n\n短段。"
        art = _art(content=body)
        chunks = chunk_article(art, 400, 50)
        assert any("短段" in c for c in chunks)
        assert not any(c.strip() == "短段。" for c in chunks)

    def test_oversized_paragraph_hard_split_with_overlap(self):
        body = "句子。" * 400  # 1200 字单段
        art = _art(content=body)
        chunks = chunk_article(art, 300, 60)
        assert len(chunks) >= 3
        assert all(len(c) <= 300 for c in chunks)
        assert chunks[1].startswith("句子。")

    def test_empty_body_yields_no_chunks(self):
        art = _art(content="")
        art["content_text"] = ""
        art["snippet"] = ""
        assert chunk_article(art, 600, 100) == []

    def test_snippet_only_body_uses_snippet(self):
        art = _art(content="")
        art["content_text"] = ""
        art["content_markdown"] = ""
        chunks = chunk_article(art, 600, 100)
        assert len(chunks) == 1 and chunks[0] == art["snippet"]

    def test_markdown_residue_stripped_before_chunking(self):
        art = _art(content="")
        art["content_markdown"] = "# 标题\n\n**要点**：见 [说明](https://x.com/a)。"
        text = article_body(art)
        assert "#" not in text and "**" not in text


class TestRagExporter:
    def _exporter(self, tmp_path):
        return RagExporter(output_dir=str(tmp_path / "out"))

    def test_export_writes_valid_jsonl_with_metadata(self, tmp_path):
        ex = self._exporter(tmp_path)
        result = ex.export([_art()], filename="corpus")
        path = result["rag_path"]
        assert path.endswith("corpus.jsonl") and os.path.exists(path)
        with open(path, encoding="utf-8") as f:
            records = [json.loads(line) for line in f]
        assert len(records) == result["chunk_count"] >= 1
        first = records[0]
        for key in ("chunk_id", "text", "title", "account", "link",
                    "chunk_index", "chunk_total", "char_count"):
            assert key in first
        assert first["chunk_index"] == 1
        assert first["chunk_total"] == len(records)
        assert result["article_count"] == 1 and result["skipped_no_content"] == []

    def test_export_multiple_articles_chunk_totals(self, tmp_path):
        ex = self._exporter(tmp_path)
        arts = [_art(), _art(title="另一篇", link="https://mp.weixin.qq.com/s/m2",
                             content="另一篇的正文，谈债券市场和利率走势的判断逻辑。")]
        result = ex.export(arts, filename="multi")
        with open(result["rag_path"], encoding="utf-8") as f:
            records = [json.loads(line) for line in f]
        for link in {r["link"] for r in records}:
            totals = {r["chunk_total"] for r in records if r["link"] == link}
            assert len(totals) == 1

    def test_articles_without_body_are_reported_skipped(self, tmp_path):
        ex = self._exporter(tmp_path)
        bare = {"title": "只有标题", "link": "https://mp.weixin.qq.com/s/bare"}
        result = ex.export([_art(), bare], filename="partial")
        assert result["article_count"] == 1
        assert result["skipped_no_content"] == ["只有标题"]
        assert "warning" in result

    def test_chunk_size_clamped_to_bounds(self, tmp_path):
        ex = self._exporter(tmp_path)
        out = ex.export([_art()], filename="clamp_small", chunk_size=10)
        assert out["chunk_size"] == 200
        out = ex.export([_art()], filename="clamp_big", chunk_size=99999)
        assert out["chunk_size"] == 4000

    def test_overlap_clamped_to_half_chunk(self, tmp_path):
        ex = self._exporter(tmp_path)
        out = ex.export([_art()], filename="ovl", overlap=999)
        assert out["overlap"] <= out["chunk_size"] // 2

    def test_unsafe_filename_characters_sanitized(self, tmp_path):
        ex = self._exporter(tmp_path)
        result = ex.export([_art()], filename="bad/name:part*.jsonl")
        assert "/" not in os.path.basename(result["rag_path"]).replace(".jsonl", "")
        assert os.path.exists(result["rag_path"])

    def test_empty_articles_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            self._exporter(tmp_path).export([])


class TestEpubXhtml:
    def test_escaping_before_markdown_conversion(self):
        html = markdown_to_xhtml("<script>alert(1)</script>\n\n# 标题 **粗体**")
        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "<h1>" in html and "<strong>" in html

    def test_void_tags_self_closed(self):
        html = markdown_to_xhtml("看图 ![示意图](https://mmbiz.qpic.cn/a.jpg)")
        assert '<img alt="示意图" src="https://mmbiz.qpic.cn/a.jpg" />' in html
        assert html.startswith("<p>") and html.endswith("</p>")

    def test_links_preserved(self):
        html = markdown_to_xhtml("点这里 [原文](https://mp.weixin.qq.com/s/x)。")
        assert '<a href="https://mp.weixin.qq.com/s/x">原文</a>' in html


class TestEpubExporter:
    def _exporter(self, tmp_path):
        return EpubExporter(output_dir=str(tmp_path / "books"))

    def test_container_structure_follows_epub_spec(self, tmp_path):
        result = self._exporter(tmp_path).export([_art()], filename="book1")
        zf = zipfile.ZipFile(result["epub_path"])
        names = zf.namelist()
        assert names[0] == "mimetype"
        assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"
        for required in ("META-INF/container.xml", "OEBPS/content.opf",
                         "OEBPS/toc.ncx", "OEBPS/nav.xhtml", "OEBPS/style.css",
                         "OEBPS/titlepage.xhtml", "OEBPS/chapter_001.xhtml"):
            assert required in names

    def test_every_xml_file_is_well_formed(self, tmp_path):
        arts = [_art(), _art(title="第二篇", link="https://mp.weixin.qq.com/s/e2",
                             content="第二篇正文。")]
        result = self._exporter(tmp_path).export(arts, filename="book2")
        zf = zipfile.ZipFile(result["epub_path"])
        xml_names = [n for n in zf.namelist()
                     if n.endswith((".xhtml", ".opf", ".ncx", ".xml"))]
        assert len(xml_names) == 7  # container + opf + ncx + nav + titlepage + 2 章
        for name in xml_names:
            _parse_epub_xml(zf.read(name), name)  # 语法错误会直接抛出

    def test_opf_and_nav_reference_all_chapters(self, tmp_path):
        arts = [_art(), _art(title="第二篇", link="https://mp.weixin.qq.com/s/e2",
                             content="第二篇正文。")]
        result = self._exporter(tmp_path).export(arts, filename="book3")
        zf = zipfile.ZipFile(result["epub_path"])
        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        assert 'unique-identifier="bookid"' in opf and "urn:uuid:" in opf
        assert opf.count('<item id="chap') == 2
        assert nav.count("chapter_") == 2 and "基金定投入门" in nav
        assert ncx.count("<navPoint") == 2

    def test_chapter_content_and_meta_line(self, tmp_path):
        result = self._exporter(tmp_path).export([_art()], filename="book4")
        zf = zipfile.ZipFile(result["epub_path"])
        chapter = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
        assert "基金定投入门" in chapter
        assert "理财公众号" in chapter
        assert "https://mp.weixin.qq.com/s/abc123" in chapter
        assert "摊平成本" in chapter

    def test_script_injection_does_not_survive(self, tmp_path):
        evil = _art(title="<script>alert(1)</script> 正常标题",
                    content="正文 <img src=x onerror=alert(2)> 之后")
        result = self._exporter(tmp_path).export([evil], filename="evil")
        zf = zipfile.ZipFile(result["epub_path"])
        chapter = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
        assert "<script>alert(1)</script>" not in chapter
        assert "&lt;script&gt;" in chapter, "标题里的脚本必须以转义文本形态存在"

    def test_snippet_only_article_gets_note(self, tmp_path):
        bare = _art(content="", title="仅摘要文章")
        bare["content_text"] = ""
        bare["content_markdown"] = ""
        result = self._exporter(tmp_path).export([bare], filename="book5")
        zf = zipfile.ZipFile(result["epub_path"])
        chapter = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
        assert "仅获取到搜索摘要" in chapter

    def test_book_title_and_author_defaults(self, tmp_path):
        result = self._exporter(tmp_path).export([_art()], filename="book6")
        assert result["book_title"] == "微信公众号文章合集：理财公众号"
        zf = zipfile.ZipFile(result["epub_path"])
        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        assert "<dc:creator>理财公众号</dc:creator>" in opf

    def test_empty_articles_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            self._exporter(tmp_path).export([])

    def test_unsafe_filename_sanitized(self, tmp_path):
        result = self._exporter(tmp_path).export([_art()], filename="a/b:c*.epub")
        assert os.path.basename(result["epub_path"]).startswith("a_b_c_")
        assert result["epub_path"].endswith(".epub")


class TestSubscriptionStore:
    def _store(self, tmp_path):
        return SubscriptionStore(path=str(tmp_path / "subs.json"))

    def test_add_requires_name_and_one_condition(self, tmp_path):
        store = self._store(tmp_path)
        with pytest.raises(ValueError):
            store.add("")
        with pytest.raises(ValueError):
            store.add("空订阅")
        with pytest.raises(ValueError):
            store.add("坏天数", keywords=["AI"], days=0)
        with pytest.raises(ValueError):
            store.add("坏天数2", keywords=["AI"], days=366)
        with pytest.raises(ValueError):
            store.add("坏类型", keywords=["AI"], days="很多")

    def test_add_accepts_comma_strings_and_lists(self, tmp_path):
        store = self._store(tmp_path)
        entry = store.add("混合", accounts="人民日报, 机器之心", keywords=["AI"], days=3)
        assert entry["accounts"] == ["人民日报", "机器之心"]
        assert entry["keywords"] == ["AI"] and entry["days"] == 3

    def test_duplicate_accounts_rejected(self, tmp_path):
        store = self._store(tmp_path)
        with pytest.raises(ValueError):
            store.add("重复", accounts=["A", "A"], keywords=None)

    def test_add_upsert_keeps_created_at_and_counters(self, tmp_path):
        store = self._store(tmp_path)
        store.add("订阅A", keywords=["AI"])
        store.mark_checked("订阅A", 4)
        entry = store.add("订阅A", keywords=["AI", "大模型"])
        assert entry["created_at"] == store.get("订阅A")["created_at"]
        assert entry["check_count"] == 1 and entry["last_new_count"] == 4
        assert entry["keywords"] == ["AI", "大模型"]

    def test_remove_get_list_count(self, tmp_path):
        store = self._store(tmp_path)
        store.add("B订阅", keywords=["b"])
        store.add("A订阅", keywords=["a"])
        assert store.count() == 2
        assert [s["name"] for s in store.list()] == ["A订阅", "B订阅"]
        assert store.remove("A订阅") is True
        assert store.remove("A订阅") is False
        assert store.get("A订阅") is None
        assert store.count() == 1

    def test_mark_checked_records_history(self, tmp_path):
        store = self._store(tmp_path)
        store.add("订阅C", keywords=["c"])
        before = datetime.now().isoformat()
        store.mark_checked("订阅C", 2)
        entry = store.get("订阅C")
        assert entry["check_count"] == 1 and entry["last_new_count"] == 2
        assert entry["last_checked"] >= before

    def test_mark_checked_ignores_unknown_subscription(self, tmp_path):
        store = self._store(tmp_path)
        store.mark_checked("不存在的订阅", 1)  # 不应抛错

    def test_clear(self, tmp_path):
        store = self._store(tmp_path)
        store.add("X", keywords=["x"])
        assert store.clear() == 1 and store.count() == 0

    def test_persistence_across_instances(self, tmp_path):
        store = self._store(tmp_path)
        store.add("持久", keywords=["k"], days=2)
        store.mark_checked("持久", 7)
        other = SubscriptionStore(path=str(tmp_path / "subs.json"))
        assert other.count() == 1
        assert other.get("持久")["days"] == 2
        assert other.get("持久")["last_new_count"] == 7


class _FakeSearcher:
    """Records calls; hands back canned article lists per account or keyword."""

    def __init__(self, result_sets=None, blocked=False):
        self.blocked_pages = 0
        self.retries = 0
        self.blocked = blocked
        self.session = None
        self.calls = []
        self._result_sets = result_sets or {}

    def search_account_articles(self, account, keyword=None, max_pages=3):
        self.calls.append(("account", account, keyword, max_pages))
        if self.blocked:
            raise SogouBlocked("搜狗要求验证码")
        return list(self._result_sets.get(account, []))

    def search_by_keyword(self, keyword, max_pages=3):
        self.calls.append(("keyword", keyword, max_pages))
        if self.blocked:
            raise SogouBlocked("搜狗要求验证码")
        return list(self._result_sets.get(keyword, []))


class _FakeFetcher:
    """enrich_articles 给每篇文章补上正文，记录调用。"""

    def __init__(self):
        self.calls = []

    def enrich_articles(self, articles, session=None, max_workers=None):
        self.calls.append([a.get("link") for a in articles])
        out = []
        for a in articles:
            enriched = dict(a)
            enriched["content_text"] = "全文正文内容，讲基金定投的实操步骤。"
            enriched["word_count"] = 20
            out.append(enriched)
        return out


class TestCheckSubscriptions:
    def _setup(self, mcp, monkeypatch, searcher, fetcher=None):
        monkeypatch.setattr(mcp, "_get_searcher", lambda: searcher)
        if fetcher is not None:
            monkeypatch.setattr(mcp, "_get_fetcher", lambda: fetcher)

    def test_no_subscriptions_returns_hint(self, mcp):
        out = mcp.handle_check_subscriptions({})
        assert out["error"] and out["articles"] == []

    def test_unknown_subscription_named(self, mcp):
        out = mcp.handle_check_subscriptions({"name": "不存在的"})
        assert "不存在" in out["error"]

    def test_account_subscription_reports_only_new(self, mcp, monkeypatch):
        searcher = _FakeSearcher({"机器之心": [
            _art(), _art(title="旧文章", link="https://mp.weixin.qq.com/s/old"),
        ]})
        self._setup(mcp, monkeypatch, searcher)
        # 先把"旧文章"记进历史
        mcp._get_state().record([_art(title="旧文章", link="https://mp.weixin.qq.com/s/old")])
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "AI日报", "accounts": ["机器之心"], "days": 7,
        })
        out = mcp.handle_check_subscriptions({})
        assert out["total"] == 1, "已见过的旧文章必须被历史过滤掉"
        assert out["articles"][0]["title"] == "基金定投入门"
        report = out["subscriptions"][0]
        assert report["new_count"] == 1 and report["known_skipped"] == 1

    def test_subscription_keywords_act_as_filter(self, mcp, monkeypatch):
        searcher = _FakeSearcher({"机器之心": [
            _art(title="大模型进展", link="https://mp.weixin.qq.com/s/k1",
                 content="大模型相关的最新进展。"),
            _art(title=" unrelated ", link="https://mp.weixin.qq.com/s/k2",
                 content="完全不相关的内容。"),
        ]})
        self._setup(mcp, monkeypatch, searcher)
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "大模型速递",
            "accounts": ["机器之心"], "keywords": ["大模型"],
        })
        out = mcp.handle_check_subscriptions({})
        assert out["total"] == 1
        assert out["articles"][0]["title"] == "大模型进展"

    def test_keyword_only_subscription_searches_keywords(self, mcp, monkeypatch):
        searcher = _FakeSearcher({"基金定投": [_art()]})
        self._setup(mcp, monkeypatch, searcher)
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "定投观察", "keywords": ["基金定投"],
        })
        out = mcp.handle_check_subscriptions({})
        assert out["total"] == 1
        assert searcher.calls[0][0] == "keyword"

    def test_fetch_content_enriches_new_articles(self, mcp, monkeypatch):
        searcher = _FakeSearcher({"机器之心": [_art()]})
        fetcher = _FakeFetcher()
        self._setup(mcp, monkeypatch, searcher, fetcher)
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "带全文", "accounts": ["机器之心"],
        })
        out = mcp.handle_check_subscriptions({"fetch_content": True})
        assert out["total"] == 1
        assert out["articles"][0]["word_count"] == 20
        assert out["subscriptions"][0]["fetched_full_text"] == 1
        assert fetcher.calls == [["https://mp.weixin.qq.com/s/abc123"]]

    def test_blocked_search_stops_with_warning(self, mcp, monkeypatch):
        searcher = _FakeSearcher(blocked=True)
        self._setup(mcp, monkeypatch, searcher)
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "被封", "accounts": ["机器之心"],
        })
        out = mcp.handle_check_subscriptions({})
        assert out.get("blocked") is True
        assert out["subscriptions"][0]["error"]

    def test_check_updates_subscription_counters(self, mcp, monkeypatch):
        searcher = _FakeSearcher({"机器之心": [_art()]})
        self._setup(mcp, monkeypatch, searcher)
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "计数", "accounts": ["机器之心"],
        })
        mcp.handle_check_subscriptions({})
        entry = mcp._get_subs().get("计数")
        assert entry["check_count"] == 1 and entry["last_new_count"] == 1
        assert entry["last_checked"] is not None

    def test_days_override_narrows_window(self, mcp, monkeypatch):
        searcher = _FakeSearcher({"机器之心": [_art(pub_date="2020-01-01")]})
        self._setup(mcp, monkeypatch, searcher)
        mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "窗口", "accounts": ["机器之心"], "days": 7,
        })
        out = mcp.handle_check_subscriptions({"days": 3})
        assert out["total"] == 0, "超出回看窗口的旧文章应被日期过滤掉"


class TestMcpV160Surface:
    def test_tools_list_contains_eight_new_tools(self, mcp):
        names = {t["name"] for t in mcp.TOOLS}
        for expected in ("index_articles", "search_indexed_articles",
                         "get_index_status", "clear_article_index",
                         "export_rag_corpus", "export_articles_epub",
                         "manage_subscriptions", "check_subscriptions"):
            assert expected in names

    def test_tool_count_at_least_29(self, mcp):
        assert len(mcp.TOOLS) >= 29

    def test_skill_stats_reports_new_sections(self, mcp):
        stats = mcp.handle_skill_stats({})
        assert stats["version"] == mcp.SERVER_VERSION
        assert stats["tool_count"] == len(mcp.TOOLS)
        assert stats["index"]["total_articles"] == 0
        assert stats["subscriptions"]["count"] == 0

    def test_index_and_search_via_dispatch(self, mcp):
        indexed = mcp.call_tool("index_articles", {"articles": [_art()]})
        assert indexed["indexed"] == 1
        hits = mcp.call_tool("search_indexed_articles", {"query": "基金定投"})
        assert hits["total"] == 1
        assert hits["results"][0]["url"] == "https://mp.weixin.qq.com/s/abc123"
        status = mcp.call_tool("get_index_status", {})
        assert status["total_articles"] == 1
        cleared = mcp.call_tool("clear_article_index", {})
        assert cleared["index_entries_removed"] == 1

    def test_index_from_history(self, mcp):
        mcp._get_state().record([_art(title="历史标题文章")])
        out = mcp.call_tool("index_articles", {"from_history": True, "history_limit": 10})
        assert out["indexed"] == 1
        hits = mcp.call_tool("search_indexed_articles", {"query": "历史标题"})
        assert hits["total"] == 1

    def test_index_requires_articles_or_history(self, mcp):
        out = mcp.call_tool("index_articles", {})
        assert "error" in out

    def test_search_requires_query(self, mcp):
        out = mcp.call_tool("search_indexed_articles", {"query": "  "})
        assert "error" in out

    def test_rag_export_via_dispatch(self, mcp):
        out = mcp.call_tool("export_rag_corpus", {"articles": [_art()], "filename": "rag_smoke"})
        assert os.path.exists(out["rag_path"]) and out["chunk_count"] >= 1

    def test_epub_export_via_dispatch(self, mcp):
        out = mcp.call_tool("export_articles_epub", {"articles": [_art()], "filename": "epub_smoke"})
        assert os.path.exists(out["epub_path"])

    def test_manage_subscriptions_crud(self, mcp):
        added = mcp.call_tool("manage_subscriptions", {
            "action": "add", "name": "CRUD", "accounts": ["机器之心"], "keywords": ["AI"],
        })
        assert added["subscription"]["name"] == "CRUD" and added["total"] == 1
        listed = mcp.call_tool("manage_subscriptions", {"action": "list"})
        assert listed["total"] == 1
        removed = mcp.call_tool("manage_subscriptions", {
            "action": "remove", "name": "CRUD",
        })
        assert removed["removed"] is True
        missing = mcp.call_tool("manage_subscriptions", {
            "action": "remove", "name": "CRUD",
        })
        assert missing["removed"] is False and "hint" in missing
        assert mcp.call_tool("manage_subscriptions", {"action": "clear"})["removed"] == 0

    def test_manage_subscriptions_validation_error(self, mcp):
        out = mcp.call_tool("manage_subscriptions", {"action": "add", "name": "空"})
        assert "error" in out and "hint" in out
