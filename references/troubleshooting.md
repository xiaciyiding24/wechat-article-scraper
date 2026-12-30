# 故障排查与边界（v1.7.0）

> 供 AI 在执行技能时按需读取；所有诊断信息均来自工具返回值，不猜测服务端状态。

## 并发与限流（v1.5）
- 并发只重叠“限速等待 + 网络延迟”，请求起始速率仍由 `rate_limit_min/max` 决定；
  调大 `max_workers` / `concurrency` 不会让搜狗或微信放行更多请求。
- 怀疑并发问题时，把对应 `max_workers` 或工具参数 `concurrency` 设为 `1` 顺序复现；
  `get_skill_stats().concurrency` 回报当前生效的并发配置。
- 出现大量 `aborted: ...` 或 `blocked: true`：说明连续命中验证/限流页触发熔断
  （`fetch.abort_after_blocked`，默认 3，`0` 关闭）。降低并发、增大 `rate_limit_*`、
  配置代理后重试；被熔断跳过的文章在搜索入口保留标题与摘要。
- 同一 URL 并发请求只会真正抓取一次（单飞），后到者计入 `stats.cache_hits`；
  缓存命中不再等待限速器。
- 并发是线程级的：不要让多个进程同时写同一个 `data/` 目录（缓存与历史没有跨进程锁）。
- 完整说明见仓库根目录 `docs/concurrency.md`（中英双语）。

## 搜狗验证页 / HTTP 403 / 429
- 命中验证页或重试后仍 403/429 时，搜索结果会带 `blocked: true` 与提示，而不是"0 条结果"。
- 处理顺序：降低 `config.sogou` 的请求频率 → 配置 `sogou.proxy` → 稍后重试。
- `config.sogou.raise_on_block` 设为 `true` 可改成直接抛错，便于自动化流程失败快退。

## 全文抓取失败
- `fetch_wechat_article` 的 `failed` 列出失败链接；`skipped_non_wechat` 列出被丢弃的非微信链接。
- 404 与签名错误是永久失败，不会重试；429/5xx/超时/连接错误按 2 的幂退避并遵守 `Retry-After`。
- 重试次数可在 `stats.retries`、`get_skill_stats().network.fetcher_stats` 与搜索结果的
  `retried_requests` 中看到；全部尝试失败也计数。
- 历史文章可能已删除或限制访问，此时保留搜索阶段的标题/摘要/公众号，不覆盖为空。

## 跳转链接与正文边界
- 搜狗 `/link?url=` 是 JS 拼接跳转，不是 HTTP 重定向；抓取器复用搜索会话做二次请求。
- 无 Cookie 的请求通常会被判为反爬，所以优先用 `search_wechat_articles` / `batch_scrape` 入口。

## 中文 Windows 的 stdio 编码
- 标题里的 emoji 在默认 ANSI 代码页下会让 MCP 循环崩溃；服务端启动即把 stdin/stdout 锁成 UTF-8。
- `get_skill_stats().stdio_encoding` 回报实际编码，用于确认通道已锁定。

## 导出与凭证
- `export_to_obsidian` 的 `folder` 必须是 vault 内相对路径；`..` 与绝对路径会被拒绝。
- ZIP/图片默认写系统临时目录；需要指定时用 `WECHAT_SCRAPER_EXPORT_DIR`。
- IMA/Dify 密钥优先读 `WECHAT_SCRAPER_IMA_API_KEY` / `WECHAT_SCRAPER_DIFY_API_KEY`；
  未配置时本地降级为 Markdown/Text，不会拼出 `Bearer None`。`get_skill_stats` 只回报
  是否配置与来源，不回显密钥。

## 本地索引与离线导出（v1.7）
- 索引库是 SQLite 二进制，默认落系统临时目录（不进技能包）；用 `WECHAT_SCRAPER_INDEX_PATH`
  固定位置，或 `WECHAT_SCRAPER_DATA_DIR` 一并迁移缓存/历史/订阅/索引。
- 检索结果里 `total` 是本次返回条数，`matched_total` 是满足条件的总命中数；分页用 `offset`，
  排序用 `sort_by`（relevance/date_desc/date_asc/title）。`get_index_status().facets` 可看
  公众号/年份分布与全文覆盖（full_text_count / title_only_count）。
- 搜索不到刚采集的文章：确认 `index_articles` 已执行，或 `batch_scrape` 传了 `auto_index=true`、
  `check_subscriptions` 传了 `index_new=true`；重复索引同一链接会刷新标题与正文，不会重复入库。
- 想从索引直接导出：用 `export_indexed_articles`（RAG/EPUB/Markdown/ZIP/CSV）；仅导出元数据
  台账或订阅源用 `export_articles_catalog`（CSV 带 UTF-8 BOM + RSS 2.0）。
- 清理索引条目先用 `delete_indexed_articles(dry_run=true)` 预览命中，再去掉 `dry_run` 删除；
  它不影响抓取缓存与爬取历史，重建索引可 `clear_article_index` 后重新 `index_articles`。

## 上传被拒
- 执行 `python clean.py --check` 查看违规项，`python clean.py` 清理，`python clean.py --zip` 打包。
- `data/scrape_history.json` 是用户数据，默认不清、也不进上传包；`--all` 才会删除。
