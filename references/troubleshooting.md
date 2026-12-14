# 故障排查与边界（v1.4.0）

> 供 AI 在执行技能时按需读取；所有诊断信息均来自工具返回值，不猜测服务端状态。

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

## 上传被拒
- 执行 `python clean.py --check` 查看违规项，`python clean.py` 清理，`python clean.py --zip` 打包。
- `data/scrape_history.json` 是用户数据，默认不清、也不进上传包；`--all` 才会删除。
