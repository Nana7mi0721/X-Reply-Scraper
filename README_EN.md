<p align="center">
  <img src="static/favicon.svg" width="76" height="76" alt="X Reply Scraper Logo" />
</p>

<h1 align="center">X Reply Scraper</h1>

<p align="center">
  A local Web UI tool built with Playwright & FastAPI to scrape X (Twitter) posts and reconstruct full nested reply trees into structured JSON and LLM-friendly Markdown.
</p>

<p align="center">
  <a href="README.md">简体中文</a> | <strong>English</strong>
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

## Key Features

- **Dual-Engine Scraping**: Uses runtime GraphQL sniffing (`queryId`, `features`, `fieldToggles`, auth headers) + in-page same-origin `fetch` cursor pagination + multi-`rankingMode` (`Relevance` / `Recency`) deduplication + BFS sub-thread drilling by default; automatically or manually falls back to human-paced scrolling + passive response interception when needed.
- **Accurate Reply Tree Reconstruction**: Separates pre-post context (`ancestors`), builds nested reply trees (`root.replies`) via `in_reply_to_id`, and groups missing-parent threads into `orphan_replies` with cycle protection and deterministic sorting.
- **Adaptive Rate Limiting & Checkpoints**: Respects `x-rate-limit-remaining` / `x-rate-limit-reset` with adaptive slowdown and 429 countdowns. Every raw GraphQL payload is saved under `data/raw_captures/` for graceful stop-and-export or offline rebuilds.
- **Zero-Build Local Web UI**: Clean two-column interface (light/dark themes, presets, live progress & log stream, searchable/collapsible tree viewer, paired history management, two-step server shutdown). Renders tweet content strictly via DOM `textContent` (no `innerHTML`) and protects write endpoints against CSRF with same-origin checks.
- **One-Click Windows Launcher**: Silent `.bat` / `.vbs` launch scripts and a `tkinter` control panel with automatic port fallback, auto-open browser, proxy settings UI, and desktop shortcut creation. Dedicated `ProactorEventLoop` thread keeps Playwright working even under `uvicorn --reload`.

---

## Interface Preview

> 📸 Screenshot placeholders are reserved in `docs/assets/`:
>
> | Slot | Reserved Path | Description |
> | :--- | :--- | :--- |
> | Main Web UI | `docs/assets/ui-main.png` | Configuration panel, account popover, live progress & log stream |
> | Reply Tree Preview | `docs/assets/ui-tree.png` | Searchable & collapsible nested reply tree with copy/download actions |
> | Windows Launcher | `docs/assets/launcher.png` | Desktop control panel for launching, proxy config, and shortcuts |

<!-- Uncomment after saving screenshots into docs/assets/:
<p align="center">
  <img src="docs/assets/ui-main.png" width="880" alt="Main Web UI" />
</p>
<p align="center">
  <img src="docs/assets/ui-tree.png" width="880" alt="Reply Tree Preview" />
</p>
<p align="center">
  <img src="docs/assets/launcher.png" width="520" alt="Windows Desktop Launcher" />
</p>
-->

---

## Quick Start

### 1. Clone & Install

Requires **Python 3.10+**.

```bash
git clone https://github.com/Nana7mi0721/X-Reply-Scraper.git
cd X-Reply-Scraper

python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
# Install Playwright Chromium (or let the app auto-detect local Chrome / Edge / Brave)
playwright install chromium
```

### 2. Launch Options

#### Option A: One-Click Launch on Windows (No CLI Required)

Double-click **`启动 X Reply Scraper.bat`** (or **`启动 X Reply Scraper.vbs`**) in the project root:

- Detects a Python 3.10–3.14 environment (`.venv`/`venv`/`env` or system) with installed dependencies and starts `launcher.pyw` without a console window;
- Automatically picks a free port if `8000` is occupied, or reuses an already running instance;
- **Automatically opens the Web UI** in your default browser once `/api/health` is ready;
- Provides quick actions to open the Web UI, open `outputs/`, configure a proxy (`data/launcher_settings.json`), create a desktop shortcut, and inspect logs.

