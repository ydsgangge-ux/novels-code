"""只读并行子代理：并发、隔离、失败不互相拖累。"""

from __future__ import annotations

import pytest

from gangge.layer3_agent.tools.parallel_research import (
    ParallelResearchTool,
    _readonly_registry,
)
from support.fake_llm import ScriptedLLM, say


def _workspace(tmp_path):
    # 非空工作区：空目录会让主循环以为要“从零构建”，多催一轮。
    (tmp_path / "README.md").write_text("# demo\n", encoding="utf-8")
    return str(tmp_path)


def _long(text: str) -> str:
    """超过 100 字，避免主循环把“短文本 + 无工具”当成没动手而继续催。"""
    return text + "补充说明。" * 30


def _text_script(text: str) -> list:
    """子循环前两轮会被引导“去调工具”，脚本要准备三次文本回复。"""
    return [say(_long(text)) for _ in range(3)]


@pytest.mark.asyncio
async def test_parallel_tasks_return_both_summaries(tmp_path):
    scripts = [
        _text_script("前端路由在 web/server.py"),
        _text_script("鉴权在 permission/guard.py"),
    ]
    calls = {"n": 0}

    def factory():
        index = calls["n"]
        calls["n"] += 1
        return ScriptedLLM(scripts[index] if index < len(scripts) else _text_script("ok"))

    progress: list[str] = []
    tool = ParallelResearchTool(
        workspace=_workspace(tmp_path),
        llm_factory=factory,
        progress=progress.append,
    )
    result = await tool.execute(
        tasks=[
            {"title": "前端路由", "prompt": "路由注册在哪？", "paths": ["web"]},
            {"title": "后端鉴权", "prompt": "权限检查在哪？", "paths": ["permission"]},
        ],
        max_rounds=3,
    )

    assert not result.is_error
    assert "前端路由在 web/server.py" in result.output
    assert "鉴权在 permission/guard.py" in result.output
    assert len(result.metadata["subagents"]) == 2
    assert any("开始" in line for line in progress)
    assert any("完成" in line for line in progress)


@pytest.mark.asyncio
async def test_one_failure_does_not_kill_the_other(tmp_path):
    calls = {"n": 0}

    def factory():
        index = calls["n"]
        calls["n"] += 1
        if index == 0:
            return ScriptedLLM([], fail_with=RuntimeError("boom"))
        return ScriptedLLM(_text_script("另一个子代理正常完成"))

    tool = ParallelResearchTool(workspace=_workspace(tmp_path), llm_factory=factory)
    result = await tool.execute(
        tasks=[
            {"title": "会失败", "prompt": "x"},
            {"title": "会成功", "prompt": "y"},
        ],
        max_rounds=3,
    )

    assert not result.is_error  # 整组不算失败，失败写进摘要
    statuses = sorted(item["status"] for item in result.metadata["subagents"])
    assert statuses == ["error", "ok"]
    assert "另一个子代理正常完成" in result.output


@pytest.mark.asyncio
async def test_single_task_is_rejected(tmp_path):
    tool = ParallelResearchTool(workspace=_workspace(tmp_path))
    result = await tool.execute(tasks=[{"title": "只有一个", "prompt": "x"}])

    assert result.is_error
    assert "2–4" in result.output


def test_child_registry_is_read_only(tmp_path):
    registry = _readonly_registry(_workspace(tmp_path))
    names = {tool.name for tool in registry.list_tools()}

    assert "read_file" in names
    assert "find_symbol" in names
    assert "write_file" not in names
    assert "edit_file" not in names
    assert "apply_patch" not in names
    assert "bash" not in names
    # tool_search 是揭示写工具的逃生口，子代理不能有
    assert "tool_search" not in names

    visible = {d.name for d in registry.get_definitions(phase=1)}
    assert "find_symbol" in visible, "符号工具要显式揭示，否则子代理只剩 grep"
    assert "web_search" in visible


@pytest.mark.asyncio
async def test_child_leaves_no_files_in_workspace(tmp_path):
    workspace = _workspace(tmp_path)
    tool = ParallelResearchTool(
        workspace=workspace,
        llm_factory=lambda: ScriptedLLM(_text_script("只读调查完成")),
    )
    await tool.execute(
        tasks=[{"title": "a", "prompt": "x"}, {"title": "b", "prompt": "y"}],
        max_rounds=3,
    )

    assert not (tmp_path / ".gangge").exists(), "只读子代理不能写 memory bank / 检查点"


@pytest.mark.asyncio
async def test_parent_cancel_prevents_starting_children(tmp_path):
    tool = ParallelResearchTool(
        workspace=_workspace(tmp_path),
        cancel_check=lambda: True,
    )
    result = await tool.execute(
        tasks=[{"title": "a", "prompt": "x"}, {"title": "b", "prompt": "y"}],
    )

    assert result.is_error
    assert "已取消" in result.output
