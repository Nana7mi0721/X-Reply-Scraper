<p align="center">
  <img src="static/favicon.svg" width="76" height="76" alt="X Reply Scraper Logo" />
</p>

<h1 align="center">X Reply Scraper</h1>

<p align="center">
  基于 Playwright 与 FastAPI 的本地 Web UI 工具：抓取指定 X (Twitter) 帖子及完整嵌套回复树，自动导出结构化 JSON 与适合喂给大模型的缩进式 Markdown。
</p>

<p align="center">
  <strong>简体中文</strong> | <a href="README_EN.md">English</a>
</p>

<p align="center">
  <a href="https://github.com/Nana7mi0721/X-Reply-Scraper/actions/workflows/ci.yml">
    <img src="https://github.com/Nana7mi0721/X-Reply-Scraper/actions/workflows/ci.yml/badge.svg" alt="CI" />
  </a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB.svg?logo=python&logoColor=white" alt="Python 3.10+" />
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-GPLv3-blue.svg" alt="License: GPL-3.0" />
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg" alt="Platform: Windows | macOS | Linux" />
</p>

---

## 核心特性

- **双引擎抓取**：默认采用「首屏运行时嗅探 `queryId`/`features` + 页内同源 GraphQL `fetch` 游标翻页 + 多 `rankingMode` 去重合并 + 子楼层 BFS 下钻」；当页内请求受限或需要保底时，自动/手动回退至真人节流滚动与被动响应拦截。
- **精准回复树重建**：严格按 `in_reply_to_id` 分离主帖上文（`ancestors`）、重建嵌套回复树（`root.replies`）并归集缺失父节点的孤儿回复森林（`orphan_replies`），带环检测与稳定排序。
- **自适应限速与断点留存**：读取 `x-rate-limit-remaining` / `x-rate-limit-reset` 动态降速与 429 倒计时等待；原始 GraphQL 响应实时落盘至 `data/raw_captures/`，随时可优雅停止或离线无损重建。
- **零构建单页 Web UI**：极简双栏交互界面（浅色/深色主题、预设档位、实时日志与进度、树视图搜索/折叠、历史成对管理、两步确认关闭服务），全程使用 DOM `textContent` 防 XSS，写接口内置本机同源校验防 CSRF。
- **Windows 桌面一键启动**：内置无黑框批处理脚本与 `tkinter` 启动器面板，自动探测 Python 环境、顺延空闲端口并弹出浏览器；独立 `ProactorEventLoop` 线程确保 `uvicorn --reload` 也可正常运行。

---

## 界面预览

> 📸 截图展示位已预留至 `docs/assets/`（首次本地运行后可补拍截图并保存为对应文件名）：
>
> | 展示位 | 预留路径 | 说明 |
> | :--- | :--- | :--- |
> | Web UI 主界面 | `docs/assets/ui-main.png` | 双栏配置面板、登录态弹出框、实时抓取进度与日志终端 |
> | 回复树预览 | `docs/assets/ui-tree.png` | 可搜索与展开/折叠的层级回复树、一键复制与多格式下载 |
> | Windows 桌面启动器 | `docs/assets/launcher.png` | 一键打开浏览器、打开导出目录、代理配置与快捷方式创建 |

<!-- 补拍截图保存到 docs/assets/ 后，可取消下方注释直接展示：
<p align="center">
  <img src="docs/assets/ui-main.png" width="880" alt="Web UI 主界面" />
</p>
<p align="center">
  <img src="docs/assets/ui-tree.png" width="880" alt="回复树预览" />
</p>
<p align="center">
  <img src="docs/assets/launcher.png" width="520" alt="Windows 桌面启动器" />
</p>
-->

---

## 快速开始

### 1. 克隆仓库并安装依赖

需要 **Python 3.10+**。

```bash
git clone https://github.com/Nana7mi0721/X-Reply-Scraper.git
cd X-Reply-Scraper

python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
# 安装 Playwright Chromium 内核（若本机已有 Chrome / Edge / Brave 也可自动探测复用）
playwright install chromium
```

### 2. 启动方式（二选一）

#### 方式 A：Windows 一键双击启动（推荐，无需命令行）

在项目根目录直接双击 **`启动 X Reply Scraper.bat`**（或 **`启动 X Reply Scraper.vbs`**）：

- 自动搜索 `.venv` / `venv` / `env` 及系统 Python 3.10–3.14 中已安装依赖的解释器，无黑框静默拉起 `launcher.pyw`；
- 端口（默认 `8000`）被占用时自动顺延至可用端口；若已有实例在运行则直接复用并唤醒浏览器；
- 服务就绪后**自动在默认浏览器中打开 Web UI**；
- 启动器面板支持一键打开界面、打开 `outputs/` 目录、配置代理（保存至 `data/launcher_settings.json`）、创建带图标的桌面快捷方式以及查看服务日志。

