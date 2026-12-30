"""Export articles as a RAG-ready JSONL corpus of semantic chunks.

Each line is one standalone passage with its source metadata (title, account,
link, publish date, chunk position), sized for embedding models and vector
stores (Dify datasets, local RAG pipelines). Pure text in/out — no API calls,
no binary artifacts.
"""

import json
import os
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.utils import (
    sanitize_filename, ensure_dir, join_within, get_logger, resolve_export_dir,
)

logger = get_logger("rag-exporter")

# Chunk size bounds: below 200 chars a passage carries too little context to
# embed well; above 4000 it stops being a retrievable unit.
MIN_CHUNK_SIZE = 200
MAX_CHUNK_SIZE = 4000
# Paragraphs shorter than this are glued to the next one instead of standing alone.
_MIN_PARAGRAPH = 30

_DEFAULT_CHUNK_SIZE = 600
_DEFAULT_OVERLAP = 100

_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])")
_MD_NOISE = re.compile(r"!\[|\[|\]\([^)]*\)|\]|[#>*`_]+")


def article_body(article: Dict[str, Any]) -> str:
    """Plain text body for chunking: full text > markdown (stripped) > snippet."""
    body = article.get("content_text")
    if not body:
        body = article.get("content_markdown", "")
    body = _MD_NOISE.sub("", body or "")
    if not body.strip():
        body = article.get("snippet", "") or ""
    return body.strip()


def _split_long_paragraph(text, chunk_size, overlap):
    """Cut an oversized paragraph at sentence boundaries, with tail overlap."""
    sentences = [s for s in _SENTENCE_END.split(text) if s.strip()]
    pieces = []
    buf = ""
    for sentence in sentences:
        if len(sentence) > chunk_size:
            # Pathological sentence: hard-split with tail overlap.
            if buf:
                pieces.append(buf)
                buf = ""
            step = chunk_size - overlap
            for i in range(0, len(sentence), step):
                pieces.append(sentence[i:i + chunk_size])
                if i + chunk_size >= len(sentence):
                    break
            continue
        if buf and len(buf) + len(sentence) > chunk_size:
            pieces.append(buf)
            buf = buf[-overlap:] if overlap else ""
        buf += sentence
    if buf.strip():
        pieces.append(buf)
    return pieces


def chunk_article(article, chunk_size, overlap):
    """Split one article's body into overlapping, paragraph-aligned chunks."""
    body = article_body(article)
    if not body:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    # Tiny paragraphs read better glued to their neighbour.
    merged = []
    for para in paragraphs:
        if merged and len(para) < _MIN_PARAGRAPH:
            merged[-1] = merged[-1] + "\n" + para
        else:
            merged.append(para)

    chunks = []
    buf = ""
    for para in merged:
        if len(para) > chunk_size:
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.extend(_split_long_paragraph(para, chunk_size, overlap))
            continue
        if buf and len(buf) + len(para) + 1 > chunk_size:
            chunks.append(buf)
            buf = para
        else:
            buf = f"{buf}\n{para}" if buf else para
    if buf.strip():
        chunks.append(buf)
    return [c.strip() for c in chunks if c.strip()]


class RagExporter:
    """Write article corpora as JSONL files of chunked passages."""

    def __init__(self, output_dir=None, config=None):
        self.output_dir = resolve_export_dir(export_dir=output_dir, config=config)
        rag_cfg = (config or {}).get("rag", {}) or {}
        self.default_chunk_size = int(rag_cfg.get("chunk_size", _DEFAULT_CHUNK_SIZE))
        self.exp_overlap = int(rag_cfg.get("overlap", _DEFAULT_OVERLAP))

    def export(self, articles, filename=None, chunk_size=None, overlap=None):
        """Write a JSONL corpus; returns the path and corpus statistics.

        Args:
            articles: Article dicts from search/fetch results.
            filename: Output name (without extension). Defaults to a timestamp.
            chunk_size: Target characters per chunk (clamped to a safe range).
            overlap: Characters carried from the previous chunk on hard splits.
        """
        if not articles:
            raise ValueError("没有文章可导出")

        chunk_size = max(MIN_CHUNK_SIZE, min(MAX_CHUNK_SIZE,
                        int(chunk_size or self.default_chunk_size)))
        overlap = max(0, min(int(overlap if overlap is not None else self.exp_overlap),
                             chunk_size // 2))

        if not filename:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            first_account = articles[0].get("account", "wechat")
            raw_name = f"rag_{first_account}_{timestamp}"
        else:
            raw_name = filename
        safe_name = sanitize_filename(raw_name, max_len=60)
        if not safe_name or Path(safe_name).name != safe_name:
            raise ValueError(f"非法输出文件名 {raw_name}")

        parent = ensure_dir(self.output_dir)
        # Containment guard: refuse any target that resolves outside output_dir.
        out_path = join_within(parent, f"{safe_name}.jsonl")

        corpus_id = uuid.uuid4().hex[:12]

        lines = []
        skipped_no_content = []
        chunks_by_url = {}

        for article in articles:
            chunks = chunk_article(article, chunk_size, overlap)
            link = article.get("link") or article.get("url") or ""
            if not chunks:
                skipped_no_content.append(article.get("title", "") or link)
                continue
            chunks_by_url[link] = chunks

        for article in articles:
            link = article.get("link") or article.get("url") or ""
            chunks = chunks_by_url.get(link)
            if not chunks:
                continue
            total = len(chunks)
            for idx, text in enumerate(chunks, 1):
                record = {
                    "chunk_id": f"{corpus_id}-{len(lines) + 1:06d}",
                    "text": text,
                    "char_count": len(text),
                    "title": article.get("title", ""),
                    "account": article.get("account", ""),
                    "author": article.get("author", ""),
                    "pub_date": article.get("pub_date", ""),
                    "link": link,
                    "chunk_index": idx,
                    "chunk_total": total,
                    "exported_at": datetime.now().isoformat(),
                }
                lines.append(json.dumps(record, ensure_ascii=False))

        # Atomic write: temp file in the target directory, then os.replace.
        fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=".rag_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                for line in lines:
                    f.write(line + "\n")
            os.replace(tmp_name, out_path)
        finally:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)

        chunk_lengths = [json.loads(line)["char_count"] for line in lines]
        result = {
            "rag_path": str(out_path),
            "article_count": len(chunks_by_url),
            "chunk_count": len(lines),
            "skipped_no_content": skipped_no_content,
            "avg_chunk_chars": (
                round(sum(chunk_lengths) / len(chunk_lengths), 1) if chunk_lengths else 0
            ),
            "chunk_size": chunk_size,
            "overlap": overlap,
            "output_dir": str(parent),
            "hint": "JSONL 每行一个语料块，可直接导入 Dify Dataset 或本地向量库",
        }
        if skipped_no_content:
            result["warning"] = (
                f"{len(skipped_no_content)} 篇没有正文，未产出语料（仅标题/摘要的搜索结果）"
            )
        logger.info(f"RAG 语料已导出：{len(lines)} 块 / {len(chunks_by_url)} 篇 → {out_path.name}")
        return result
