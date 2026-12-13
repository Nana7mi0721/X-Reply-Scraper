"""pytest 共享夹具。"""

import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """隔离输出目录并重置任务管理器的 TestClient。"""
    from app import main as main_module

    outputs = tmp_path / "outputs"
    outputs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(main_module.config, "OUTPUTS_DIR", outputs)
    main_module.manager.tasks.clear()
    main_module.manager.order.clear()
    with TestClient(main_module.app) as test_client:
        yield test_client
    main_module.manager.tasks.clear()
    main_module.manager.order.clear()


@pytest.fixture()
def idle_scraper(monkeypatch):
    """用空闲任务替换真实抓取，避免测试启动浏览器。"""
    from app import main as main_module

    async def fake_run(task):
        await asyncio.sleep(3600)

    monkeypatch.setattr(main_module, "_run_scrape", fake_run)