#### 方式 B：跨平台命令行启动（Windows / macOS / Linux）

```bash
# 标准启动
python run.py

# 启动后自动打开浏览器，端口被占用时自动顺延
python run.py --open --auto-port
```

也可以直接使用 Uvicorn（Windows 下通过独立 Proactor 线程兼容 `--reload`）：

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

随后在浏览器访问 `http://127.0.0.1:8000`（或控制台输出的实际端口）。

### 3. 安全关闭工具

- **Web 界面关闭**：点击页面右上角 **「关闭服务」** → 再次点击 **「确认关闭？」**，后端服务与桌面启动器会同步优雅退出；
- **桌面启动器关闭**：点击启动器面板 **「退出」** 按钮或窗口右上角 **「×」**；
- **命令行关闭**：在终端按 `Ctrl + C`。

---

## 首次登录与配置说明

### 登录方式

1. **持久化 Profile（默认）**：点击 Web UI 顶栏账号状态 → **「打开登录窗口」**，程序会拉起可见 Chromium 并自动置前（登录态持久化在 `data/browser_profile/`）。手动完成登录并检测到 `auth_token` 与 `ct0` Cookie 后窗口自动关闭，后续重启免重登。
2. **CDP 接管已有浏览器（可选）**：以调试端口启动你的 Chrome（如 `--remote-debugging-port=9222`），在顶栏切到 **「CDP 接管」** 并填入地址（如 `http://127.0.0.1:9222`），可先点 **「测试连接」** 验证状态。抓取仅新建单个标签页，结束时只关闭该标签页。

> ⚠️ `data/browser_profile/` 等同于你的 X 账号登录凭据，已在 `.gitignore` 中排除，请勿泄露或提交到仓库。详见 [安全政策](SECURITY.md)。

### 环境变量与核心参数

| 环境变量 | 说明 |
| :--- | :--- |
| `PLAYWRIGHT_CHROMIUM_EXEC` | 手动指定本地 Chromium / Chrome 可执行文件路径（优先级最高） |
| `XRS_PROXY` | 代理地址，如 `http://127.0.0.1:7890`（优先级高于启动器保存的代理；不设则沿用系统代理） |
| `XRS_DEBUG` | 设为 `1` 开启调试日志模式 |

| 抓取参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `strategy` | `smart` | `smart` = GraphQL 游标翻页 + BFS 下钻（失败自动回退滚动）；`scroll` = 纯滚动被动拦截 |
| `speed` | `balanced` | 智能模式请求节奏：`safe`（1.2–2.2s）/ `balanced`（0.55–1.15s）/ `fast`（0.25–0.6s） |
| `max_depth` | `2` | 子楼层 BFS 递归深度（`0`–`50`，`0` 表示仅抓主帖直属回复流） |
| `max_tweets` | `500` | 最大抓取总条数（`0` 表示不限） |
| `multi_ranking` | `true` | 依次请求 `Relevance` 与 `Recency` 并去重合并（智能剪枝会在已满足 `reply_count` 时跳过冗余请求） |
| `include_spam` | `false` | 是否展开 / 拉取折叠或疑似垃圾回复（`ShowMoreThreads` / `ShowMoreThreadsPrompt`） |
| `headless` | `false` | 无头模式（不建议开启，浏览器风控风险更高） |

---

## 输出结构与示例

每次抓取结束后会在 `outputs/` 下成对生成 `{root_id}_{timestamp}.json` 与 `{root_id}_{timestamp}.md`，同时原始响应缓存在 `data/raw_captures/{task_id}/` 供离线重建（`/api/tasks/{task_id}/rebuild`）。

<details>
<summary>点击展开：脱敏后的嵌套 JSON 与缩进式 Markdown 输出示例</summary>

**树状 JSON 片段（`outputs/1234567890_20261213_120000.json`）：**