#### Option B: Cross-Platform CLI (Windows / macOS / Linux)

```bash
# Standard launch
python run.py

# Auto-open browser and pick a free port if 8000 is busy
python run.py --open --auto-port
```

Or run directly with Uvicorn (Windows `--reload` works via the isolated Proactor thread in `app/pw_runtime.py`):

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Then visit `http://127.0.0.1:8000`.

### 3. Stopping the Tool

- **From Web UI**: Click **"关闭服务"** (Shutdown) in the top-right header and confirm once more; both the backend server and desktop launcher exit cleanly.
- **From Desktop Launcher**: Click **"退出"** (Quit) or close the launcher window (`×`).
- **From CLI**: Press `Ctrl + C` in the terminal.

---

## Authentication & Settings

### Login Modes

1. **Persistent Profile (Default)**: Open the account popover in the Web UI and click **"打开登录窗口"**. A visible Chromium window launches and focuses automatically (persisted under `data/browser_profile/`). Once `auth_token` and `ct0` cookies are detected, the window closes and future runs stay signed in.
2. **CDP Takeover (Optional)**: Launch Chrome with `--remote-debugging-port=9222`, switch to **CDP** mode in the top popover, enter `http://127.0.0.1:9222`, and optionally test connectivity. The scraper only opens and closes a single tab, leaving your browser open.

> ⚠️ `data/browser_profile/` holds active X session cookies and is gitignored. Never share or commit it. See [Security Policy](SECURITY.md).

### Environment Variables & Scrape Options

| Variable | Description |
| :--- | :--- |
| `PLAYWRIGHT_CHROMIUM_EXEC` | Explicit path to a local Chromium/Chrome binary (highest priority) |
| `XRS_PROXY` | Proxy URL, e.g. `http://127.0.0.1:7890` (overrides saved launcher proxy; defaults to system proxy) |
| `XRS_DEBUG` | Set to `1` to enable debug logging |

| Option | Default | Description |
| :--- | :--- | :--- |
| `strategy` | `smart` | `smart` = GraphQL cursor pagination + BFS (auto-fallback to scroll); `scroll` = passive scroll interception only |
| `speed` | `balanced` | Request pacing preset: `safe` (1.2–2.2s) / `balanced` (0.55–1.15s) / `fast` (0.25–0.6s) |
| `max_depth` | `2` | Sub-thread BFS recursion depth (`0`–`50`; `0` captures direct replies to root only) |
| `max_tweets` | `500` | Maximum total tweets (`0` = unlimited) |
| `multi_ranking` | `true` | Queries both `Relevance` and `Recency` and deduplicates by `tweet_id` (skips redundant calls when `reply_count` is already satisfied) |
| `include_spam` | `false` | Whether to expand folded / probable-spam cursors (`ShowMoreThreads` / `ShowMoreThreadsPrompt`) |
| `headless` | `false` | Headless browser mode (not recommended; higher detection risk) |

---

## Output Contract & Examples

Each run saves paired `{root_id}_{timestamp}.json` and `{root_id}_{timestamp}.md` files in `outputs/`, while raw GraphQL responses remain in `data/raw_captures/{task_id}/` for offline rebuilds (`/api/tasks/{task_id}/rebuild`).

<details>
<summary>Expand: Sanitized Nested JSON & Indented Markdown Snippets</summary>

