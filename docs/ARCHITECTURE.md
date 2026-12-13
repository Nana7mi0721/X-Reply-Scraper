# X Reply Scraper 系统架构与实现说明

本文档面向开发者与贡献者，说明 **X Reply Scraper** 的整体架构、双引擎抓取流程、GraphQL 兼容解包策略、回复树重建算法、Windows 运行时适配以及安全模型。

---

## 1. 技术栈与模块划分

- **Web 服务与任务调度（`app/main.py`）**：FastAPI + SSE（Server-Sent Events），内置单任务互斥锁（`TaskManager`）、本机同源校验中间件、安全文件路径校验以及进程优雅退出（`/api/shutdown`）。
- **配置与环境探测（`app/config.py`）**：集中管理目录路径、速度预设（`safe` / `balanced` / `fast`）、超时、代理优先级（`XRS_PROXY` > `data/launcher_settings.json` > 系统代理）与本地浏览器内核自动探测（`PLAYWRIGHT_CHROMIUM_EXEC` > Playwright 自带 Chromium > 本机 Chrome / Edge / Brave）。
- **数据模型与校验（`app/models.py`）**：Pydantic v2 数据契约（`Tweet`、`ScrapeConfig`、`ScrapeResult`、`TaskState`）及 `parse_tweet_url` / `normalize_tweet_url` URL 标准化。
- **鉴权与 Windows 运行时（`app/auth.py`、`app/pw_runtime.py`、`app/win_focus.py`）**：持久化 `browser_profile` 登录窗口、CDP 接管、Windows 独立 `ProactorEventLoop` 线程以及登录浏览器窗口置前。
- **限速器（`app/rate_limiter.py`）**：读取 `x-rate-limit-remaining` / `x-rate-limit-limit` / `x-rate-limit-reset`，实现自适应降速与 429 倒计时等待。
- **GraphQL 解析器（`app/parser.py`）**：兼容 `TweetDetail` 与 `ModeratedTimeline` 的多变体响应解包，识别游标与 `TimelineTerminateTimeline` 终止指令。
- **建树与导出（`app/tree_builder.py`、`app/exporter.py`）**：推文合并补全、祖先分离、回复树重建、孤儿森林归集、环检测及 JSON / Markdown / Mermaid 导出。
- **双引擎抓取器（`app/scraper.py`）**：整合运行时嗅探、页内 GraphQL BFS 抓取与真人节流滚动回退。
- **前端与桌面启动（`static/index.html`、`run.py`、`launcher.pyw`）**：零构建单页 Web UI、CLI 启动入口与 Windows `tkinter` 图形启动器。

---

## 2. 双引擎抓取架构（`app/scraper.py`）

单靠硬编码 `queryId` 容易随 X 前端更新失效，单靠滚动页面又难以完整展开深层子楼层。本项目采用**运行时嗅探 + 主引擎 + 自动/手动回退引擎**架构：

### 2.1 阶段一：首屏导航与运行时嗅探

1. 启动持久化浏览器上下文（或通过 CDP 连接已有浏览器新建单标签页），注册 `page.on("response")` 拦截所有 `TweetDetail` / `ModeratedTimeline` 响应。
2. 导航至规范化后的帖子 URL，从真实请求中动态提取当前的 `queryId`、`features`、`fieldToggles`、`authorization` 与 `x-csrf-token`（避免硬编码失效）。
3. 首屏响应立即落盘至 `data/raw_captures/{task_id}/` 并解析，作为主帖与首批回复的起点；同时记录主帖首页是否已被 `TimelineTerminateTimeline(Bottom)` 标记终止，避免主引擎重复请求首页。

### 2.2 阶段二 A（主引擎）：页内同源 `fetch` + 智能剪枝 BFS