```json
{
  "meta": {
    "source_url": "https://x.com/alice/status/1234567890",
    "root_id": "1234567890",
    "scraped_at": "2026-12-13T12:00:00Z",
    "engine_used": "graphql_bfs",
    "ranking_modes": ["Relevance", "Recency"],
    "max_depth": 2,
    "total_tweets": 3,
    "reply_count_captured": 2,
    "ancestor_count": 0,
    "orphan_count": 0,
    "unavailable_count": 0,
    "truncated": false,
    "stop_reason": "exhausted"
  },
  "ancestors": [],
  "root": {
    "id": "1234567890",
    "depth": 0,
    "created_at_iso": "2026-12-13T10:00:00Z",
    "author": { "id": "1001", "name": "Alice", "screen_name": "alice" },
    "text": "分享一个本地回复树抓取小工具的架构思路。",
    "metrics": { "reply_count": 2, "like_count": 48, "retweet_count": 5, "quote_count": 1, "view_count": 1200 },
    "replies": [
      {
        "id": "1234567895",
        "in_reply_to_id": "1234567890",
        "depth": 1,
        "author": { "id": "1002", "name": "Bob", "screen_name": "bob" },
        "text": "支持导出成缩进 Markdown 很方便直接喂给大模型总结！",
        "replies": [
          {
            "id": "1234567901",
            "in_reply_to_id": "1234567895",
            "depth": 2,
            "author": { "id": "1001", "name": "Alice", "screen_name": "alice" },
            "text": "是的，超过 6 层的极深楼层还会自动防越界缩进。",
            "replies": []
          }
        ]
      }
    ]
  },
  "orphan_replies": []
}
```

**缩进式 Markdown 片段（`outputs/1234567890_20261213_120000.md`）：**

```markdown
# X 帖子回复树归档

- **原帖链接**：https://x.com/alice/status/1234567890
- **抓取时间**：2026-12-13T12:00:00Z
- **抓取引擎**：graphql_bfs（排序：Relevance, Recency）
- **捕获统计**：共 3 条推文（回复 2 条，上文 0 条，孤儿 0 条，不可见/已删 0 条）
- **停止原因**：exhausted

## 主帖

**Alice** (`@alice`) · 2026-12-13T10:00:00Z · `#1234567890`

> 分享一个本地回复树抓取小工具的架构思路。

## 回复结构

- **Bob** (`@bob`) · 2026-12-13T10:05:12Z · `#1234567895`
  支持导出成缩进 Markdown 很方便直接喂给大模型总结！
  - **Alice** (`@alice`) · 2026-12-13T10:08:40Z · `#1234567901`
    是的，超过 6 层的极深楼层还会自动防越界缩进。
```

</details>

---

## 后端接口一览

> 安全策略：所有写接口（`POST` / `DELETE`）如携带 `Origin` 请求头，仅放行 `http://127.0.0.1(:port)?` 与 `http://localhost(:port)?`，跨站来源一律返回 `403`。

| 接口 | 方法 | 说明 |
| :--- | :--- | :--- |
| `/` | `GET` | 托管单页 Web UI（`static/index.html`） |
| `/api/health` | `GET` | 服务健康检查与版本号 |
| `/api/shutdown` | `POST` | 安全关闭本地服务（有运行中任务返回 409，支持 `?force=true`） |
| `/api/auth/status` | `GET` | 查询 Profile / 登录标记 / 浏览器内核 / 代理状态 |
| `/api/auth/login` | `POST` | 打开可见 Chromium 登录窗口（支持 `?force=true` 清空旧 Cookie 重登） |
| `/api/auth/test-cdp` | `POST` | 测试指定 CDP 地址连通性与登录态 |
| `/api/auth/logout` | `POST` | 清除本地登录态标记（保留 Profile 目录） |
| `/api/tasks` | `POST` | 创建并启动抓取任务（单任务互斥，冲突返回 409） |
| `/api/tasks` | `GET` | 列出任务及当前 `running_task_id` |
| `/api/tasks/{task_id}` | `GET` | 查询任务状态、最近 200 条日志与结果 |
| `/api/tasks/{task_id}/events` | `GET` | SSE 实时事件流 |
| `/api/tasks/{task_id}/stop` | `POST` | 优雅停止任务并导出已抓数据 |
| `/api/tasks/{task_id}/rebuild` | `POST` | 基于 `data/raw_captures/{task_id}/` 离线重建导出 |
| `/api/history` | `GET` | 列出 `outputs/` 中的导出文件及元信息缓存 |
| `/api/captures` | `GET` | 列出 `data/raw_captures/` 中可离线重建的任务 |
| `/api/open-outputs` | `POST` | 在系统文件管理器中打开 `outputs/` 目录 |
| `/api/preview/{filename}` | `GET` | 返回 JSON 导出内容供前端树视图预览 |
| `/api/files/{filename}` | `GET` | 读取或下载导出文件（支持 `?download=true`，防路径穿越） |
| `/api/files/{filename}` | `DELETE` | 删除导出文件（支持 `?pair=true` 成对删除 `.json` 与 `.md`） |

---

## 目录结构

