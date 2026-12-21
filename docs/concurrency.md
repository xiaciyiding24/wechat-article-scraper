# 多线程并发爬取说明 · Concurrent Crawling Guide

> 适用版本：v1.5.0 及以后。本文说明并发改造后的功能特性、使用方式与注意事项。
> Applies to v1.5.0 and later. Covers features, usage and caveats of the concurrent scraping engine.

**中文** · [English ↓](#english)

---

## 一、功能特性

1. **并发全文抓取**：`ArticleFetcher.fetch_articles` / `enrich_articles` 把 URL 交给有界线程池
   （默认 4 线程），结果按输入顺序返回；`max_workers=1` 时在原线程顺序执行。
2. **并发翻页发现**：`SogouWeChatSearcher` 按 `max_workers`（默认 2）分块并发翻页，
   保持“遇到第一个空页/验证页即停”的语义；同组内已发出但排在空页之后的请求结果会被丢弃。
3. **并发图片下载**：`ImageDownloader` 把一篇文章或多篇文章的图片任务合并到一个线程池下载，
   单张失败只记一次失败，不影响其它图片。
4. **线程安全限速**：`RateLimiter` 改为“锁内预留时间槽 + 锁外睡眠”，使用单调时钟；
   多线程下请求起始间隔仍严格服从 `rate_limit_min` / `rate_limit_max`，不会一起冲破限速窗口。
   重试（含 429/5xx 退避后的重试）同样重新排限速槽位。
5. **每线程独立 Session**：`requests.Session` 不是线程安全的，工作线程各自持有克隆会话；
   搜狗搜索的多个会话共享同一个 Cookie Jar，保证 `/link?url=` 跳转携带搜索页 Cookie。
6. **单飞（single-flight）**：同一 URL 被并发请求时只发一次网络请求，后到者等待并拿到深拷贝结果。
7. **异常隔离与保序**：单个 URL 抛异常只会让该条变成带 `error` 的结果，整批不中断；
   返回顺序与输入一致，去重仍在并发抓取之后按输入顺序执行（首次出现者胜出）。
8. **熔断**：`fetch.abort_after_blocked`（默认 3）控制连续命中验证/限流页的次数；
   达到阈值后置位停止事件，尚未开始的任务直接返回 `aborted: ...`，重试中的退避睡眠也会被立刻唤醒。
   一次成功抓取会把连续计数清零；设为 `0` 关闭熔断。
9. **缓存并发安全**：缓存文件原子写入（同目录临时文件 + `os.replace`，Windows 读占用时短暂重试）；
   读取返回深拷贝；缓存命中不再先等限速器；清理按保存次数节流，不再每篇都扫描目录。
10. **统计加锁**：`ArticleFetcher.stats`、搜狗 `blocked_pages` / `retries`、去重器计数均在锁内更新，
    并发下不会丢计数。
11. **降级**：线程池无法创建（线程上限、解释器退出等）时自动回退为调用线程顺序执行。

## 二、使用方式

### 1. 配置文件（`config.json`）

```json
{
  "sogou":  { "max_workers": 2, "rate_limit_min": 3.0, "rate_limit_max": 8.0 },
  "fetch":  { "max_workers": 4, "abort_after_blocked": 3,
              "rate_limit_min": 2.0, "rate_limit_max": 5.0 },
  "image":  { "max_workers": 4 }
}
```

| 字段 | 默认 | 说明 |
|---|---|---|
| `sogou.max_workers` | 2 | 搜狗翻页并发数；`1` = 顺序翻页 |
| `fetch.max_workers` | 4 | 全文抓取并发数；`1` = 顺序抓取 |
| `fetch.abort_after_blocked` | 3 | 连续验证/限流页达到该次数后熔断剩余任务；`0` = 不熔断 |
| `image.max_workers` | 4 | 图片下载并发数；`1` = 顺序下载 |

> 线程数会被钳制在 `[1, min(任务数, 32)]`，配置写错不会无限开线程。

### 2. MCP 工具

以下工具新增可选参数 `concurrency`（整数，`1` = 顺序；留空使用配置文件的值）：

- `search_wechat_articles`：搜索后取全文的并发数
- `fetch_wechat_article` / `scrape_from_file`：批量 URL 抓取的并发数
- `batch_scrape`：取全文的并发数
- `download_article_images`：图片下载并发数

```json
{
  "name": "batch_scrape",
  "arguments": {
    "account_name": "人民日报",
    "days": 7,
    "concurrency": 4,
    "export_format": "markdown"
  }
}
```

`get_skill_stats` 的返回新增 `concurrency` 段，回报当前生效的四项配置。

### 3. Python API

```python
from scrapers.sogou_search import SogouWeChatSearcher
from scrapers.article_fetcher import ArticleFetcher
from core.image_downloader import ImageDownloader

# 并发翻页发现（默认 2 线程；限速仍由 rate_limit_* 控制）
searcher = SogouWeChatSearcher(max_workers=2)
articles = searcher.search_account_articles("人民日报", keyword="AI")

# 并发取全文（默认 4 线程；连续 3 篇验证页后熔断）
fetcher = ArticleFetcher(max_workers=4, abort_after_blocked=3)
articles = fetcher.enrich_articles(articles)        # 复用搜索会话的 Cookie Jar

# 单次调用覆盖线程数；1 = 顺序抓取（排障用）
articles = fetcher.enrich_articles(articles, max_workers=1)
urls_result = fetcher.fetch_articles(urls, max_workers=6)

# 并发下载图片
ImageDownloader(output_dir="D:/wechat-images", max_workers=4).download_for_articles(articles)
```

需要自定义并发流程时可直接使用公共助手 `core.concurrency.map_concurrent`：
它保序返回 `TaskResult` 列表，单条异常记录在 `result.error` 上，不会取消同批其它任务。

## 三、注意事项

1. **并发不等于提速到无限**：请求起始速率仍由 `rate_limit_min/max` 决定。线程的作用是让
   “等待限速槽位”和“网络往返”重叠，并去掉旧版搜狗翻页之间重复的 `sleep(2~5s)`；
   调大线程数不会让搜狗/微信放行更多请求，反而更容易触发验证码。
2. **遇到限流先降速**：返回 `blocked: true` 或大量 `aborted` 时，优先降低 `max_workers`、
   增大 `rate_limit_*` 或配置代理，而不是继续加线程。
3. **熔断语义**：`abort_after_blocked` 统计的是“连续”命中验证/限流页；单篇 404/签名错误不计入。
   被熔断跳过的文章会带 `error: "aborted: ..."`，搜索入口会保留标题与摘要，可稍后重试。
4. **单飞与缓存**：同一 URL 并发请求只会真正抓取一次，其余调用计为 `cache_hits`；
   缓存写入是原子的，读取返回副本，调用方修改返回的文章不会污染缓存。
5. **会话与 Cookie**：不要把一个 `requests.Session` 手动传给多个线程并发使用；
   通过 `session=` 传入的会话会被自动按线程克隆（测试替身/自定义客户端原样使用）。
6. **进程边界**：并发是线程级的。不要让多个进程同时写同一个 `data/` 目录（缓存与历史没有跨进程锁）。
7. **排障**：怀疑并发导致问题时，把对应 `max_workers` / `concurrency` 设为 `1` 复现；
   测试套件 `tests/test_v150_concurrency.py` 覆盖限速、保序、异常隔离、单飞、熔断、缓存原子写等场景。

<a id="english"></a>

---

## English

### Features

1. **Concurrent full-text fetching** — `ArticleFetcher.fetch_articles` / `enrich_articles` fan URLs
   out over a bounded thread pool (4 workers by default) and return results in input order;
   `max_workers=1` runs inline on the calling thread.
2. **Concurrent page discovery** — `SogouWeChatSearcher` fetches pages in chunks of `max_workers`
   (2 by default) while keeping the old stop rule: the first empty/blocked page ends the walk,
   and pages in the same chunk that come after it are discarded.
3. **Concurrent image downloads** — `ImageDownloader` flattens all image tasks of an article (or a
   batch of articles) into one pool; one failed image is counted and never aborts the rest.
4. **Thread-safe rate limiting** — `RateLimiter` now reserves the next send slot under a lock and
   sleeps outside it, using a monotonic clock. Request *start* spacing still strictly follows
   `rate_limit_min` / `rate_limit_max`, so worker threads cannot stampede the site together.
   Retries (including 429/5xx backoff retries) reserve a fresh slot too.
5. **One session per thread** — `requests.Session` is not thread-safe, so each worker gets its own
   clone; Sogou sessions share one cookie jar so `/link?url=` hops carry the search cookies.
6. **Single-flight** — concurrent requests for the same URL hit the network once; followers wait
   and receive a deep copy of the leader's result.
7. **Exception isolation and ordering** — a failing URL becomes an error record for that item only;
   the batch keeps going and results stay in input order. Deduplication still runs after the
   concurrent fetch, in input order (first occurrence wins).
8. **Circuit breaker** — `fetch.abort_after_blocked` (default 3) counts consecutive captcha /
   rate-limit pages; once reached, a shared stop event makes pending items return `aborted: ...`
   immediately and wakes up backoff sleeps. A successful fetch resets the streak; `0` disables it.
9. **Concurrency-safe cache** — cache files are written atomically (temp file in the same directory
   plus `os.replace`, with a short retry when Windows readers hold the target open); reads return a
   deep copy; cache hits no longer wait for the rate limiter; pruning is throttled instead of
   scanning the directory on every save.
10. **Locked counters** — `ArticleFetcher.stats`, Sogou `blocked_pages` / `retries` and dedup
    counters are updated under locks, so no increment is lost under concurrency.
11. **Graceful degradation** — if the pool cannot be created (thread limit, interpreter shutdown),
    remaining items run inline on the calling thread.

### Usage

`config.json` knobs: `sogou.max_workers` (2), `fetch.max_workers` (4),
`fetch.abort_after_blocked` (3), `image.max_workers` (4). Worker counts are clamped to
`[1, min(item_count, 32)]`.

MCP tools `search_wechat_articles`, `fetch_wechat_article`, `scrape_from_file`, `batch_scrape` and
`download_article_images` accept an optional `concurrency` argument (`1` = sequential, omit to use
the config value). `get_skill_stats` reports the effective values under `concurrency`.

```python
from scrapers.article_fetcher import ArticleFetcher

fetcher = ArticleFetcher(max_workers=4, abort_after_blocked=3)
articles = fetcher.enrich_articles(search_results)          # concurrent, order preserved
articles = fetcher.enrich_articles(search_results, max_workers=1)  # sequential override
```

Custom pipelines can use `core.concurrency.map_concurrent`, which returns ordered `TaskResult`
objects with per-item `error` and never cancels sibling tasks.

### Caveats

1. **Concurrency does not raise the request rate.** Starts are still paced by
   `rate_limit_min/max`; threads only overlap rate-limit waits with network latency and remove the
   old duplicate `sleep(2–5s)` between Sogou pages. More workers will not make Sogou/WeChat accept
   more requests — they make captcha walls more likely.
2. **Back off when throttled.** On `blocked: true` or many `aborted` results, lower `max_workers`,
   raise `rate_limit_*`, or configure a proxy instead of adding threads.
3. **Breaker semantics.** Only consecutive captcha/rate-limit pages count; a 404 or signature error
   does not. Skipped items carry `error: "aborted: ..."`; search entry points keep their title and
   summary so they can be retried later.
4. **Single-flight and cache.** One URL is fetched once even under concurrent calls; followers are
   counted as `cache_hits`. Writes are atomic and reads return copies, so mutating a returned
   article never corrupts the cache.
5. **Sessions and cookies.** Do not share one `requests.Session` across threads manually; a session
   passed via `session=` is cloned per thread (test doubles and custom clients are used as-is).
6. **Process boundary.** Concurrency is thread-level. Do not point several processes at the same
   `data/` directory — cache and history have no cross-process lock.
7. **Debugging.** Set the relevant `max_workers` / `concurrency` to `1` to reproduce sequentially.
   `tests/test_v150_concurrency.py` covers pacing, ordering, exception isolation, single-flight,
   the circuit breaker and atomic cache writes.