1. **同源代理请求**：通过 `page.evaluate` 在页面上下文内执行 `fetch(..., { credentials: "include", headers })`，完整复用浏览器 TLS 指纹、Cookie 与当前请求头，并设置 `AbortController` 与 `asyncio.wait_for` 双重超时保护。
2. **主帖与排序合并**：沿 `Bottom` / `ShowMore` / `ShowMoreThreads` 游标分页；开启 `multi_ranking` 时，依次查询 `Relevance` 与 `Recency` 并按 `tweet_id` 合并去重。当开关 `include_spam=False` 时，`_pick_cursor` 会跳过被标记为垃圾/折叠提示的游标（`ShowMoreThreadsPrompt` 或带 `actionText` 提示的 `ShowMoreThreads`）。
3. **终止感知与智能剪枝 BFS**：
   - 收到 `TimelineTerminateTimeline(direction="Bottom")` 时立即停止继续向后翻页，避免无效空转；
   - 维护 `_children_by_parent` 内存索引：若某父节点已捕获的直属子节点数量已达到其 `reply_count`，则跳过该节点的 API 下钻请求，但仍继续向下层遍历其子孙节点，大幅减少冗余请求；
   - 同样地，若 `Relevance` 模式已满足目标节点所需的回复数，自动跳过多余的 `Recency` 请求。
4. **429 重试与优雅降级**：命中可接受范围内的 429 等待完成后自动重试（最多 3 次）；若页内主动 `fetch` 连续出现权限/接口异常或未能拉到额外数据时，自动无缝切换至阶段二 B。

### 2.3 阶段二 B（回退引擎）：真人节流滚动 + 被动拦截

- 按视口高度随机倍数（`0.75 ～ 1.15`）向下滚动并随机停顿（`1.0s ～ 2.0s`）。
- 自动点击常规「显示更多回复」按钮；仅当 `include_spam=True` 时点击疑似垃圾回复折叠按钮。
- 全程由 `page.on("response")` 拦截并写入 Checkpoint。

### 2.4 统一中止与断点续保

- **登录态失效检测**：一旦页面跳转至 `/i/flow/login` 或响应持续未授权，立即中止任务并提示重新登录（若已抓到部分数据则照常导出）。
- **收敛与取消**：达到 `max_tweets`、连续 `MAX_STUCK_ROUNDS = 3` 轮无新增且游标不变、或收到前端取消信号时，停止抓取并将已捕获结果构建回复树落盘。

---

## 3. GraphQL 兼容解析规范（`app/parser.py`）

1. **指令路径与类型**：
   - 兼容 `TweetDetail`（`data.threaded_conversation_with_injections_v2.instructions[]`）与 `ModeratedTimeline`（`data.tweet.result.timeline_response.timeline.instructions[]`）。
   - 解析 `TimelineAddEntries`、`TimelineAddToModule`、`TimelineReplaceEntry` 与 `TimelineTerminateTimeline`。
   - 对 `TimelineAddEntries` 中的条目尽量按 `sortIndex`（整型）排序后再提取，确保模块内序列稳定。
2. **Wrapper 与不可见节点容错**：
   - `TweetWithVisibilityResults`：递归拆包内部 `tweet`；
   - `TweetTombstone` / `TweetUnavailable`（含嵌套在 `TweetWithVisibilityResults` 中的情形）：安全跳过并累计 `unavailable_count`。
3. **字段多路径提取**：
   - **作者信息**：同时兼容新结构 `user_res.core.{name, screen_name}` 与旧结构 `user_res.legacy.{name, screen_name}`，以及 `avatar.image_url` / `profile_image_url_https`。
   - **长推文与短链还原**：优先读取 `note_tweet.note_tweet_results.result.text`，回退 `legacy.full_text`；合并 `entities.urls` 与 `note_tweet.entity_set.urls` 展开 `t.co` 链接，并对 HTML 实体做 `html.unescape`。
   - **媒体与引用**：从 `extended_entities.media`（回退 `entities.media`）提取图片与最高 `bitrate` 的 `video/mp4`；引用推文 `quoted_status_result.result` 仅展开 1 层，防止无限嵌套。

---

## 4. 回复树重建与导出（`app/tree_builder.py`、`app/exporter.py`）

1. **双向补全合并（`merge_tweets`）**：同一 `id` 在不同接口/排序下重复出现时，以正文更长者为主体，同时保留更早版本独有的字段（如 `in_reply_to_id`、媒体、引用）并对互动统计取最大值。
2. **祖先分离（`ancestors`）**：从 `root_id` 沿 `in_reply_to_id` 向上回溯（带已访问集合防环），将主帖之前的上下文分离到顶层 `ancestors[]`，避免误入回复树或孤儿列表。
3. **回复树与孤儿森林**：
   - 其余节点若父节点存在（且不在 `ancestors` 中、挂载后不成环），挂入对应父节点的 `replies[]`；
   - 父节点缺失（已删、私密或未抓取）的节点归入 `orphan_replies[]`，并在孤儿集合内部继续组装父子关系形成子森林；
   - 递归赋予 `depth` 并按 `(created_at_iso, int(id))` 稳定排序。
