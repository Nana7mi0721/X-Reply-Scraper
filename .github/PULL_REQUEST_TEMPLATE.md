## 变更说明 / Summary

请简述本次 PR 解决的问题、改动动机与主要实现思路。

## 涉及模块 / Changed Files

- [ ] 后端抓取 / 解析 / 建树（`app/`）
- [ ] 本地 Web UI / 启动器（`static/`、`launcher.pyw`、`run.py`）
- [ ] 测试与夹具（`tests/`）
- [ ] 文档与工程配置（`README*.md`、`docs/`、`.github/`）

## 提交前自检 / Checklist

- [ ] 已运行 `pytest -v` 且全部测试通过
- [ ] 若修改了 `static/index.html`，确认未使用 `innerHTML` / `outerHTML` / `insertAdjacentHTML` / `document.write`
- [ ] 若新增或修改了写操作 API，已确认受本地同源中间件保护且遵循安全路径校验
- [ ] 已确认未包含 `data/`、`outputs/`、Cookie、代理配置或真实抓取样本
