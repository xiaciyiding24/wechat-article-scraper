"""Export article metadata as an Excel-friendly CSV ledger and/or RSS 2.0 feed.

Both formats are plain text, generated offline with the standard library only.
The CSV uses a UTF-8 BOM so Chinese columns open cleanly in Excel and neutralizes
spreadsheet formula prefixes in untrusted page text. The RSS feed escapes all
page-derived values and is safe to subscribe to in a feed reader.
"""

import csv
import html as html_module
import io
import os
import tempfile
import uuid
from datetime import datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.utils import (
    ensure_dir, get_logger, join_within, resolve_export_dir, sanitize_filename,
)

logger = get_logger("catalog-exporter")

CSV_COLUMNS = ["标题", "公众号", "作者", "发布日期", "字数", "链接", "摘要"]
_FORMULA_PREFIX = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: Any) -> str:
    """Normalize a cell for CSV, blocking spreadsheet formula injection."""
    text = str(value if value is not None else "").replace("\x00", " ")
    if text.startswith(_FORMULA_PREFIX):
        text = "'" + text
    return text


def _esc(value: Any) -> str:
    return html_module.escape(str(value or ""), quote=True)


def _cdata_safe(value: Any) -> str:
    """Escape text for an XML element (no raw CDATA from untrusted pages)."""
    return _esc(value)


def _rfc822(value: Any) -> str:
    """Best-effort RFC 822 pubDate for RSS readers."""
    from core.utils import parse_pub_date

    dt = parse_pub_date(value)
    return format_datetime(dt) if dt else ""


def _safe_name(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or ".." in text or "/" in text or "\\" in text:
        raise ValueError(f"非法输出文件名 {raw}")
    name = sanitize_filename(text, max_len=60)
    if not name or name.startswith(".") or Path(name).name != name:
        raise ValueError(f"非法输出文件名 {raw}")
    return name


def _atomic_write(path: Path, content: str, encoding: str = "utf-8") -> None:
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".catalog_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)


def build_csv(articles: List[Dict[str, Any]]) -> str:
    """Build an Excel-friendly CSV ledger (BOM included)."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for article in articles:
        link = article.get("link") or article.get("url") or ""
        summary = (
            article.get("snippet")
            or article.get("summary")
            or (article.get("content_text") or "")[:120]
        )
        writer.writerow([
            _cell(article.get("title")),
            _cell(article.get("account")),
            _cell(article.get("author")),
            _cell(article.get("pub_date")),
            _cell(article.get("word_count") or 0),
            _cell(link),
            _cell(summary),
        ])
    return "\ufeff" + buf.getvalue()


def build_rss(
    articles: List[Dict[str, Any]],
    title: str = "微信公众号文章合集",
    link: str = "https://mp.weixin.qq.com/",
    description: str = "由 wechat-article-scraper 离线导出的文章订阅源",
) -> str:
    """Build a well-formed RSS 2.0 document with escaped page text."""
    guid = uuid.uuid4().hex[:12]
    now = format_datetime(datetime.now())
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        f"    <title>{_cdata_safe(title)}</title>",
        f"    <link>{_cdata_safe(link)}</link>",
        f"    <description>{_cdata_safe(description)}</description>",
        f"    <lastBuildDate>{now}</lastBuildDate>",
        f"    <generator>wechat-article-scraper</generator>",
        f"    <guid isPermaLink=\"false\">urn:uuid:{guid}</guid>",
    ]
    for article in articles:
        url = article.get("link") or article.get("url") or ""
        summary = (
            article.get("snippet")
            or article.get("summary")
            or (article.get("content_text") or "")[:200]
        )
        lines.extend([
            "    <item>",
            f"      <title>{_cdata_safe(article.get('title'))}</title>",
            f"      <link>{_cdata_safe(url)}</link>",
            f"      <guid isPermaLink=\"true\">{_cdata_safe(url)}</guid>",
            f"      <pubDate>{_rfc822(article.get('pub_date'))}</pubDate>",
            f"      <author>{_cdata_safe(article.get('account') or article.get('author'))}</author>",
            f"      <description>{_cdata_safe(summary)}</description>",
            "    </item>",
        ])
    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


class CatalogExporter:
    """Write CSV metadata ledgers and RSS 2.0 feeds."""

    def __init__(self, output_dir=None, config=None):
        self.output_dir = resolve_export_dir(export_dir=output_dir, config=config)

    def export(
        self,
        articles: List[Dict[str, Any]],
        formats: Any = None,
        filename: Optional[str] = None,
        title: Optional[str] = None,
        link: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Write the requested formats atomically and return their paths.

        ``formats`` accepts a list such as ``["csv", "rss"]`` or a string
        ``"csv"`` / ``"rss"`` / ``"both"``.
        """
        if not articles:
            raise ValueError("没有文章可导出")

        if formats is None:
            selected = ["csv", "rss"]
        elif isinstance(formats, str):
            raw = formats.strip().lower()
            selected = ["csv", "rss"] if raw == "both" else [raw]
        else:
            selected = [str(f).strip().lower() for f in formats]
        invalid = [f for f in selected if f not in ("csv", "rss")]
        if invalid:
            raise ValueError(f"不支持的导出格式: {invalid}（可选 csv / rss / both）")
        selected = list(dict.fromkeys(selected)) or ["csv", "rss"]

        if not filename:
            filename = "wechat_catalog_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = _safe_name(filename)
        parent = ensure_dir(self.output_dir)
        result: Dict[str, Any] = {
            "article_count": len(articles),
            "output_dir": str(parent),
            "formats": selected,
        }

        if "csv" in selected:
            csv_path = join_within(parent, f"{safe_name}.csv")
            _atomic_write(csv_path, build_csv(articles), encoding="utf-8")
            result["csv_path"] = str(csv_path)
        if "rss" in selected:
            rss_path = join_within(parent, f"{safe_name}.xml")
            _atomic_write(rss_path, build_rss(
                articles, title=title or "微信公众号文章合集",
                link=link or "https://mp.weixin.qq.com/",
                description=description or "由 wechat-article-scraper 离线导出的文章订阅源",
            ))
            result["rss_path"] = str(rss_path)
        result["hint"] = "CSV 带 UTF-8 BOM 可直接用 Excel 打开；RSS 2.0 XML 可导入订阅阅读器"
        logger.info(f"目录已导出：{len(articles)} 篇 / {','.join(selected)} → {safe_name}")
        return result