**Nested JSON (`outputs/1234567890_20261213_120000.json`):**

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
    "text": "Sharing notes on building a local reply-tree scraper.",
    "metrics": { "reply_count": 2, "like_count": 48, "retweet_count": 5, "quote_count": 1, "view_count": 1200 },
    "replies": [
      {
        "id": "1234567895",
        "in_reply_to_id": "1234567890",
        "depth": 1,
        "author": { "id": "1002", "name": "Bob", "screen_name": "bob" },
        "text": "Indented Markdown makes it super easy to feed threads to an LLM!",
        "replies": [
          {
            "id": "1234567901",
            "in_reply_to_id": "1234567895",
            "depth": 2,
            "author": { "id": "1001", "name": "Alice", "screen_name": "alice" },
            "text": "Exactly, and depths beyond 6 clamp visual indentation automatically.",
            "replies": []
          }
        ]
      }
    ]
  },
  "orphan_replies": []
}
```

**Indented Markdown (`outputs/1234567890_20261213_120000.md`):**

```markdown
# X 帖子回复树归档

- **原帖链接**：https://x.com/alice/status/1234567890
- **抓取时间**：2026-12-13T12:00:00Z
- **抓取引擎**：graphql_bfs（排序：Relevance, Recency）
- **捕获统计**：共 3 条推文（回复 2 条，上文 0 条，孤儿 0 条，不可见/已删 0 条）
- **停止原因**：exhausted

## 主帖

**Alice** (`@alice`) · 2026-12-13T10:00:00Z · `#1234567890`

> Sharing notes on building a local reply-tree scraper.

## 回复结构

- **Bob** (`@bob`) · 2026-12-13T10:05:12Z · `#1234567895`
  Indented Markdown makes it super easy to feed threads to an LLM!
  - **Alice** (`@alice`) · 2026-12-13T10:08:40Z · `#1234567901`
    Exactly, and depths beyond 6 clamp visual indentation automatically.