```text
.
├── LICENSE                        # GNU GPL-3.0 开源协议
├── CHANGELOG.md                   # 版本更新日志
├── CONTRIBUTING.md                # 贡献指南与开发规范
├── SECURITY.md                    # 敏感数据保护与安全策略
├── README.md / README_EN.md       # 中英双语说明文档
├── requirements.txt               # 运行时依赖
├── requirements-dev.txt           # 开发与测试依赖
├── pytest.ini                     # pytest 配置
├── conftest.py                    # 测试共享夹具
├── run.py                         # 命令行启动入口（Proactor + 端口自检）
├── launcher.pyw                   # Windows 桌面图形控制面板
├── 启动 X Reply Scraper.bat       # Windows 一键批处理启动脚本
├── 启动 X Reply Scraper.vbs       # Windows 无黑框静默启动脚本
├── app/
│   ├── __init__.py
│   ├── main.py                    # FastAPI 服务、同源校验中间件、SSE 与文件接口
│   ├── config.py                  # 目录、速度预设、超时、环境变量与浏览器探测
│   ├── models.py                  # Pydantic v2 模型、URL 标准化与参数校验
│   ├── auth.py                    # 持久化 Profile 登录、CDP 接管与失效检测
│   ├── pw_runtime.py              # Windows 独立 ProactorEventLoop 运行时
│   ├── win_focus.py               # Windows 登录浏览器窗口自动置前
│   ├── rate_limiter.py            # 自适应退避、429 倒计时与随机节流
│   ├── parser.py                  # TweetDetail / ModeratedTimeline GraphQL 解析器
│   ├── tree_builder.py            # 祖先分离、回复树重建、孤儿森林与稳定排序
│   ├── scraper.py                 # 双引擎抓取器（嗅探+BFS / 滚动回退）
│   └── exporter.py                # 树状 JSON、缩进 Markdown 与 Mermaid 导出
├── static/
│   ├── index.html                 # 零构建单页 Web UI
│   ├── app.ico                    # 启动器与快捷方式图标
│   └── favicon.svg                # Web 页面与文档图标
├── docs/
│   ├── ARCHITECTURE.md            # 系统架构与实现细节文档
│   └── assets/.gitkeep            # 界面截图预留目录
├── tests/                         # 离线 pytest 单元测试与脱敏夹具
├── data/                          # 运行时 Profile 与原始响应缓存（gitignore）
└── outputs/                       # 导出的 JSON 与 Markdown 文件（gitignore）
```

更多技术细节（双引擎流转、GraphQL 变体兼容规则、建树算法与 Windows 运行时设计）请参阅 [架构文档](docs/ARCHITECTURE.md)。

---

## 测试

```bash
pip install -r requirements-dev.txt
pytest -v
```

全部单元测试均离线运行，无需下载 Chromium 或访问网络。

---

## 免责声明

本工具仅限用于**个人数据归档、学习研究与合理频率下的本地辅助浏览**。使用本工具时，请严格遵守目标平台的服务条款及所在地法律法规，控制请求频率（推荐 `balanced` 或 `safe` 档位），切勿将其用于大规模高频采集、绕过访问限制或任何违法违规用途；因不当使用造成的账号受限或法律风险由使用者自行承担。

---

## 致谢

本项目为**独立重写实现**；在架构设计、GraphQL 兼容解包与抓取工程实践上，受到了以下开源项目的启发（特此致谢）：

- [zdyxry/x-treeverse](https://github.com/zdyxry/x-treeverse)（MIT）— 运行时嗅探 `queryId`/`features`、页内 `fetch` 与限速队列思路
- [prinsss/twitter-web-exporter](https://github.com/prinsss/twitter-web-exporter)（MIT）— `TweetWithVisibilityResults` / `user.core` / `note_tweet` 等 GraphQL 字段兼容解包思路
- [proxidize/x-scraper](https://github.com/proxidize/x-scraper)（MIT）— Playwright 防检测启动参数与原始响应 Checkpoint 思路
- [ythx-101/x-tweet-fetcher](https://github.com/ythx-101/x-tweet-fetcher)（MIT）— `PLAYWRIGHT_CHROMIUM_EXEC` 环境变量探测与 URL 标准化思路
- [vladkens/twscrape](https://github.com/vladkens/twscrape)（MIT）— 离线 Mock 夹具单元测试方法
- [cmj/twitter-tools](https://github.com/cmj/twitter-tools)（GPL-3.0）— 多 `rankingMode` 合并、BFS 下钻与祖先分离思路

---

## 开源协议

本项目基于 [GNU General Public License v3.0](LICENSE) 开源发布。
