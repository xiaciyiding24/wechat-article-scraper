# wechat-article-scraper v1.7.0 · 微信公众号图文爬取、本地检索与知识库导出

<a id="top"></a>

> **中文** · 公众号文章采集：搜狗发现 + 全文抓取，多线程并发 + 线程安全限速；采集之后可本地全文检索（FTS5）、导出 RAG 语料包与 EPUB 电子书、按订阅一键查新；导出 Markdown / Text / HTML / JSON，支持去重、增量与 IMA / Dify / Obsidian 同步
>
> **English** · WeChat article scraper: Sogou discovery plus full-text fetch, multi-threaded with a thread-safe rate limiter; then search everything locally (FTS5), export RAG-ready JSONL chunks or an EPUB e-book, and check topic subscriptions for new articles. Exports Markdown / Text / HTML / JSON, with dedupe, incremental runs and IMA / Dify / Obsidian sync

**中文** · [⚡ 30 秒上手](#quickstart) · [English ↓](#english) · [下载 ZIP](https://github.com/xiaciyiding24/wechat-article-scraper/releases/latest/download/wechat-article-scraper.zip)

<a id="quickstart"></a>
## ⚡ 30 秒上手 · 30-second quickstart

**让 Agent 自己装（推荐）**：把仓库链接发给支持 `SKILL.md` 的 Agent（Claude Code / Codex / WorkBuddy 等），然后直接说：

> 帮我安装这个 Skill：https://github.com/xiaciyiding24/wechat-article-scraper 。请先读 SKILL.md 并安装依赖，然后用 `search_wechat_articles` 搜索「人民日报」公众号最近 7 天的文章，取全文并导出 Markdown，同时告诉我有没有被限流。

**Install with your agent** — send the repo URL to a `SKILL.md`-compatible agent and say:

> Install this skill: https://github.com/xiaciyiding24/wechat-article-scraper . Read SKILL.md and install its dependencies. Then use `search_wechat_articles` to find articles from 人民日报 (People's Daily) published in the last 7 days, fetch their full text, export them as Markdown, and tell me whether the search was blocked.

[![Download ZIP](https://img.shields.io/badge/Download_ZIP-2ea44f?style=for-the-badge&logo=github&logoColor=white)](https://github.com/xiaciyiding24/wechat-article-scraper/releases/latest/download/wechat-article-scraper.zip) [![All_32_Skills](https://img.shields.io/badge/All_32_Skills-0969da?style=for-the-badge&logo=github&logoColor=white)](https://github.com/xiaciyiding24/xiaciyiding24)

⭐ [喜欢就点个 Star / Star this repo](https://github.com/xiaciyiding24/wechat-article-scraper/stargazers) — 你的 Star 会帮助更多人发现这个 Skill。/ Your star helps more people discover it.

**手动安装**：下载仓库或 Release ZIP 后，在仓库根目录执行：

```bash
git clone https://github.com/xiaciyiding24/wechat-article-scraper.git
cd wechat-article-scraper
python -m pip install -r requirements.txt

# 第一件事：搜「人民日报」的 AI 文章；被搜狗限流时 blocked 为 True
python -c "from scrapers.sogou_search import SogouWeChatSearcher; s=SogouWeChatSearcher(); a=s.search_account_articles('人民日报', keyword='AI'); print('blocked:', s.blocked, '| articles:', len(a))"
```

**环境 / Requires**：Python 3 · 运行时只依赖 `requests>=2.28.0`（见 `requirements.txt`；`pytest>=7.0.0` 仅测试用）· HTML 解析 / 去重 / 摘要 / Markdown 导出只用标准库 · 搜索与全文抓取需联网访问 `weixin.sogou.com` 与 `mp.weixin.qq.com` · IMA / Dify 凭证建议只放环境变量。

**完整说明 / Docs ↓** [English](#english) · [核心能力](#features) · [快速上手](#commands) · [配置](#config) · [边界](#limits) · [回到顶部 / Top ↑](#top)

---

<a id="features"></a>
## 核心能力

- **三种采集方式**：搜狗微信搜索发现（按公众号名称 / 关键词 / 日期范围组合检索）、URL 直接抓取（单个 / 批量 / 文本提取）、`batch_scrape` 批量一体化。
- **本地全文检索（v1.6，v1.7 增强）**：`index_articles` 把采集结果（或爬取历史标题）写入 SQLite FTS5 索引，中文按 bigram 分词、纯离线；`search_indexed_articles` 用 BM25 排序（标题命中加权）返回命中片段，支持按公众号与日期过滤、分页 `offset`、排序 `sort_by`、真实命中总数 `matched_total` 与公众号/年份分面；upsert 同步刷新元数据与正文；索引库默认写系统临时目录，`WECHAT_SCRAPER_INDEX_PATH` 可固定位置。
- **索引直出闭环与台账（v1.7）**：`export_indexed_articles` 按检索词从索引重建全文，一键离线导出 RAG / EPUB / Markdown / ZIP / CSV；`export_articles_catalog` 生成带 UTF-8 BOM 的 Excel 台账 CSV（防公式注入）与 RSS 2.0 订阅源（可从 articles、索引或爬取历史取材）；`delete_indexed_articles` 支持按链接/公众号/日期精准删除并 `dry_run` 预览；`batch_scrape.auto_index` / `check_subscriptions.index_new` 可自动入库。
- **RAG 语料包（v1.6）**：`export_rag_corpus` 按段落边界分块（默认 600 字，长段按句切分带重叠），输出 JSONL——每行一个语料块，带标题 / 公众号 / 链接 / 日期 / 块序号元数据，可直接导入 Dify Dataset 或本地向量库。
- **EPUB 电子书（v1.6）**：`export_articles_epub` 纯标准库把选中文章打包成带目录、样式与标题页的 EPUB（EPUB 3，兼容 EPUB 2 阅读器）；正文先转义再转 XHTML，恶意脚本不会进入电子书。
- **主题订阅查新（v1.6）**：`manage_subscriptions` 保存「公众号 + 关键词 + 回看天数」组合；`check_subscriptions` 一键检查全部订阅，对照爬取历史只报没见过的新文章，可选自动取全文并记账。
- **多线程并发爬取（v1.5）**：全文抓取默认 4 线程、搜狗翻页默认 2 线程、图片下载默认 4 线程，结果保序、单条异常不影响整批；线程安全限速器用“锁内预留槽位 + 锁外睡眠”保证并发下请求起始间隔仍服从 `rate_limit_*`（并发只重叠网络延迟与限速等待，不提高请求速率）；每线程独立 `requests.Session` 并共享 Cookie Jar；同一 URL 单飞只抓一次；连续命中验证页达到阈值自动熔断剩余任务；缓存原子写、命中不再等限速。详见 [docs/concurrency.md](docs/concurrency.md)。
- **全文解析**：标题、作者 / 公众号、发布日期、摘要、正文与图片；搜狗 `/link?url=` 是 JS 拼接的跳转页，抓取时会还原真实链接并复用搜索会话完成两跳请求。
- **四种输出格式**：Markdown / Text / HTML / JSON，可 ZIP 打包；另有纯文本 Markdown 目录（`.md` + `index.csv` + 摘要）。ZIP 里的本地 HTML 先转义正文再生成，避免抓到的脚本在本地浏览器执行。
- **三大知识库同步**：IMA / Dify Dataset / Obsidian Vault。未配置 IMA / Dify 的 API Key 时自动回退为本地文件导出；Obsidian 的 `folder` 被限制在 vault 内。
- **智能去重**：规范链接 + 内容哈希 + 标题相似度，并给出重复原因。
- **过滤与排序**：日期范围、关键词过滤、相关性排序；`sort_by` 支持 `date_desc` / `date_asc` / `title` / `words` / `account` / `relevance`。
- **增量采集**：`data/scrape_history.json` 记录爬取历史；`filter_new_articles` 只保留未见过的文章。链接规范化后，带 `chksm` / `from` / `scene` 等跟踪参数的同一篇文章只记一条。
- **离线分析**：抽取式摘要、高频关键词与批量统计；纯标准库，无需 API Key、不联网。
- **图片本地化**：批量下载文章配图并改写 Markdown 链接；正文已内嵌的图片不会在文末重复追加。
- **网络层**：自动限速（线程安全，并发下仍按槽位排队）+ 搜索 / 全文抓取缓存（TTL、条数上限、失败不缓存、按跳转链接与稳定链接双键保存、原子写入）+ 只对 429/5xx/超时等瞬时故障按 2 的幂退避重试（遵守 `Retry-After`，重试同样排限速槽位）+ 验证页与 403/429 限流显式回报 `blocked` + 连续限流熔断。
- **MCP Server**：32 个工具，stdio JSON-RPC 2.0，帧通道固定 UTF-8（中文 Windows 的 ANSI 代码页不再被标题里的 emoji 崩掉）。

### 32 个 MCP 工具

- **搜索与发现**：`search_wechat_articles`、`search_wechat_accounts`、`extract_wechat_urls`
- **全文获取**：`fetch_wechat_article`、`scrape_from_file`、`parse_wechat_html`
- **处理与分析**：`filter_articles`、`deduplicate_articles`、`summarize_articles`、`download_article_images`、`filter_new_articles`、`get_scrape_history`
- **本地检索（v1.6）**：`index_articles`、`search_indexed_articles`、`get_index_status`、`clear_article_index`
- **导出**：`export_articles_zip`、`export_articles_markdown`、`export_rag_corpus`、`export_articles_epub`、`export_to_ima`、`export_to_dify`、`export_to_obsidian`
- **订阅（v1.6）**：`manage_subscriptions`、`check_subscriptions`
- **索引直出与台账（v1.7）**：`export_indexed_articles`、`export_articles_catalog`、`delete_indexed_articles`
- **批量与运维**：`batch_scrape`、`get_cache_status`、`clear_article_cache`、`get_skill_stats`

## 安装与 MCP 接入

```bash
python mcp_server.py   # 在仓库根目录启动 MCP stdio 服务（32 个工具）
```

服务在 stdin / stdout 上读写按行分隔的 JSON-RPC 2.0 帧，启动时把帧通道锁为 UTF-8。把 MCP 客户端指向本仓库的 `mcp_server.py` 即可，无需额外启动参数。客户端配置示例（路径换成本机绝对路径）：

```json
{
  "mcpServers": {
    "wechat-article-scraper": {
      "command": "python",
      "args": ["/absolute/path/to/wechat-article-scraper/mcp_server.py"]
    }
  }
}
```

<a id="commands"></a>
## 快速上手

在仓库根目录的 Python 会话或脚本里：

```python
from scrapers.sogou_search import SogouWeChatSearcher
from scrapers.article_fetcher import ArticleFetcher
from core.state_store import StateStore
from core.summarizer import build_digest
from exporters.markdown_exporter import MarkdownExporter

# 1) 搜索（命中搜狗验证页时 blocked 为 True，而不是静默返回空）
searcher = SogouWeChatSearcher()
articles = searcher.search_account_articles("人民日报", keyword="AI")
if searcher.blocked:
    print("被限流：请降速或配置代理")

# 2) 获取全文（搜狗 /link?url= 跳转链接同样支持；默认 4 线程并发、保序、连续 3 篇验证页熔断）
fetcher = ArticleFetcher(max_workers=4, abort_after_blocked=3)
articles = fetcher.enrich_articles(articles)
# 单次调用可覆盖线程数：max_workers=1 为顺序抓取（排障用）
# articles = fetcher.enrich_articles(articles, max_workers=1)

# 3) 增量：只保留历史里没出现过的文章，然后记账
state = StateStore()
new_articles, known = state.filter_new(articles)
state.record(new_articles)

# 4) 离线摘要 + Markdown 导出
print(build_digest(new_articles)["digest_markdown"])
MarkdownExporter().export(new_articles, folder="rmrb_ai")
```

常用入口：

```bash
python mcp_server.py                         # 启动 MCP stdio 服务
python run_tests.py                          # 测试入口
python scripts/check_workbuddy.py --strict   # 发布前合规自检
python clean.py --check                      # 只报告运行期残留
```

<a id="config"></a>
## 配置

`config.json` 是随仓库提供的全局配置。常用项（括号内为默认值）：

| 字段 | 作用 |
|---|---|
| `sogou.rate_limit_min` / `sogou.rate_limit_max` | 搜狗搜索请求间隔（3 / 8 秒） |
| `sogou.max_workers` | 搜狗并发翻页线程数（2；`1` = 顺序翻页） |
| `sogou.timeout` / `fetch.timeout` | 单次请求超时（15 / 20 秒） |
| `sogou.proxy` / `fetch.proxy` | 可选 HTTP 代理（`null`） |
| `sogou.raise_on_block` | 验证页默认回 `blocked: true`；设为 `true` 直接抛错（`false`） |
| `net.retry_max_attempts` | 瞬时故障重试次数（3） |
| `net.retry_backoff` / `net.retry_max_wait` / `net.retry_jitter` | 2 的幂退避（2.0）/ 单次最多等 60 秒 / 抖动（0.5） |
| `fetch.rate_limit_min` / `fetch.rate_limit_max` | 文章全文获取间隔（2 / 5 秒） |
| `fetch.max_workers` | 全文抓取并发线程数（4；`1` = 顺序抓取） |
| `fetch.abort_after_blocked` | 连续命中验证/限流页达到该次数后熔断剩余任务（3；`0` = 不熔断） |
| `fetch.max_auto_fetch` | 搜索后自动取全文篇数（20；0 = 不限） |
| `fetch.cache_max_age_days` | 缓存过期天数（`null` = 永不过期） |
| `fetch.cache_max_entries` | 缓存条数上限（500；0 = 不限），超出后按修改时间清理最旧条目 |
| `image.max_workers` | 图片下载并发线程数（4；`1` = 顺序下载） |
| `export.default_output_dir` | 导出目录（`null` = 系统临时目录） |
| `obsidian.vault_path` | Obsidian vault 路径（`null`） |
| `ima.api_key` / `dify.api_key` | 知识库 API Key（`null`，建议改用环境变量） |

其他：`sogou.max_pages` 默认 5，`fetch.save_raw_html` 默认 `false`，`export.default_format` 默认 `zip`，`export.default_formats` 默认 `["markdown", "text", "json"]`，`ima.base_url` / `dify.base_url` 可改服务地址。MCP 工具的 `search_wechat_articles` / `fetch_wechat_article` / `scrape_from_file` / `batch_scrape` / `download_article_images` 另支持单次调用参数 `concurrency`（`1` = 顺序，留空用配置值）。

**环境变量（优先级更高）**

| 变量 | 作用 |
|---|---|
| `WECHAT_SCRAPER_EXPORT_DIR` | 导出目录 |
| `WECHAT_SCRAPER_DATA_DIR` | 缓存 / 历史 / 订阅 / 索引目录（否则用 `data/` 与系统临时目录） |
| `WECHAT_SCRAPER_INDEX_PATH` | 固定 SQLite 全文索引库文件路径（否则跟随数据目录或系统临时目录） |
| `WECHAT_SCRAPER_IMA_API_KEY` | IMA 知识库 API Key |
| `WECHAT_SCRAPER_DIFY_API_KEY` | Dify Dataset API Key |

未配置 IMA / Dify 的 Key 时，会自动回退为本地文件导出，不会拼出 `Bearer None`；`get_skill_stats` 只回报「是否已配置 + 来源」，绝不回显密钥。**不要把真实密钥写进会随技能包分发的 `config.json`。**

## 输出

- **ZIP**：`export_articles_zip` 把 `markdown` / `text` / `html` / `json` 中选取的格式打包为 ZIP。
- **Markdown 目录**：`export_articles_markdown`（默认按公众号分子目录）写出每篇一个 `.md`、`index.csv` 与批次 `摘要.md`，全为文本，适合 review 和上传。
- **知识库**：`export_to_ima`（`kb_id`）、`export_to_dify`（`dataset_id`）、`export_to_obsidian`（`vault_path` / `folder` / `group_by_account`）；另有 `templates/obsidian_note.md` 与 `templates/digest_report.md` 模板。
- **摘要**：`build_digest` 返回 `stats`、`keywords`、逐篇 `articles` 与 `digest_markdown`。
- **图片**：`download_article_images`（`output_dir` / `max_images` / `max_articles`）下载配图并改写 Markdown 链接。
- **默认位置**：导出走 `WECHAT_SCRAPER_EXPORT_DIR` > `export.default_output_dir` > 系统临时目录；缓存和历史走 `WECHAT_SCRAPER_DATA_DIR` > `data/`。ZIP 与图片等二进制默认不落技能包。

<a id="limits"></a>
## 边界与注意事项

- **不是微信官方 API**：文章发现依赖搜狗微信搜索，可能遇到验证码 / 验证页或 403 / 429。此时工具回报 `blocked: true` 和降速 / 配代理提示，并附带重试计数，不会把它当作 0 条结果。`config.sogou.raise_on_block: true` 可改为直接抛错。本工具不包含登录微信或绕过验证码的流程。
- **只重试瞬时故障**：429 / 5xx / 超时 / 连接错误按 2 的幂退避重试并遵守 `Retry-After`；404 与签名错误是永久失败，不重试。重试次数记进 `stats.retries`，且每次重试都会重新排限速槽位。
- **并发不提高请求速率**：多线程只把“等限速槽位”和“网络往返”重叠，并去掉了旧版搜狗翻页之间重复的 `sleep(2~5s)`；请求起始间隔仍由 `rate_limit_min/max` 决定。调大 `max_workers` / `concurrency` 不会让搜狗或微信放行更多请求，遇到 `blocked: true` 应优先降并发、降速或配置代理。
- **并发异常处理**：单条 URL 失败只生成带 `error` 的结果，不取消同批其它任务，结果保持输入顺序；同一 URL 并发请求只真正抓取一次（单飞，后到者计 `cache_hits`）；连续命中验证/限流页达到 `fetch.abort_after_blocked` 后熔断，未开始的任务返回 `aborted: ...`（搜索入口保留标题与摘要）；线程池无法创建时自动回退为顺序执行。
- **线程安全**：工作线程各自持有 `requests.Session` 克隆并共享 Cookie Jar（搜狗 `/link` 跳转需要搜索页 Cookie）；统计计数加锁更新；缓存原子写入（Windows 读占用时短暂重试），命中直接返回缓存副本且不再等待限速器；缓存清理按保存次数节流。并发是线程级的，不要让多个进程同时写同一个 `data/` 目录。
- **排障**：怀疑并发问题时把对应 `max_workers` 或工具参数 `concurrency` 设为 `1` 复现；`get_skill_stats().concurrency` 回报当前生效的并发配置。详见 [docs/concurrency.md](docs/concurrency.md)。
- **搜狗跳转是 JS 重定向**：`weixin.sogou.com/link?url=` 不是 HTTP 跳转，而是 JS 拼出真实链接再 `location.replace`。抓取会解析并二次请求，且复用搜索会话（无 Cookie 的请求会被搜狗当作反爬目标）；`fetch_wechat_article` / `scrape_from_file` 可直接接收这类链接。
- **自动取全文有上限**：搜索后默认只给前 20 篇取全文（`fetch.max_auto_fetch` / `fetch_limit`，0 = 不限）；超出部分保留标题 + 摘要并回 `fetch_capped`。`batch_scrape.max_articles` 只限制取全文的篇数，不丢弃其余搜索结果。
- **全文可能缺失**：已删除 / 限制访问的历史文章拿不到正文时，保留搜索阶段的标题、摘要、公众号，不会被空结果覆盖。
- **摘要为离线抽取式**：基于词频的句子抽取 + 关键词统计，不是语义改写摘要，也不需要 API Key。
- **去重是启发式**：规范链接 + 内容哈希 + 标题相似度，对近似标题可能误判或漏掉改写重复。
- **导出路径安全**：Obsidian 的 `folder` 必须是 vault 内的相对子目录，含 `..` 或绝对路径会被拒绝并回 `error`。ZIP 里的本地 HTML 先转义正文再生成。
- **缓存与历史**：缓存同时按搜狗跳转链接与解析出的稳定 `mp.weixin` 链接保存；失败页面不写入，也不会被当作命中读出。`get_cache_status` 可看条数与体积。`data/scrape_history.json` 是爬取历史（不是构建产物），默认不清理、不打包；只有 `python clean.py --all` 才连同它一起删除。
- **内容合规**：仅处理公开可访问的文章；请遵守目标站点条款与著作权，勿用于绕过访问控制或侵权转载。

## 测试与维护

```bash
python run_tests.py                         # 发布记录 571 项，含真实子进程 stdio 协议测试与文档对账闸
python scripts/check_workbuddy.py --strict  # frontmatter / 目录 / 版本 / 工具 / 测试 / 凭证 / 卫生
python scripts/check_workbuddy.py --json    # 机读报告
python clean.py --check                     # 只报告运行期残留，干净则退出码 0
python clean.py --zip                       # 清理后在技能包外打包并重开归档自检
```

v1.7.0 发布记录为 571 项，含真实子进程 stdio 协议测试、文档对账闸、并发回归与 v1.6 检索 / RAG / EPUB / 订阅回归（`tests/test_v160_features.py` 80 项）及 v1.7 索引增强 / 离线导出闭环 / CSV / RSS / 上传卫生回归（`tests/test_v170_features.py` 53 项）；请以你本地 `python run_tests.py` 的实测结果为准。`tests/conftest.py` 会把缓存 / 历史 / 导出 / 索引目录重定向到临时目录。`clean.py --zip` 会把归档写到技能目录同级位置，并跳过 `.pyc` / `__pycache__` / `data/cache` 与 `data/scrape_history.json`。规范对照见 [references/workbuddy-compliance.md](references/workbuddy-compliance.md)，排障见 [references/troubleshooting.md](references/troubleshooting.md)，并发说明见 [docs/concurrency.md](docs/concurrency.md)。

## 版本记录

- **v1.7.0** — 索引增强与离线闭环（工具 29→32）：修复 FTS5 upsert 元数据不同步；发布日期规范化；检索新增 `offset` 分页、`sort_by` 排序、真实命中总数 `matched_total`、`has_more` 与公众号/年份分面；新增 `export_indexed_articles`（从索引重建全文直出 RAG/EPUB/Markdown/ZIP/CSV）、`export_articles_catalog`（Excel 友好 CSV 台账 + RSS 2.0 订阅源）、`delete_indexed_articles`（`dry_run` 精准删除）；`batch_scrape.auto_index` 与 `check_subscriptions.index_new` 自动入库；新增 `tests/test_v170_features.py` 53 项回归，测试 518→571；移除 `assets/cover.png`、`.gitignore` 与 `LICENSE`，收紧二进制及无扩展名元数据黑名单，杜绝上传被拒。
- **v1.6.0** — 采集之后的检索与消费层（工具 21→29）：**本地全文索引** `core/search_index.py`（SQLite FTS5 + 中文 bigram 分词，BM25 排序标题加权、命中片段、公众号 / 日期过滤，索引库默认落临时目录、`WECHAT_SCRAPER_INDEX_PATH` 可固定）；**RAG 语料包** `export_rag_corpus`（段落边界分块 JSONL 含元数据，长段按句切分带重叠，参数在 `config.rag`）；**EPUB 电子书** `export_articles_epub`（纯标准库，EPUB 3 + EPUB 2 兼容 toc.ncx，目录 / 样式 / 标题页齐全，正文先转义保证 XML 良构）；**主题订阅查新** `manage_subscriptions` / `check_subscriptions`（公众号+关键词+回看天数组合，对照爬取历史只报新文章，可选取全文与记账，验证页中断保留已完成部分）；`get_skill_stats` 新增 index / subscriptions 段；新增 `tests/test_v160_features.py` 80 项回归，测试 438→518。
- **v1.5.0** — 多线程并发爬取：全文抓取 / 搜狗翻页 / 图片下载改为有界线程池并发（默认 4 / 2 / 4，结果保序、单条异常隔离）；`RateLimiter` 重写为线程安全的槽位预留（单调时钟、锁外睡眠、支持停止事件），重试同样排限速槽位；每线程独立 `requests.Session` 并共享 Cookie Jar；同 URL 单飞；连续验证页熔断（`fetch.abort_after_blocked`）；缓存原子写、命中不等限速、清理节流；统计计数加锁；去掉搜狗翻页与限速器重复的 `sleep(2~5s)`；MCP 工具新增 `concurrency` 参数、`get_skill_stats` 新增 `concurrency` 段；新增 `tests/test_v150_concurrency.py` 60 项回归，测试 378→438；新增中英双语并发说明 `docs/concurrency.md`。
- **v1.4.0** — 批量爬取不再吞文章（`max_articles` 只限制取全文篇数，其余保留并回 `fetch_capped`）；搜狗跳转链接可直接取全文；导出不重复追加已内嵌图片；搜索支持 `days` 与 `sort_by`；缓存条数上限（默认 500）；MCP 协议版本协商、缺 `requests` 时降级；`download_article_images` schema 补上 `max_articles`。测试 345→378。
- **v1.3.0** — WorkBuddy 规范对齐：frontmatter 补齐，新增 `references/`、`templates/`、`scripts/` 与合规自检入口。
- **v1.2.0** — 重试接进请求层；`blocked` 显式回报；自动取全文上限；MCP 帧通道锁 UTF-8；Obsidian 路径越界防护；凭证环境变量优先。
- **v1.1.0** — MCP 工具扩到 21 个：爬取历史、去重原因、离线摘要、图片本地化、纯文本导出、缓存 / 历史管理、环境自检。
- **v1.0.0** — 首次发布：三种爬取模式、四种格式、三大知识库、去重过滤、批量一体化。

<a id="english"></a>
## English

WeChat Article Scraper is a `SKILL.md`-based skill and Python toolkit for turning WeChat Official Account (公众号) articles into clean, local, searchable archives. It combines Sogou WeChat search discovery with full-text fetching, filtering and de-duplication, offline digest generation, export and knowledge-base sync. Since v1.5 the network layer is multi-threaded with a thread-safe rate limiter, single-flight URL fetching and a captcha circuit breaker. Since v1.6 collected articles become a locally searchable FTS5 index, a RAG-ready JSONL corpus, an EPUB e-book, and topic subscriptions that report only unseen articles on each check. Everything is available to an agent through 32 MCP tools over stdio.

### Who it is for

- **Researchers and content teams** who follow an account and want its articles as readable files instead of scrollback.
- **Personal knowledge-base users** who archive articles into an Obsidian vault or push selected material into IMA or Dify.
- **Automation builders** who need a repeatable pipeline: account name + keyword + date range in; Markdown/ZIP + digest out.
- **AI agents** running in a `SKILL.md`-compatible runtime (Claude Code, Codex, WorkBuddy and similar). Point an MCP stdio client at `python mcp_server.py` to call the tools directly.

### What it does

- **Discovery and fetching.** Sogou WeChat search finds articles by account name, keyword and date range. Direct `mp.weixin.qq.com` links work too, including Sogou `/link?url=` pages, which are resolved through their JavaScript redirect with the search session reused. `batch_scrape` chains search → de-duplication → full-text fetch → export.
- **Concurrent crawling (v1.5).** Full-text fetches run on a bounded pool (4 workers by default), Sogou pages in chunks of 2, image downloads on 4 workers. Results keep input order and one failing item never cancels the batch. The thread-safe rate limiter reserves send slots under a lock and sleeps outside it, so request starts still obey `rate_limit_*` — concurrency overlaps latency and rate-limit waits instead of raising request rate. Each thread owns a cloned `requests.Session` sharing the cookie jar; the same URL is fetched once under concurrency (single-flight); after `fetch.abort_after_blocked` consecutive captcha pages the remaining items are aborted; cache writes are atomic and cache hits no longer wait for the limiter. See [docs/concurrency.md](docs/concurrency.md).
- **Parsing and export.** Articles become structured records (title, author/account, publish date, summary, body, images). Supported formats are Markdown, Text, HTML and JSON — packed into a ZIP, or as a text-only Markdown folder with `index.csv` and a digest. Images can be localised and their Markdown links rewritten.
- **Local search and reuse (v1.6, enhanced in v1.7).** `index_articles` writes articles (or history titles) into a SQLite FTS5 index with Chinese bigram tokenization — fully offline; `search_indexed_articles` answers with BM25-ranked hits (title matches weighted higher), match snippets, account/date filters, `offset` pagination, `sort_by` ordering, true `matched_total` and account/year facets; upserts now refresh metadata and body text. `export_indexed_articles` rebuilds full articles from the index and exports RAG/EPUB/Markdown/ZIP/CSV in one offline call. `export_articles_catalog` produces an Excel-friendly CSV ledger (UTF-8 BOM, formula-injection safe) and an RSS 2.0 feed; `delete_indexed_articles` prunes entries selectively with `dry_run` preview. `batch_scrape.auto_index` and `check_subscriptions.index_new` index new articles automatically. `export_rag_corpus` chunks articles at paragraph boundaries into JSONL passages with full metadata for Dify datasets or local vector stores. `export_articles_epub` packs selected articles into a navigable EPUB 3 book (EPUB 2 readers included) using only the standard library. `manage_subscriptions` saves account+keyword+lookback recipes and `check_subscriptions` reports only articles the history has never seen.
- **Knowledge bases.** One-call export to IMA, Dify Dataset or an Obsidian vault. IMA and Dify keys are read from environment variables first; without keys those exporters fall back to local files. Obsidian `folder` values are constrained to the vault.
- **Filtering and de-duplication.** Date-range and keyword filters, relevance ranking, and explicit `sort_by` values: `date_desc`, `date_asc`, `title`, `words`, `account`, `relevance`. De-duplication combines canonical URLs, content hashes and title similarity, and reports a reason for every duplicate.
- **Incremental collection.** A local history journal keyed by normalised links lets `filter_new_articles` / `incremental` keep only unseen articles; tracking parameters such as `chksm`, `from` and `scene` do not create duplicates.
- **Offline analysis.** Extractive summaries, top keywords and batch statistics use the standard library only — no API key or network.
- **Network hygiene.** Searches and fetches are rate-limited by a thread-safe limiter. Only transient errors (429/5xx/timeouts/connection errors) are retried, with exponential backoff and `Retry-After`; 404 and signature errors fail fast, and retries reserve a fresh rate-limit slot. Responses are cached with a TTL and a default 500-entry cap, written atomically. Verification pages and persistent 403/429 responses set `blocked: true` instead of masquerading as zero results; search-time full-text fetches are capped at 20 by default and report `fetch_capped`. A circuit breaker stops the batch after repeated captcha pages.

### Quick start

```bash
git clone https://github.com/xiaciyiding24/wechat-article-scraper.git
cd wechat-article-scraper
python -m pip install -r requirements.txt
python -c "from scrapers.sogou_search import SogouWeChatSearcher as S; s=S(); a=s.search_account_articles('人民日报', keyword='AI'); print('blocked:', s.blocked, '| articles:', len(a))"
python mcp_server.py   # stdio JSON-RPC 2.0 server, 32 tools
```

`requests>=2.28.0` is the only runtime dependency (`pytest>=7.0.0` is for tests). Offline parsing, de-duplication, summarisation and Markdown export use the standard library. See the Chinese [quick start](#commands) for a complete Python example: search, full-text fetch, incremental filter, digest and Markdown export.

### Configuration and boundaries

`config.json` holds the rate-limit intervals (search 3–8 s by default, fetch 2–5 s), timeouts (15 s / 20 s), proxies, retry policy (3 attempts, exponential backoff, max wait 60 s, jitter), concurrency (`sogou.max_workers` 2, `fetch.max_workers` 4, `fetch.abort_after_blocked` 3, `image.max_workers` 4), the auto-fetch cap (20), cache TTL and entry count (default 500), and export defaults. Environment variables override it:

- `WECHAT_SCRAPER_EXPORT_DIR` — export directory (defaults to `export.default_output_dir`, then the system temp directory)
- `WECHAT_SCRAPER_DATA_DIR` — cache and history directory (defaults to `data/`)
- `WECHAT_SCRAPER_IMA_API_KEY`, `WECHAT_SCRAPER_DIFY_API_KEY` — knowledge-base keys; prefer these over `config.json`, which ships with the package

`get_skill_stats` reports whether a credential is configured and where it came from, never the secret itself. Do not commit real keys. Exports and binaries default to the system temp directory, not the skill folder. MCP tools `search_wechat_articles`, `fetch_wechat_article`, `scrape_from_file`, `batch_scrape` and `download_article_images` accept an optional `concurrency` override (`1` = sequential); `get_skill_stats().concurrency` reports the effective values.

### Limitations

- **Not an official WeChat API.** Discovery depends on Sogou WeChat search. Verification pages, captchas and rate limits can interrupt it; the result marks `blocked: true` with retry counts and suggests lowering the rate or using a proxy. There is no WeChat login or captcha-bypass flow.
- **Concurrency does not raise the request rate.** Starts are still paced by `rate_limit_min/max`; threads only overlap rate-limit waits with network latency and remove the old duplicate `sleep(2–5 s)` between Sogou pages. Raising `max_workers` / `concurrency` will not make Sogou or WeChat accept more requests — on `blocked: true` lower concurrency, raise the intervals or configure a proxy instead.
- **Concurrency failure handling.** A failed URL becomes an error record for that item only; results stay ordered. Concurrent requests for the same URL share one fetch (followers count as `cache_hits`). After `abort_after_blocked` consecutive captcha pages the remaining items return `aborted: ...` (search entry points keep title and summary). If the thread pool cannot start, items run sequentially. Concurrency is thread-level: do not point several processes at the same `data/` directory.
- **Fetch caps are deliberate.** After a search only the first 20 articles are fetched in full by default (`fetch_limit`; `0` = unlimited). The rest keep title and summary and are counted in `fetch_capped`; `batch_scrape.max_articles` caps full-text fetches without dropping search results.
- **Missing full text stays missing.** Deleted or restricted articles keep the title, summary and account metadata captured during search instead of being overwritten by an empty record.
- **Sogou links take two requests.** `/link?url=` is a JavaScript-built redirect: the fetcher resolves it and requests again, reusing the search session because cookieless requests can be flagged. Expect network latency plus the built-in 2–5 s fetch interval.
- **Summaries are extractive, not generative.** They are word-frequency sentence selections; keyword counts are frequency-based. De-duplication is heuristic and may merge near-identical titles or miss paraphrased duplicates.
- **Caches and history are local.** Cache entries are bounded (default 500, oldest pruned first); `get_cache_status` / `clear_article_cache` manage them. `data/scrape_history.json` is not uploaded by `clean.py --zip`; only `python clean.py --all` deletes it.
- **Release test counts are not a live guarantee.** v1.7.0 recorded 571 tests, including real subprocess stdio protocol tests, the concurrency suite, the v1.6 search / RAG / EPUB / subscription suites (`tests/test_v160_features.py`, 80 tests) and the v1.7 index / catalog / offline-loop / upload-hygiene suites (`tests/test_v170_features.py`, 53 tests). Run `python run_tests.py` in your own environment rather than assuming the suite is green.

---

## License / 许可

MIT License © 2026 xiaciyiding24 · 可自由使用、复制、修改、合并、发布、分发、再许可及销售，须保留版权与许可声明。许可类型见 `SKILL.md` frontmatter 的 `license: MIT`。

<p align="right"><sub><a href="#top">↑ 中文 / Back to top</a></sub></p>
