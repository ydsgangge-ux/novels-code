"""AI 先判意图、关键词只做提示。

回归背景（2026-12-14）：用户说“你帮我分析一下这个项目看看”，
`ANSWER_WORDS` 命中“分析一下”，被送进单轮问答；模型回一句
“好的，让我先看看”，问答路径不执行工具，于是 1 轮 0 工具结束。
"""

from __future__ import annotations

import pytest

from gangge.layer3_agent.loop import AgenticLoop, LoopConfig
from gangge.layer3_agent.tools.base import BaseTool, ToolResult
from gangge.layer3_agent.tools.registry import ToolRegistry
from gangge.layer4_permission.guard import PermissionDecision, PermissionGuard
from gangge.layer5_llm.base import Message, Role
from support.fake_llm import RecordingEmitter, ScriptedLLM, call, say

LONG_ANSWER = "看过了：项目入口在 app.py，配置在 config.py，测试在 tests/ 下面。" * 3


class StubTool(BaseTool):
    def __init__(self, name: str) -> None:
        self._name = name
        self.calls: list[dict] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"{self._name} stub"

    @property
    def input_schema(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> ToolResult:
        self.calls.append(kwargs)
        return ToolResult(output=f"{self._name} ok")


async def _allow(_request) -> PermissionDecision:
    return PermissionDecision.ALLOW


def _loop(tmp_path, llm, registry, *, enable_ai_intent: bool):
    loop = AgenticLoop(
        llm=llm,
        tools=registry,
        permission_guard=PermissionGuard(ask_callback=_allow),
        config=LoopConfig(
            workspace_dir=str(tmp_path),
            max_tool_rounds=4,
            enable_sliding_window=False,
            enable_summary_compression=False,
            enable_lazy_project_map=False,
            enable_tool_result_truncation=False,
            enable_ai_intent=enable_ai_intent,
        ),
    )
    emitter = RecordingEmitter()
    loop.set_stream_callback(emitter)
    return loop, emitter


def _registry(*names: str) -> ToolRegistry:
    registry = ToolRegistry()
    for name in names:
        registry.register(StubTool(name))
    return registry


@pytest.mark.asyncio
async def test_ai_can_override_keyword_and_analyze_project(tmp_path):
    """关键词说 answer，AI 判 task：要真的读文件，而不是空谈。"""
    llm = ScriptedLLM([
        say("task"),                       # 意图路由初判
        say("task"),                       # 与关键词 answer 冲突，复核仍判 task
        call("read_file", path="app.js"),  # 主循环：真的看
        say(LONG_ANSWER),
    ])
    loop, emitter = _loop(
        tmp_path, llm, _registry("read_file", "write_file", "bash"),
        enable_ai_intent=True,
    )

    result = await loop.run([Message(role=Role.USER, content="你帮我分析一下这个项目看看")])

    # 第一次请求是意图判定：没有工具，提示里带关键词。
    assert "意图分类器" in llm.systems[0]
    assert llm.tool_requests[0] == []
    assert "关键词提示" in llm.requests[0][-1].get_text()
    # 关键词说 answer、AI 说 task：复核一次，并告诉用户。
    assert llm.chat_calls == 2
    assert "AI 复核后判为 task" in emitter.text

    # 判定为 task 后走主循环，拿到完整工具面并执行了 read_file。
    assert result.completion_reason != "single_turn_answer"
    assert [e.tool_name for e in result.tool_executions] == ["read_file"]
    assert "write_file" in llm.tool_requests[2]
    assert result.final_response.startswith("看过了")


@pytest.mark.asyncio
async def test_ai_answer_keeps_single_turn_qa(tmp_path):
    """AI 也判 answer 时，仍然走只读单轮，不白跑工具。"""
    llm = ScriptedLLM([say("answer"), say(LONG_ANSWER)])
    loop, _emitter = _loop(
        tmp_path, llm, _registry("read_file", "write_file", "bash"),
        enable_ai_intent=True,
    )

    result = await loop.run([Message(role=Role.USER, content="解释一下这个项目为什么启动慢")])

    assert result.completion_reason == "single_turn_answer"
    assert "write_file" not in llm.tool_requests[1]
    assert "bash" not in llm.tool_requests[1]


@pytest.mark.asyncio
async def test_conflict_triggers_one_reminder_then_follows_ai(tmp_path):
    """关键词说 answer、AI 说 task：要把关键词摆出来让 AI 复核一次。"""
    llm = ScriptedLLM([
        say("task"),                       # 初判：与关键词冲突
        say("task"),                       # 复核：仍判 task
        call("read_file", path="app.js"),
        say(LONG_ANSWER),
    ])
    loop, emitter = _loop(
        tmp_path, llm, _registry("read_file", "write_file"),
        enable_ai_intent=True,
    )

    result = await loop.run([Message(role=Role.USER, content="你帮我分析一下这个项目看看")])

    # 两次意图请求：初判 + 复核；复核提示里必须带关键词结论。
    assert llm.chat_calls == 2
    assert "关键词提示认为这句话是 answer" in llm.requests[1][-1].get_text()
    assert "AI 复核后判为 task" in emitter.text
    assert [e.tool_name for e in result.tool_executions] == ["read_file"]


@pytest.mark.asyncio
async def test_conflict_can_flip_back_to_answer(tmp_path):
    """关键词说 task、AI 说 answer：复核后可以改回 answer。"""
    llm = ScriptedLLM([
        say("answer"),                     # 初判：与关键词 task 冲突
        say("answer"),                     # 复核：仍判 answer
        say(LONG_ANSWER),
    ])
    loop, emitter = _loop(
        tmp_path, llm, _registry("read_file", "write_file"),
        enable_ai_intent=True,
    )

    result = await loop.run([Message(role=Role.USER, content="帮我修复这个文件")])

    assert result.completion_reason == "single_turn_answer"
    assert "关键词提示认为这句话是 task" in llm.requests[1][-1].get_text()
    assert "AI 复核后判为 answer" in emitter.text


@pytest.mark.asyncio
async def test_invalid_ai_output_falls_back_to_keyword(tmp_path):
    """路由输出不是 answer/task 时，按关键词走，不把任务卡死。"""
    llm = ScriptedLLM([say("banana"), say(LONG_ANSWER)])
    loop, _emitter = _loop(
        tmp_path, llm, _registry("read_file"),
        enable_ai_intent=True,
    )

    result = await loop.run([Message(role=Role.USER, content="解释一下这个项目为什么启动慢")])

    assert result.completion_reason == "single_turn_answer"
    assert result.final_response.startswith("看过了")


@pytest.mark.asyncio
async def test_promise_to_look_falls_back_to_tool_loop(tmp_path):
    """问答路径只发一次请求；“让我先看看”不是答案，要转回工具循环。"""
    llm = ScriptedLLM([
        say("好的，让我先看看这个项目的整体结构。"),
        call("read_file", path="app.js"),
        say(LONG_ANSWER),
    ])
    loop, emitter = _loop(
        tmp_path, llm, _registry("read_file"),
        enable_ai_intent=False,
    )

    result = await loop.run([Message(role=Role.USER, content="解释一下这个项目为什么启动慢")])

    assert "↩️" in emitter.text
    assert [e.tool_name for e in result.tool_executions] == ["read_file"]
    assert result.final_response.startswith("看过了")
