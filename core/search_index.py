"""Local full-text index over scraped articles (SQLite FTS5, fully offline).

Chinese text has no word boundaries, so bodies are pre-tokenized into
overlapping bigrams before they reach FTS5's unicode61 tokenizer — the same
trick offline Chinese search engines use. Latin/digit runs keep whole words.
Queries go through the identical tokenizer, so what was indexed is what gets
matched, and BM25 ranks the hits.

The database file is binary, so by default it lives in the system temp dir
(binary artifacts must never sit inside the skill package). Pin it with
WECHAT_SCRAPER_INDEX_PATH, or set WECHAT_SCRAPER_DATA_DIR to relocate every
piece of state at once.
"""

import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .utils import canonicalize_url, file_size_str, get_logger, temp_base_dir

logger = get_logger("search-index")

ENV_INDEX_PATH = "WECHAT_SCRAPER_INDEX_PATH"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    url        TEXT PRIMARY KEY,
    title      TEXT DEFAULT '',
    account    TEXT DEFAULT '',
    author     TEXT DEFAULT '',
    pub_date   TEXT DEFAULT '',
    word_count INTEGER DEFAULT 0,
    content    TEXT DEFAULT '',
    indexed_at TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
    title_t,
    body_t,
    url UNINDEXED
);
"""

# CJK runs and latin/digit runs are the only things worth a token.
_TOKEN_RUN = re.compile(r"([\u3400-\u9fff\uf900-\ufaff]+|[A-Za-z0-9]+)")
# Markdown residue that would otherwise become noise tokens.
_MD_NOISE = re.compile(r"!\[|\[|\]\([^)]*\)|\]|[#>*`_]+")

_SCHEMA_VERSION = 1


def tokenize(text: str) -> List[str]:
    """CJK runs → overlapping bigrams (a lone char stays itself); words stay words."""
    tokens: List[str] = []
    for run in _TOKEN_RUN.findall(text or ""):
        if run.isascii():
            tokens.append(run.lower())
        elif len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def extract_index_text(article: Dict[str, Any]) -> str:
    """Best-effort plain text for indexing: full text > markdown > snippet."""
    body = article.get("content_text")
    if not body:
        body = article.get("content_markdown", "")
    body = _MD_NOISE.sub("", body or "")
    if not body.strip():
        body = article.get("snippet", "") or ""
    return body.strip()


def _match_query(query: str, match_any: bool = False) -> str:
    """Turn a raw query into an FTS5 MATCH expression through the tokenizer.

    Each whitespace-separated term becomes one quoted phrase of its bigram
    sequence (keeps adjacency: 基金定投 must appear as a run, not scattered).
    Terms join with AND by default, OR with ``match_any``. Tokens are CJK
    bigrams or [a-z0-9]+ words, so no FTS5 syntax escaping is needed.
    """
    phrases = []
    for term in (query or "").split():
        tokens = tokenize(term)
        if tokens:
            phrases.append('"' + " ".join(tokens) + '"')
    if not phrases:
        return ""
    joiner = " OR " if match_any else " "
    return joiner.join(phrases)


def _date_key(value: Any) -> str:
    """Normalize mixed publish-date formats to YYYY-MM-DD for range filters.

    Sogou/WeChat dates arrive as ISO timestamps, ``2025年1月5日``,
    ``2025/1/5`` or plain text; SQLite string comparison would otherwise
    silently drop the non-ISO ones.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    m = re.match(r"^(\d{4})[年/\-..](\d{1,2})[月/\-..](\d{1,2})", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text[:10]


def _snippet(content: str, query: str, width: int = 80) -> str:
    """Clean snippet from the raw text: first place any query term appears."""
    content = re.sub(r"\s+", " ", content or "").strip()
    if not content:
        return ""
    lowered = content.lower()
    pos = -1
    for term in (query or "").split():
        found = lowered.find(term.lower())
        if found >= 0 and (pos < 0 or found < pos):
            pos = found
    if pos < 0:
        return content[:width] + ("…" if len(content) > width else "")
    start = max(0, pos - width // 3)
    end = min(len(content), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    return prefix + content[start:end] + suffix


class SearchIndex:
    """FTS5-backed index; one connection per operation, one writer at a time."""

    def __init__(self, path: Optional[str] = None):
        if path:
            self.path = Path(path)
        else:
            self.path = default_index_path()
        self._ensure_schema()

    # -- setup --

    @staticmethod
    def fts5_available() -> bool:
        try:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
                return True
            finally:
                conn.close()
        except sqlite3.Error:
            return False

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self.path))

    def _ensure_schema(self) -> None:
        try:
            with self._connect() as conn:
                conn.executescript(_SCHEMA)
        except sqlite3.OperationalError as e:
            raise RuntimeError(f"全文索引不可用（{e}）；该环境缺少 SQLite FTS5 支持") from e

    # -- write --

    def index_articles(self, articles: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Upsert articles (keyed by canonical link). Returns how many were added."""
        now = datetime.now().isoformat()
        indexed = skipped = 0
        with self._connect() as conn:
            for article in articles or []:
                link = article.get("link") or article.get("url") or ""
                url = canonicalize_url(link)
                if not url:
                    skipped += 1
                    continue
                title = article.get("title", "") or ""
                content = extract_index_text(article)
                title_tokens = " ".join(tokenize(title))
                body_tokens = " ".join(tokenize(content))
                if not title_tokens and not body_tokens:
                    skipped += 1
                    continue
                meta = (
                    title,
                    article.get("account", "") or "",
                    article.get("author", "") or "",
                    _date_key(article.get("pub_date")),
                    int(article.get("word_count") or 0),
                    content,
                    now,
                )
                cur = conn.execute(
                    "SELECT rowid FROM articles WHERE url = ?", (url,)
                )
                row = cur.fetchone()
                if row:
                    article_rowid = row[0]
                    # Upsert must refresh metadata too: otherwise re-indexing a
                    # title-only history entry leaves stale/empty content behind,
                    # so snippets and catalog exports read the old record.
                    conn.execute(
                        """UPDATE articles SET title=?, account=?, author=?,
                           pub_date=?, word_count=?, content=?, indexed_at=?
                           WHERE rowid=?""",
                        meta + (article_rowid,),
                    )
                    conn.execute(
                        "DELETE FROM articles_fts WHERE url = ?", (url,)
                    )
                else:
                    cur = conn.execute(
                        """INSERT INTO articles
                           (url, title, account, author, pub_date, word_count,
                            content, indexed_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (url,) + meta,
                    )
                    article_rowid = cur.lastrowid
                conn.execute(
                    "INSERT INTO articles_fts (rowid, title_t, body_t, url) "
                    "VALUES (?, ?, ?, ?)",
                    (article_rowid, title_tokens, body_tokens, url),
                )
                indexed += 1
        logger.info(f"索引完成：新增/更新 {indexed} 篇，跳过 {skipped} 篇 → {self.path.name}")
        return {
            "indexed": indexed,
            "skipped": skipped,
            "total": self.count(),
            "path": str(self.path),
        }

    def remove(self, urls: List[str]) -> int:
        """Drop articles by link (canonicalized). Returns how many were removed."""
        removed = 0
        with self._connect() as conn:
            for link in urls or []:
                url = canonicalize_url(link)
                if not url:
                    continue
                cur = conn.execute("DELETE FROM articles WHERE url = ?", (url,))
                conn.execute("DELETE FROM articles_fts WHERE url = ?", (url,))
                removed += cur.rowcount
        return removed

    def clear(self) -> int:
        """Drop the whole index. Returns how many articles were removed."""
        total = self.count()
        with self._connect() as conn:
            conn.execute("DELETE FROM articles")
            conn.execute("DELETE FROM articles_fts")
        return total

    # -- read --

    def count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]

    @staticmethod
    def _conditions(
        query: str,
        match_any: bool,
        account: Optional[str],
        start_date: Optional[str],
        end_date: Optional[str],
        days: Optional[int],
    ) -> Tuple[str, str, List[Any]]:
        """Build the FROM/WHERE clauses shared by search and fetch_articles."""
        if days and not start_date:
            start_date = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")
        start = _date_key(start_date) or "0000-01-01"
        end = _date_key(end_date) or "9999-12-31"
        account_filter = f"%{account}%" if account else "%"

        match = _match_query(query, match_any=match_any) if query else ""
        if match:
            from_sql = ("FROM articles_fts "
                        "JOIN articles a ON a.url = articles_fts.url")
            clauses = ["articles_fts MATCH ?"]
            params: List[Any] = [match]
        else:
            from_sql = "FROM articles a"
            clauses = []
            params = []
        clauses.extend([
            "a.account LIKE ?",
            "substr(a.pub_date, 1, 10) >= ?",
            "substr(a.pub_date, 1, 10) <= ?",
        ])
        params.extend([account_filter, start, end])
        return from_sql, " AND ".join(clauses), params

    @staticmethod
    def _order_by(sort_by: Optional[str]) -> str:
        orders = {
            "relevance": "rank_score ASC, substr(a.pub_date, 1, 10) DESC",
            "date_desc": "substr(a.pub_date, 1, 10) DESC, rank_score ASC",
            "date_asc": "substr(a.pub_date, 1, 10) ASC, rank_score ASC",
            "title": "a.title ASC, rank_score ASC",
        }
        return orders.get(str(sort_by or "relevance").lower(), orders["relevance"])

    def _query_rows(
        self,
        query: str = "",
        account: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: Optional[int] = None,
        limit: int = 20,
        offset: int = 0,
        match_any: bool = False,
        sort_by: str = "relevance",
    ) -> Tuple[List[Tuple[Any, ...]], int]:
        """Return (rows, total_matching) for one filtered query."""
        from_sql, where_sql, params = self._conditions(
            query, match_any, account, start_date, end_date, days
        )
        rank_expr = ("bm25(articles_fts, 10.0, 1.0)" if "articles_fts MATCH" in where_sql
                     else "0.0")
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        sql = f"""
            SELECT a.url, a.title, a.account, a.author, a.pub_date,
                   a.word_count, a.content, {rank_expr} AS rank_score
            {from_sql}
            WHERE {where_sql}
            ORDER BY {self._order_by(sort_by)}
            LIMIT ? OFFSET ?
        """
        count_sql = f"SELECT COUNT(*) {from_sql} WHERE {where_sql}"
        with self._connect() as conn:
            matched = conn.execute(count_sql, params).fetchone()[0]
            rows = conn.execute(sql, params + [limit, offset]).fetchall()
        return rows, matched

    def search(
        self,
        query: str,
        account: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: Optional[int] = None,
        limit: int = 20,
        match_any: bool = False,
        snippet_width: int = 80,
        offset: int = 0,
        sort_by: str = "relevance",
    ) -> Dict[str, Any]:
        """BM25-ranked full-text search with clean snippets from raw content.

        ``total`` stays the number of returned rows for backward compatibility;
        ``matched_total`` is the true hit count before LIMIT/OFFSET.
        """
        match = _match_query(query, match_any=match_any)
        if not match:
            return {"query": query, "total": 0, "matched_total": 0, "results": [],
                    "offset": 0, "limit": max(1, int(limit)), "has_more": False,
                    "sort_by": sort_by,
                    "hint": "查询词没有可检索的内容（纯标点/空白）"}

        rows, matched = self._query_rows(
            query=query, account=account, start_date=start_date,
            end_date=end_date, days=days, limit=limit, offset=offset,
            match_any=match_any, sort_by=sort_by,
        )
        results = []
        for url, title, acc, author, pub_date, word_count, content, score in rows:
            results.append({
                "url": url,
                "title": title,
                "account": acc,
                "author": author,
                "pub_date": pub_date,
                "word_count": word_count,
                "score": round(-score, 3),
                "snippet": _snippet(content, query, snippet_width),
            })
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
        return {
            "query": query,
            "total": len(results),
            "matched_total": matched,
            "results": results,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(results) < matched,
            "sort_by": sort_by,
        }

    def fetch_articles(
        self,
        query: str = "",
        account: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        match_any: bool = False,
        sort_by: str = "relevance",
    ) -> List[Dict[str, Any]]:
        """Rebuild exporter-ready article dicts from the offline index.

        This closes the collect → index → search → export loop without passing
        full article lists back through the MCP protocol.
        """
        rows, _ = self._query_rows(
            query=query, account=account, start_date=start_date,
            end_date=end_date, days=days, limit=limit, offset=offset,
            match_any=match_any, sort_by=sort_by,
        )
        articles = []
        for url, title, acc, author, pub_date, word_count, content, score in rows:
            body = (content or "").strip()
            articles.append({
                "title": title,
                "account": acc,
                "author": author,
                "pub_date": pub_date,
                "word_count": word_count,
                "link": url,
                "url": url,
                "content_text": body,
                "snippet": _snippet(body, query, 80) if body else "",
                "score": round(-score, 3),
            })
        return articles

    def prune(
        self,
        urls: Optional[List[str]] = None,
        account: Optional[str] = None,
        before_date: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Selectively delete indexed entries by link/account/date.

        At least one criterion is required; ``dry_run=True`` only reports the
        matches so a destructive cleanup can be reviewed first.
        """
        criteria = [bool(urls), bool(account), bool(before_date)]
        if not any(criteria):
            return {"error": "请至少提供 urls / account / before_date 之一"}

        canonical = [u for u in (canonicalize_url(x) for x in (urls or [])) if u]
        clauses = []
        params: List[Any] = []
        if canonical:
            marks = ",".join("?" for _ in canonical)
            clauses.append(f"url IN ({marks})")
            params.extend(canonical)
        if account:
            clauses.append("account LIKE ?")
            params.append(f"%{account}%")
        if before_date:
            clauses.append("substr(pub_date, 1, 10) < ?")
            params.append(_date_key(before_date) or str(before_date))
        where_sql = " AND ".join(clauses)

        with self._connect() as conn:
            matched_rows = conn.execute(
                f"SELECT url FROM articles WHERE {where_sql} ORDER BY url", params
            ).fetchall()
            matched_urls = [r[0] for r in matched_rows]
            removed = 0
            if matched_urls and not dry_run:
                marks = ",".join("?" for _ in matched_urls)
                removed = conn.execute(
                    f"DELETE FROM articles WHERE url IN ({marks})", matched_urls
                ).rowcount
                conn.execute(
                    f"DELETE FROM articles_fts WHERE url IN ({marks})", matched_urls
                )
        return {
            "matched": len(matched_urls),
            "removed": 0 if dry_run else removed,
            "dry_run": bool(dry_run),
            "urls": matched_urls[:20],
            "remaining": self.count(),
            "hint": "dry_run=true 仅预览；去掉 dry_run 后执行删除" if dry_run else "",
        }

    def stats(self) -> Dict[str, Any]:
        size = self.path.stat().st_size if self.path.exists() else 0
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            accounts = [r[0] for r in conn.execute(
                "SELECT DISTINCT account FROM articles "
                "WHERE account != '' ORDER BY account"
            )]
            dates = [r[0] for r in conn.execute(
                "SELECT pub_date FROM articles WHERE pub_date != ''"
            )]
            by_account = Counter(
                r[0] or "(未标注)" for r in conn.execute("SELECT account FROM articles")
            )
            by_year = Counter(
                (r[0] or "")[:4] or "(未知)"
                for r in conn.execute("SELECT pub_date FROM articles")
            )
            full_text = conn.execute(
                "SELECT COUNT(*) FROM articles WHERE length(trim(content)) > 0"
            ).fetchone()[0]
        return {
            "schema": _SCHEMA_VERSION,
            "path": str(self.path),
            "db_size": file_size_str(size),
            "total_articles": total,
            "accounts": accounts,
            "account_count": len(accounts),
            "date_range": {
                "earliest": min(dates) if dates else None,
                "latest": max(dates) if dates else None,
            },
            "facets": {
                "accounts": [
                    {"account": k, "count": v}
                    for k, v in sorted(by_account.items(), key=lambda kv: (-kv[1], kv[0]))
                ],
                "years": [
                    {"year": k, "count": v}
                    for k, v in sorted(by_year.items(), key=lambda kv: (-kv[1], kv[0]))
                ],
                "full_text_count": full_text,
                "title_only_count": total - full_text,
            },
            "fts5_available": self.fts5_available(),
        }


def default_index_path() -> Path:
    """Where the SQLite file lives.

    Binary artifacts must stay out of the skill package, so the fallback is
    the system temp dir. WECHAT_SCRAPER_INDEX_PATH pins one file; sharing
    WECHAT_SCRAPER_DATA_DIR (tests / a chosen data dir) relocates it with the
    rest of the state.
    """
    pinned = os.environ.get(ENV_INDEX_PATH)
    if pinned:
        return Path(pinned)
    data_dir = os.environ.get("WECHAT_SCRAPER_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "search_index.db"
    return temp_base_dir() / "search_index.db"
