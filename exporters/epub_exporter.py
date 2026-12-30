"""Export articles as a browsable EPUB e-book (stdlib only, offline).

The archive follows the EPUB 3 container layout, with an EPUB 2 compat
toc.ncx alongside nav.xhtml so older readers work too. Chapters are the
articles; escaped page text is run through the same markdown subset
converter the ZIP exporter uses, then hardened into well-formed XHTML
(self-closed void tags) so EPUB checkers do not choke on it.
"""

import html as html_module
import re
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.utils import (
    sanitize_filename, ensure_dir, join_within, get_logger, resolve_export_dir,
    file_size_str,
)

logger = get_logger("epub-exporter")


def _esc(value: Any) -> str:
    """Escape untrusted page text before embedding it in generated XHTML."""
    return html_module.escape(str(value or ""), quote=True)


_MD_PATTERNS = [
    (re.compile(r"^### (.+)$", re.M), r"<h3>\1</h3>"),
    (re.compile(r"^## (.+)$", re.M), r"<h2>\1</h2>"),
    (re.compile(r"^# (.+)$", re.M), r"<h1>\1</h1>"),
    (re.compile(r"!\[([^\]]*)\]\(([^)]+)\)"), r'<img alt="\1" src="\2" />'),
    (re.compile(r"\*\*(.+?)\*\*"), r"<strong>\1</strong>"),
    (re.compile(r"\*(.+?)\*"), r"<em>\1</em>"),
    (re.compile(r"\[(.+?)\]\(([^)]+)\)"), r'<a href="\2">\1</a>'),
]


def markdown_to_xhtml(content: str) -> str:
    """Escape page text, convert the markdown subset, keep XHTML well-formed.

    Escaping happens first: article bodies are untrusted page text, and a
    scraped <script> must not survive into the e-book. The img/link
    replacements emit self-closing void tags so the XML parser stays happy.
    """
    escaped = _esc(content or "")
    for pattern, repl in _MD_PATTERNS:
        escaped = pattern.sub(repl, escaped)
    escaped = escaped.replace("\n\n", "</p><p>")
    # Paragraph-ify remaining single newlines too, so chapters read cleanly.
    escaped = escaped.replace("\n", "<br />")
    return f"<p>{escaped}</p>"


_STYLE_CSS = """body { font-family: serif; line-height: 1.7; margin: 1em; }
h1 { font-size: 1.5em; border-bottom: 2px solid #4a6fa5; padding-bottom: 0.3em; }
.meta { color: #555; font-size: 0.85em; margin-bottom: 1em; }
blockquote { border-left: 3px solid #ccc; margin: 0.5em 0; padding-left: 0.8em; color: #555; }
img { max-width: 100%; }
"""

_OPF_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">urn:uuid:{book_uuid}</dc:identifier>
    <dc:title>{book_title}</dc:title>
    <dc:creator>{book_author}</dc:creator>
    <dc:language>zh-CN</dc:language>
    <dc:date>{book_date}</dc:date>
    <meta property="dcterms:modified">{book_date}Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="css" href="style.css" media-type="text/css"/>
{manifest_items}
  </manifest>
  <spine toc="ncx">
    <itemref idref="nav"/>
    <itemref idref="titlepage"/>
{spine_items}
  </spine>
</package>
"""

_CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

_NCX_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="urn:uuid:{book_uuid}"/>
    <meta name="dtb:depth" content="1"/>
  </head>
  <docTitle><text>{book_title}</text></docTitle>
  <navMap>
{nav_points}
  </navMap>
</ncx>
"""

_NAV_XHTML_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN">
<head><title>目录</title><link rel="stylesheet" type="text/css" href="style.css"/></head>

<body>
  <nav epub:type="toc" id="toc">
    <h1>目录</h1>
    <ol>
{nav_items}
    </ol>
  </nav>
</body>
</html>
"""

_CHAPTER_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">
<head>
  <title>{chapter_title}</title>
  <link rel="stylesheet" type="text/css" href="style.css"/>
</head>
<body>
  <h1>{chapter_title}</h1>
  <p class="meta">{meta_line}</p>
  {body_html}
</body>
</html>
"""

_TITLE_PAGE_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">
<head><title>{book_title}</title><link rel="stylesheet" type="text/css" href="style.css"/></head>
<body class="title-page">
  <h1>{book_title}</h1>
  <p class="meta">{book_author}</p>
  <p class="meta">共 {chapter_count} 篇 · 生成于 {generated_at}</p>