```

</details>

---

## API Endpoints

> Security note: Write requests (`POST` / `DELETE`) carrying an `Origin` header are restricted to `http://127.0.0.1(:port)?` and `http://localhost(:port)?`; cross-origin requests return `403`.

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/` | `GET` | Single-page Web UI (`static/index.html`) |
| `/api/health` | `GET` | Health check and version |
| `/api/shutdown` | `POST` | Safely stop the local server (`409` if scraping unless `?force=true`) |
| `/api/auth/status` | `GET` | Profile, login state, browser engine, and proxy status |
| `/api/auth/login` | `POST` | Launch visible Chromium login window (`?force=true` clears old cookies) |
| `/api/auth/test-cdp` | `POST` | Test CDP endpoint reachability and session cookies |
| `/api/auth/logout` | `POST` | Clear login state marker (keeps profile directory) |
| `/api/tasks` | `POST` | Create and start a scrape task (`409` if another task is running) |
| `/api/tasks` | `GET` | List tasks and `running_task_id` |
| `/api/tasks/{task_id}` | `GET` | Get task state, recent 200 log entries, and result |
| `/api/tasks/{task_id}/events` | `GET` | Server-Sent Events (SSE) stream |
| `/api/tasks/{task_id}/stop` | `POST` | Gracefully stop task and export captured tweets |
| `/api/tasks/{task_id}/rebuild` | `POST` | Offline rebuild from `data/raw_captures/{task_id}/` |
| `/api/history` | `GET` | List exported files in `outputs/` with cached metadata |
| `/api/captures` | `GET` | List cached raw capture tasks available for offline rebuild |
| `/api/open-outputs` | `POST` | Open `outputs/` in the OS file explorer |
| `/api/preview/{filename}` | `GET` | Return JSON export payload for tree preview |
| `/api/files/{filename}` | `GET` | Read or download an output file (`?download=true`, traversal-protected) |
| `/api/files/{filename}` | `DELETE` | Delete an output file (`?pair=true` deletes paired `.json` and `.md`) |

---

## Project Layout

```text
.
├── LICENSE                        # GNU GPL-3.0
├── CHANGELOG.md                   # Release changelog
├── CONTRIBUTING.md                # Contribution guidelines
├── SECURITY.md                    # Data privacy & security policy
├── README.md / README_EN.md       # Bilingual documentation
├── requirements.txt               # Runtime dependencies
├── requirements-dev.txt           # Development & test dependencies
├── pytest.ini                     # pytest configuration
├── conftest.py                    # Shared test fixtures
├── run.py                         # CLI entry point (Proactor + port checks)
├── launcher.pyw                   # Windows tkinter control panel
├── 启动 X Reply Scraper.bat       # Windows one-click batch launcher
├── 启动 X Reply Scraper.vbs       # Windows silent launcher
├── app/
│   ├── __init__.py
│   ├── main.py                    # FastAPI app, same-origin middleware, SSE & file routes
│   ├── config.py                  # Paths, pacing presets, timeouts, env & browser detection
│   ├── models.py                  # Pydantic v2 models, URL normalization & validation
│   ├── auth.py                    # Persistent profile login, CDP & expiry detection
│   ├── pw_runtime.py              # Isolated ProactorEventLoop thread on Windows
│   ├── win_focus.py               # Windows window foreground helper for login browser
│   ├── rate_limiter.py            # Adaptive backoff, 429 countdown & jitter
│   ├── parser.py                  # TweetDetail / ModeratedTimeline GraphQL parser
│   ├── tree_builder.py            # Ancestor split, tree building, orphan forest & sorting
│   ├── scraper.py                 # Dual-engine scraper (sniffing + BFS / scroll fallback)
│   └── exporter.py                # Tree JSON, indented Markdown & Mermaid exporter
├── static/
│   ├── index.html                 # Zero-build single-page Web UI
│   ├── app.ico                    # Windows launcher & shortcut icon
│   └── favicon.svg                # Web favicon & README icon
├── docs/
│   ├── ARCHITECTURE.md            # System architecture & implementation details
│   └── assets/.gitkeep            # Reserved directory for UI screenshots
├── tests/                         # Offline pytest unit suite & fixtures
├── data/                          # Runtime profile & raw captures (gitignored)
└── outputs/                       # Exported JSON & Markdown files (gitignored)
```

For technical deep-dives (dual-engine workflow, GraphQL wrapper unwrapping, tree-building rules, and Windows Proactor runtime), see [Architecture Documentation](docs/ARCHITECTURE.md).

---

## Testing

```bash
pip install -r requirements-dev.txt
pytest -v
```

All tests run 100% offline without downloading Chromium or hitting external networks.

---

## Disclaimer

This tool is intended strictly for **personal data archiving, educational research, and reasonable-rate local browsing assistance**. Users must comply with the target platform's Terms of Service and applicable laws, keep request pacing conservative (`balanced` or `safe`), and never use it for high-frequency mass scraping or circumventing access controls. You are solely responsible for any consequences of misuse.

---

## Acknowledgements

This project is an **independent rewrite**; its architecture and X GraphQL compatibility patterns were inspired by the following open-source projects:

- [zdyxry/x-treeverse](https://github.com/zdyxry/x-treeverse) (MIT) — Runtime sniffing of `queryId`/`features`, in-page `fetch`, and rate-limit queue concepts
- [prinsss/twitter-web-exporter](https://github.com/prinsss/twitter-web-exporter) (MIT) — GraphQL unwrapping patterns (`TweetWithVisibilityResults`, `user.core`, `note_tweet`)
- [proxidize/x-scraper](https://github.com/proxidize/x-scraper) (MIT) — Playwright anti-detection flags and raw response checkpointing
- [ythx-101/x-tweet-fetcher](https://github.com/ythx-101/x-tweet-fetcher) (MIT) — `PLAYWRIGHT_CHROMIUM_EXEC` override and URL normalization patterns
- [vladkens/twscrape](https://github.com/vladkens/twscrape) (MIT) — Offline mock fixture unit-testing methodology
- [cmj/twitter-tools](https://github.com/cmj/twitter-tools) (GPL-3.0) — Multi-`rankingMode` merging, BFS sub-thread drilling, and ancestor separation

---

## License

Released under the [GNU General Public License v3.0](LICENSE).
