# 安全政策 / Security Policy

## 敏感数据保护提醒

请务必妥善保管本地运行产生的以下目录与文件，**切勿将其提交到公开仓库或分享给他人**：

- `data/browser_profile/`：包含已登录 X 账号的持久化浏览器 Cookie（如 `auth_token`、`ct0` 等等效凭据）。一旦泄露，他人可借此接管你的登录会话。
- `data/raw_captures/`：保存了原始 GraphQL 响应与页面请求元数据。
- `data/launcher_settings.json`：可能包含你本地设置的代理地址。
- `outputs/`：保存了抓取导出的 JSON 与 Markdown 文件，可能包含敏感讨论内容。

上述路径均已加入 `.gitignore`。如不慎将上述文件提交至 Git 历史，请立即在 X 账号设置中登出全部会话、修改密码，并使用 `git filter-repo` 等工具清理提交历史。

## 本地服务安全模型

- Web 服务默认仅监听本机回环地址 `127.0.0.1`（不对外网暴露）。
- 所有状态变更接口（`POST` / `PUT` / `PATCH` / `DELETE`）均启用同源校验中间件：如请求携带 `Origin` 头，仅放行 `http://127.0.0.1(:port)?` 与 `http://localhost(:port)?`，阻止第三方网页通过 CSRF 触发关闭服务、删除导出文件或发起抓取任务。
- 导出文件读取、预览与删除接口严格校验路径在 `outputs/` 目录内，阻止路径穿越。

## 安全漏洞上报

如果你发现本项目存在安全隐患（例如路径穿越、XSS、同源校验绕过或本地提权风险）：

1. **请勿直接在公开 Issue 中披露可利用的攻击细节。**
2. 请通过 GitHub 仓库的 **Security → Advisories → Report a vulnerability**（Private Vulnerability Reporting）提交报告，或在无法使用私密通道时先联系维护者提供复现要点。
3. 报告中请尽量包含受影响文件、复现步骤以及潜在影响范围，我们会在确认后尽快修复并发布说明。
