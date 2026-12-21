# WorkBuddy Skill 规范对照（v1.5.0）

> 摘自 WorkBuddy 开放文档 <https://open.workbuddy.cn/docs/skill> 的技能包要求，
> 并与本技能的实际目录一一对应。发布前运行 `python scripts/check_workbuddy.py --strict`。

## 1. 必须文件与目录
- `SKILL.md`：**必须**位于技能包根目录，使用 YAML frontmatter + Markdown 正文。
- `references/`：可选，存放 SKILL.md 引用的补充知识；本技能通过 `@references/xxx.md` 引用。
- `scripts/`：可选，存放 AI 通过 Bash 执行的可执行脚本；本技能放入合规自检入口。
- `templates/`：可选，存放可复用模板；本技能放入 Obsidian 笔记与摘要报告模板。

## 2. SKILL.md frontmatter 必填字段（8 项）
| 字段 | 本技能取值 | 规范含义 |
|------|-----------|---------|
| `name` | `wechat-article-scraper` | 技能标识 |
| `display_name` | 微信公众号图文爬取与知识库导出 | 市场中文展示名 |
| `display_name_en` | WeChat Article Scraper | 市场英文展示名 |
| `description` | 多行正文 + 触发词 | 用途和触发词 |
| `description_zh` | 简短中文介绍 | 详情页中文简介 |
| `description_en` | Brief English Introduction | 详情页英文简介 |
| `version` | `1.5.0` | 版本号（三段式） |
| `author` | `"Skill of Me"` | 合作方名称（`_meta.json.ownerId` 为本地发布标识） |

推荐但非必填：`allowed-tools`（逗号分隔的白名单）、`examples_zh`、`examples_en`
（详情页「试试这样用」）。本技能三项均已提供。

## 3. 子资源引用规则
- `SKILL.md` 正文中用 `@references/workbuddy-compliance.md`、`@references/troubleshooting.md`
  指向参考资料；用 `@templates/obsidian_note.md`、`@templates/digest_report.md` 指向模板。
- 引用路径必须真实存在；合规自检会逐条校验，失效引用会让闸门退出码 1。
- 脚本调用命令在 `SKILL.md` 中显式声明：`python scripts/check_workbuddy.py --strict`。

## 4. 版本链与交付卫生
- 版本链需一致：`SKILL.md` frontmatter、`_meta.json`、`config.json`、
  `mcp_server.py` 的 `SERVER_VERSION`、`README.md` 标题。
- 交付包禁止二进制：`__pycache__`、`.pyc`、`.zip`、`.db`、`.log` 等由 `clean.py` 拦截；
  `clean.py --zip` 会先把归档写到技能包之外，再重开归档自检。
- 运行时产物（缓存、历史、导出 ZIP/图片）默认落系统临时目录，不随包上传。

## 5. 规范未覆盖的部分
官方文档未规定 MCP 接入协议、文件大小/数量上限、二进制白名单或自检流程；
本技能的 MCP stdio（21 工具）、UTF-8 帧锁定、上传闸属于自身增强，不与规范冲突。
