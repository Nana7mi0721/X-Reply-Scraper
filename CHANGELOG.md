# 更新日志 / Changelog

本项目遵循 [Semantic Versioning](https://semver.org/) 规范记录重要变更。

## [0.1.0] - 2026-12-13

首个公开发布版本。

### Added

- **双引擎回复抓取（`app/scraper.py`）**：
  - 主引擎：首屏嗅探运行时 `queryId` / `features` / `fieldToggles` 与认证头，在浏览器页面上下文内通过同源 `fetch` 进行 GraphQL 游标翻页、多 `rankingMode`（`Relevance` / `Recency`）去重合并及子楼层 BFS 下钻。
  - 回退引擎：当页内主动请求受限或切换纯滚动模式时，自动采用真人节流滚动 + 点击展开按钮 + 被动响应拦截。
  - 支持 `safe` / `balanced` / `fast` 三档请求节奏预设，以及 `TimelineTerminateTimeline` 终止感知与完整子楼层智能剪枝。
- **GraphQL 解析与回复树重建（`app/parser.py`、`app/tree_builder.py`）**：
  - 兼容 `TweetDetail` 与 `ModeratedTimeline`、`TimelineAddEntries` / `TimelineAddToModule` / `TimelineReplaceEntry`、`TweetWithVisibilityResults` 拆包、`TweetTombstone` 跳过、`user.core` / `user.legacy` 双路径、`note_tweet` 长推文、`t.co` 短链还原、图片/最高码率 MP4 提取及单层引用推文。
  - 自动分离主帖上文（`ancestors`）、重建带深度的嵌套回复树（`root.replies`），并将缺失父节点的回复聚合为孤儿森林（`orphan_replies`），带环防御与稳定排序。
- **多格式导出与离线重建（`app/exporter.py`、`app/main.py`）**：
  - 自动落盘树状嵌套 JSON 与缩进式 Markdown（含最大缩进深度保护），并提供可选 Mermaid 树图导出能力。
  - 抓取过程实时将原始 GraphQL 响应保存至 `data/raw_captures/{task_id}/`，支持随时停止并导出已抓数据，或通过 `/api/tasks/{task_id}/rebuild` 离线重建。
- **本地 Web UI（`static/index.html`）**：
  - 极简双栏交互界面（支持浅色/深色主题、任务预设、深度与条数快捷设置、高级参数折叠、实时进度统计与日志流、交互式回复树搜索/折叠、Markdown 原文预览、历史成对管理与离线重建入口）。
  - 严格采用纯 DOM `textContent` 与协议白名单构造节点，避免推文内容触发 XSS；新增跨站 `Origin` 校验中间件与两步确认安全关闭服务接口。
- **Windows 桌面启动器与 Proactor 兼容（`launcher.pyw`、`app/pw_runtime.py`、`app/win_focus.py`）**：
  - 提供无命令行窗口的一键启动脚本（`启动 X Reply Scraper.bat` / `.vbs`）与图形控制面板，支持端口自动顺延、就绪后自动打开浏览器、代理可视化配置与创建桌面快捷方式。
  - 通过独立 `ProactorEventLoop` 线程隔离 Playwright 协程，兼容 `uvicorn --reload`；并在 Windows 上将新打开的登录浏览器窗口自动置前。
- **限流与鉴权管理（`app/auth.py`、`app/rate_limiter.py`）**：
  - 支持持久化本地 Profile 登录窗口（含失效检测与强制重登）以及 CDP 接管已有 Chrome。
  - 基于 `x-rate-limit-remaining` / `x-rate-limit-reset` 实现自适应减速、429 倒计时等待与遇限流自动止损。
