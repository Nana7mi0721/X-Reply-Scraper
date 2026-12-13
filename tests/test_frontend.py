"""前端静态资源检查：XSS 防护与 JavaScript 语法。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

INDEX = Path(__file__).resolve().parent.parent / "static" / "index.html"


@pytest.fixture(scope="module")
def html() -> str:
    return INDEX.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def script(html: str) -> str:
    match = re.search(r"<script>(.*?)</script>", html, re.S)
    assert match, "index.html 中应当包含内联脚本"
    return match.group(1)


def test_index_html_exists(html: str):
    assert "<title>" in html
    assert 'id="log"' in html
    assert 'id="tree"' in html


def test_no_innerhtml_usage(html: str):
    """所有来自推文的文本都必须用 textContent 写入，防止 XSS。"""
    assert "innerHTML" not in html
    assert "outerHTML" not in html
    assert "insertAdjacentHTML" not in html
    assert "document.write" not in html


def test_links_are_https_only(script: str):
    """外链只允许 http/https，避免 javascript: 伪协议。"""
    assert "safeUrl" in script
    assert "/^https?:\\/\\//i.test(url)" in script


def test_links_are_set_via_property(html: str):
    """链接使用 a.href 属性赋值，并带 noopener。"""
    assert "link.href = url" in html
    assert 'rel = "noopener noreferrer"' in html


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 校验 JS 语法")
def test_inline_script_is_valid_javascript(script: str, tmp_path):
    """用 node --check 校验内联脚本语法。

    这类检查能挡住「在非 async 函数里使用 await」这类会让整页脚本静默失效的错误。
    """
    script_file = tmp_path / "index_inline.js"
    script_file.write_text(script, encoding="utf-8")
    result = subprocess.run(
        ["node", "--check", str(script_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"JavaScript 语法错误:\n{result.stderr}"