</body>
</html>
"""


def _meta_line(article: Dict[str, Any]) -> str:
    parts = []
    if article.get("account"):
        parts.append(f"公众号：{_esc(article['account'])}")
    if article.get("author"):
        parts.append(f"作者：{_esc(article['author'])}")
    if article.get("pub_date"):
        parts.append(f"发布：{_esc(article['pub_date'])}")
    return " · ".join(parts)


class EpubExporter:
    """Pack selected articles into one EPUB 3 (with EPUB 2 compat) e-book."""

    def __init__(self, output_dir=None, config=None):
        # EPUB is binary; default to the temp dir like the ZIP exporter.
        self.output_dir = resolve_export_dir(export_dir=output_dir, config=config)

    def export(
        self,
        articles,
        filename=None,
        book_title=None,
        book_author=None,
    ):
        """Write ``<filename>.epub``; returns the path and book statistics.

        Args:
            articles: Article dicts from search/fetch results.
            filename: Output name (without extension). Defaults to a timestamp.
            book_title: Book title. Defaults to a derived one.
            book_author: Book author line. Defaults to the account names.
        """
        if not articles:
            raise ValueError("没有文章可导出")

        if not book_title:
            first_account = articles[0].get("account", "")
            book_title = f"微信公众号文章合集：{first_account}" if first_account \
                else "微信公众号文章合集"
        book_author = book_author or "、".join(
            sorted({a.get("account", "") for a in articles if a.get("account")})
        ) or "微信文章采集"

        if not filename:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            raw_name = f"wechat_{articles[0].get('account', 'articles')}_{timestamp}"
        else:
            raw_name = filename
        safe_name = sanitize_filename(raw_name, max_len=60)
        if not safe_name or Path(safe_name).name != safe_name:
            raise ValueError(f"非法输出文件名 {raw_name}")

        parent = ensure_dir(self.output_dir)
        # Containment guard: refuse any target that resolves outside output_dir.
        epub_path = join_within(parent, f"{safe_name}.epub")

        book_uuid = uuid.uuid4().hex
        generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")

        chapters = self._build_chapters(articles)

        manifest_items = []
        spine_items = []
        nav_items = []
        nav_points = []
        for idx, chapter in enumerate(chapters, 1):
            href = f"chapter_{idx:03d}.xhtml"
            manifest_items.append(
                f'    <item id="chap{idx}" href="{href}" '
                f'media-type="application/xhtml+xml"/>'
            )
            spine_items.append(f'    <itemref idref="chap{idx}"/>')
            nav_items.append(
                f"      <li><a href=\"{href}\">{_esc(chapter['title'])}</a></li>"
            )
            nav_points.append(
                f"    <navPoint id=\"navpoint-{idx}\" playOrder=\"{idx + 1}\">\n"
                f"      <navLabel><text>{_esc(chapter['title'])}</text></navLabel>\n"
                f"      <content src=\"{href}\"/>\n"
                f"    </navPoint>"
            )

        title_page = _TITLE_PAGE_TEMPLATE.format(
            book_title=_esc(book_title),
            book_author=_esc(book_author),
            chapter_count=len(articles),
            generated_at=generated_at,
        )

        opf = _OPF_TEMPLATE.format(
            book_uuid=book_uuid,
            book_title=_esc(book_title),
            book_author=_esc(book_author),
            book_date=generated_at[:10],
            manifest_items="\n".join(manifest_items),
            spine_items="\n".join(spine_items),
        )
        ncx = _NCX_TEMPLATE.format(
            book_uuid=book_uuid,
            book_title=_esc(book_title),
            nav_points="\n".join(nav_points),
        )
        nav = _NAV_XHTML_TEMPLATE.format(nav_items="\n".join(nav_items))

        with zipfile.ZipFile(epub_path, "w", zipfile.ZIP_DEFLATED) as zf:
            # The mimetype entry must be first and uncompressed for the
            # container to be recognized as an EPUB at all.
            zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                        compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", _CONTAINER_XML)
            zf.writestr("OEBPS/content.opf", opf)
            zf.writestr("OEBPS/toc.ncx", ncx)
            zf.writestr("OEBPS/nav.xhtml", nav)
            zf.writestr("OEBPS/style.css", _STYLE_CSS)
            zf.writestr("OEBPS/titlepage.xhtml", title_page)
            for idx, chapter in enumerate(chapters, 1):
                zf.writestr(f"OEBPS/chapter_{idx:03d}.xhtml", chapter["xhtml"])

        size = file_size_str(epub_path.stat().st_size)
        logger.info(f"EPUB 已导出：{len(chapters)} 章 → {epub_path.name} ({size})")
        return {
            "epub_path": str(epub_path),
            "book_title": book_title,
            "chapter_count": len(chapters),
            "article_count": len(articles),
            "size": size,
            "output_dir": str(parent),
        }

    def _build_chapters(self, articles):
        """One XHTML chapter per article; snippet-only articles keep their note."""
        chapters = []
        for article in articles:
            title = article.get("title") or "未知标题"
            content = article.get("content_markdown") or article.get("content_text", "")
            if not content:
                snippet = article.get("snippet", "")
                if snippet:
                    content = f"> {snippet}\n\n（仅获取到搜索摘要，全文请访问原文链接）"
                else:
                    content = "（未获取到正文内容）"
            body_html = markdown_to_xhtml(content)
            meta = _meta_line(article)
            if article.get("link"):
                meta += f" · <a href=\"{_esc(article['link'])}\">原文链接</a>"
            xhtml = _CHAPTER_TEMPLATE.format(
                chapter_title=_esc(title),
                meta_line=meta,
                body_html=body_html,
            )
            chapters.append({"title": title, "xhtml": xhtml})
        return chapters
