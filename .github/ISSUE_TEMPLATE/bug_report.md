---
name: Bug 反馈 / Bug Report
about: 报告程序异常、解析兼容性问题或界面 Bug
title: "[Bug]: "
labels: bug
assignees: ""
---

## 问题描述 / Description

请简明描述遇到的问题与预期行为。

## 运行环境 / Environment

- **操作系统 / OS**：（例如 Windows 11 / macOS 15 / Ubuntu 24.04）
- **Python 版本**：（例如 Python 3.10 / 3.12）
- **启动方式**：（例如 `启动 X Reply Scraper.bat` / `python run.py` / `uvicorn --reload`）
- **浏览器内核模式**：（Playwright Chromium / 本机 Chrome / Edge / CDP 接管）

## 抓取配置 / Scrape Config

- **抓取策略（strategy）**：`smart` / `scroll`
- **请求节奏（speed）**：`safe` / `balanced` / `fast`
- **最大深度（max_depth）**：
- **多排序合并（multi_ranking）**：是 / 否
- **包含折叠/垃圾回复（include_spam）**：是 / 否

## 复现步骤 / Steps to Reproduce

1. ...
2. ...
3. ...

## 脱敏日志 / Sanitized Logs

> ⚠️ 提交前请务必删除日志或 JSON 中可能包含的账号 Cookie（`auth_token`、`ct0`）、代理地址或个人隐私链接！

```text
请在此粘贴相关报错堆栈或界面日志……
```