4. **导出格式**：
   - **JSON**：完整输出 `meta`、`ancestors`、`root`、`orphan_replies`。
   - **Markdown**：按 `depth` 使用 2 空格缩进列表，设置 `MAX_VISUAL_DEPTH = 6` 防止极深对话在渲染器中排版崩溃（超过 6 层时保持 6 级缩进并附 `↳ 回复 @handle (#id)` 提示）。

---

## 5. Windows 运行时与启动器设计

### 5.1 ProactorEventLoop 隔离（`app/pw_runtime.py`）

Playwright Python 异步 API 通过 `asyncio.create_subprocess_exec` 启动 Node 驱动进程。在 Windows 上，只有 `ProactorEventLoop` 支持子进程，而 `uvicorn --reload` 或多 worker 模式会强制切换到 `SelectorEventLoop`。

`app/pw_runtime.py` 通过 `loop_supports_subprocess()` 检测当前循环：
- 若当前循环支持子进程（如 `run.py` 直接启动的单进程模式），就地执行零开销；
- 若不支持（如 `uvicorn --reload`），自动在后台守护线程中启动专用的 `ProactorEventLoop`，使用 `run_in_playwright_loop` 与 `call_in_loop` 在两个事件循环间安全桥接协程与 SSE 事件回调。

### 5.2 登录窗口置前（`app/win_focus.py`）

Windows 上后台拉起的 Chromium 常被现有窗口遮挡。`focus_newest_browser_window()` 通过 Toolhelp 进程快照找出当前进程派生的浏览器主进程，枚举可见顶层窗口后，在 `SetForegroundWindow` 之前先模拟按下并释放 `VK_MENU`（ALT）解除前台锁，再配合 `AttachThreadInput` 与 `SwitchToThisWindow` 完成置前（非 Windows 平台自动空操作返回 `False`）。

### 5.3 无命令行桌面启动器（`launcher.pyw` & `run.py`）

- `启动 X Reply Scraper.bat` / `.vbs` 自动查找包含完整依赖的 Python 解释器并以 `pythonw.exe` 拉起 `launcher.pyw`。
- `launcher.pyw` 探测 `8000`–`8019` 端口上是否已有 X Reply Scraper 实例在运行：若存在则直接打开浏览器并退出；否则选择空闲端口后台启动 `run.py`，轮询 `/api/health` 就绪后调用系统默认浏览器打开 Web UI。
- `run.py` 在非 reload 模式下构造 `uvicorn.Server` 并把触发 `server.should_exit = True` 的回调注入 `app.state.shutdown_callback`；当用户在前端点击「关闭服务」调用 `POST /api/shutdown` 时，后端以退出码 `0` 优雅结束，启动器检测到代码 `0` 退出后自动关闭自身面板，避免残留后台进程。

---

## 6. 安全模型

1. **CSRF 防护（同源校验中间件）**：`app/main.py` 对所有 `POST` / `PUT` / `PATCH` / `DELETE` 请求检查 `Origin` 头；若存在 `Origin`，仅放行 `http://127.0.0.1(:port)?` 与 `http://localhost(:port)?`，跨站请求一律返回 `403`。
2. **XSS 防护**：`static/index.html` 严格禁止使用 `innerHTML`、`outerHTML`、`insertAdjacentHTML` 与 `document.write`，所有推文与日志内容全部通过 `textContent` 写入，外链通过 `safeUrl()` 限制仅允许 `http://` 与 `https://` 且附带 `rel="noopener noreferrer"`（由 `tests/test_frontend.py` 自动化校验）。
3. **路径穿越防护**：`/api/files/{filename}`、`/api/preview/{filename}` 与 `DELETE /api/files/{filename}` 统一经 `_safe_output_path()` 校验，禁止斜杠、空字节、`.` 开头文件名，并验证 `Path.resolve()` 严格位于 `outputs/` 目录内。
4. **隐私隔离**：`data/`（持久化 Cookie、原始响应、启动器配置）与 `outputs/` 默认排除在版本控制之外。
