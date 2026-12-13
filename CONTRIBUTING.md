# 贡献指南 / Contributing

感谢对 **X Reply Scraper** 的关注与贡献！在提交 Issue 或 Pull Request 前，请先阅读以下说明。

## 开发环境搭建

需要 **Python 3.10+**。建议使用独立的虚拟环境：

```bash
git clone https://github.com/Nana7mi0721/X-Reply-Scraper.git
cd X-Reply-Scraper

python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements-dev.txt
```

如需运行真实的浏览器抓取（而非仅运行离线单测），请另行执行：

```bash
playwright install chromium
```

## 运行测试

所有单元测试均完全离线运行，不需要下载 Chromium 内核，也不会发起真实网络请求：

```bash
pytest -v
```

如果本机安装了 Node.js，`tests/test_frontend.py` 还会自动使用 `node --check` 校验 `static/index.html` 内联脚本语法，并强制检查禁止使用 `innerHTML` 等不安全 DOM API。

## 代码与安全规范

1. **禁止引入 XSS 风险**：前端 `static/index.html` 所有来自推文或外部数据的渲染必须使用 `textContent` 及受校验的 `http://` / `https://` 链接，禁止使用 `innerHTML`、`outerHTML`、`insertAdjacentHTML` 或 `document.write`。
2. **禁止泄露个人数据**：提交前请确认未包含 `data/`、`outputs/`、任何 Cookie、代理配置或真实抓取样本。
3. **测试先行**：修复 Parser、TreeBuilder、Exporter 或 API 问题时，请在 `tests/` 中补充对应的离线回归用例并确保 `pytest -v` 全部通过。

## PR 提交规范

- 每个 PR 尽量聚焦单一目标（如修复某个 GraphQL 字段变体、优化某个接口或界面交互）。
- 建议使用清晰的提交信息前缀：`feat:`、`fix:`、`docs:`、`refactor:`、`test:`、`chore:`。
- 在 PR 描述中简要说明改动动机、涉及模块以及本地 `pytest -v` 验证结果。
