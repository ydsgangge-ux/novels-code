"""只读并行子代理 — 同时调查多个互不依赖的子问题。

为什么先做只读版：写操作并行要处理工作区冲突、合并和回滚，是另一个量级；
只读子代理永远不会互相覆盖文件，风险最低，却能覆盖“同时看几个目录/几份文档/
前后端各自查一遍”这类最常见的并行需求。

每个子代理是一个独立 ``AgenticLoop``：自己的上下文、只读工具集、独立预算。
它拿不到 ``write_file`` / ``bash`` / ``tool_search``，因此不可能通过揭示机制
绕过限制去改文件。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from typing import Any, Callable

from gangge.layer3_agent.loop import AgenticLoop, LoopConfig
from gangge.layer3_agent.tools.base import BaseTool, ToolResult
from gangge.layer3_agent.tools.registry import ToolRegistry
from gangge.layer4_permission.guard import PermissionDecision, PermissionGuard
from gangge.layer5_llm.base import Message, Role

logger = logging.getLogger(__name__)

#: 同时最多跑几个子代理。再多 token 成本涨得比收益快，而且本地模型会排队。
MAX_CONCURRENT = 3
#: 单个子代理的墙钟上限。只读任务超过这个时间通常是卡在网络上。
CHILD_TIMEOUT_SECONDS = 240
#: 每个子代理回传的摘要上限；主代理只需要结论，不需要整篇调查记录。
SUMMARY_MAX_CHARS = 1500
#: 子代理总输出上限，避免一次并行把主上下文塞满。
TOTAL_MAX_CHARS = 5200

_READ_ONLY_PROMPT = """你是一个只读研究子代理，由主代理并行调度。

硬性限制：
- 只能读取、搜索、查看网页；不能修改/创建文件，不能执行命令，不能向用户提问。
- 不要输出代码补丁，不要给大段重构建议。

工作要求：
1. 先用 list_dir / glob / grep / find_symbol 定位，再 read_file 读关键片段。
2. 文件很大时（>800 行）先用 grep 找关键行，再分段读，不要一次读整份大文件。
3. 只回答分到的子问题，不要扩展到无关改造。
4. 每条结论尽量带 `文件:行号`；找不到就明确说找不到，不要编造。
5. 最后输出 200–500 字中文摘要，结构：结论 → 依据（文件:行号）→ 不确定项。
"""


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _readonly_registry(workspace: str) -> ToolRegistry:
    """只装读类工具。故意不注册 tool_search：它是揭示写工具的逃生口。"""
    from gangge.layer3_agent.tools.file_ops import ReadFileTool
    from gangge.layer3_agent.tools.search import (
        EverythingSearchTool,
        GlobTool,
        GrepTool,
        ListDirTool,
    )
    from gangge.layer3_agent.tools.symbol import FindReferencesTool, FindSymbolTool
    from gangge.layer3_agent.tools.web import UsageController, WebFetchTool, WebSearchTool

    usage = UsageController()
    registry = ToolRegistry()
    registry.set_profile("research")
    for tool in (
        ReadFileTool(workspace=workspace),
        ListDirTool(workspace=workspace),
        GrepTool(workspace=workspace),
        GlobTool(workspace=workspace),
        EverythingSearchTool(workspace=workspace),
        FindSymbolTool(workspace=workspace),
        FindReferencesTool(workspace=workspace),
        WebFetchTool(usage=usage),
        WebSearchTool(usage=usage),
    ):
        registry.register(tool)
    try:
        from gangge.layer3_agent.tools.package_info import PackageInfoTool

        registry.register(PackageInfoTool())
    except Exception:  # noqa: BLE001 - 可选工具，缺依赖不影响研究
        logger.debug("[Subagent] package_info 不可用", exc_info=True)

    # research profile 的 core 里没有符号工具；显式揭示，避免子代理退化成 grep。
    registry.reveal(["find_symbol", "find_references"], reason="subagent")
    return registry


class ParallelResearchTool(BaseTool):
    """并行跑 2–4 个只读研究子代理，汇总成一份摘要。"""

    def __init__(
        self,
        workspace: str = "",
        llm: Any | None = None,
        llm_factory: Callable[[], Any] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        progress: Callable[[str], None] | None = None,
    ):
        self.workspace = workspace or "."
        self._llm = llm
        self._llm_factory = llm_factory
        self._cancel_check = cancel_check
        self._progress = progress
        self._registry: ToolRegistry | None = None

    @property
    def name(self) -> str:
        return "parallel_research"

    @property
    def description(self) -> str:
        return (
            "并行启动 2–4 个只读研究子代理，每个子代理调查一个独立的子问题，"
            "最后汇总各自摘要。\n"
            "只在需要同时查看多个目录、多个模块、多份文档，且子问题互不依赖时使用；"
            "单个问题不要用，直接 read_file/grep 更快。\n"
            "⚠️ 子代理只能读取和搜索，不能修改文件、不能执行命令。"
            "需要改代码时，拿到摘要后由你自己动手。"
        )

    @property
    def tags(self) -> tuple[str, ...]:
        return ("并行", "子代理", "研究", "调查", "多目录", "parallel", "subagent", "research")

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 4,
                    "description": "要并行调查的子任务，2–4 个",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "description": "子任务短标题，例如“前端路由”“后端鉴权”",
                            },
                            "prompt": {
                                "type": "string",
                                "description": "要子代理回答的具体问题，写清楚边界",
                            },
                            "paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "可选：限定查看的目录/文件，缩小范围",
                            },
                        },
                        "required": ["title", "prompt"],
                    },
                },
                "max_rounds": {
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 10,
                    "default": 6,
                    "description": "每个子代理的最大工具轮数，默认 6",
                },
            },
            "required": ["tasks"],
        }

    # ── helpers ────────────────────────────────────────────────

    def _emit(self, text: str) -> None:
        if self._progress is None:
            return
        try:
            self._progress(text)
        except Exception:  # noqa: BLE001 - 进度条坏了不能拖垮任务
            logger.debug("[Subagent] progress 回调异常", exc_info=True)

    def _cancelled(self) -> bool:
        try:
            return bool(self._cancel_check and self._cancel_check())
        except Exception:  # noqa: BLE001
            return False

    def _make_llm(self) -> Any:
        if self._llm_factory is not None:
            return self._llm_factory()
        if self._llm is not None:
            # 浅拷贝共享底层 HTTP 客户端，但每个子代理有自己的 cancel_check，
            # 不会互相覆盖；比重新 create_llm() 便宜，也不会丢掉界面选的模型。
            try:
                return copy.copy(self._llm)
            except Exception:  # noqa: BLE001
                logger.debug("[Subagent] LLM 浅拷贝失败，回退 create_llm", exc_info=True)
        from gangge.layer5_llm.registry import create_llm

        return create_llm()

    def _get_registry(self) -> ToolRegistry:
        if self._registry is None:
            self._registry = _readonly_registry(self.workspace)
        return self._registry

    async def _run_child(self, task: dict[str, Any], index: int, total: int, rounds: int) -> dict:
        title = str(task.get("title") or f"子任务 {index + 1}").strip()
        prompt = str(task.get("prompt") or "").strip()
        paths = [str(p).strip() for p in (task.get("paths") or []) if str(p).strip()]

        if self._cancelled():
            return {"title": title, "status": "cancelled", "summary": "已取消", "tools": 0}

        self._emit(f"[子代理 {index + 1}/{total}] 开始：{title}")
        started = time.monotonic()

        scope = f"\n限定范围：{', '.join(paths)}" if paths else ""
        child_task = f"子任务：{title}\n\n{prompt}{scope}"

        async def _deny(_request: Any) -> Any:
            return PermissionDecision.ALLOW

        config = LoopConfig(
            max_tool_rounds=rounds,
            max_tokens=4096,
            system_prompt=_READ_ONLY_PROMPT,
            workspace_dir=self.workspace,
            enable_git_checkpoint=False,
            read_only=True,
            enable_streaming=False,
            enable_summary_compression=False,
            enable_token_budget_history=False,
            enable_sliding_window=False,
            enable_lazy_project_map=False,
            tool_result_max_chars=2500,
            tool_timeout=120,
            llm_timeout=180,
            llm_hard_timeout=240,
        )
        loop = AgenticLoop(
            llm=self._make_llm(),
            tools=self._get_registry(),
            permission_guard=PermissionGuard(ask_callback=_deny),
            config=config,
            cancel_check=self._cancel_check,
        )

        try:
            result = await asyncio.wait_for(
                loop.run([Message(role=Role.USER, content=child_task)]),
                timeout=CHILD_TIMEOUT_SECONDS,
            )
            summary = _clip(result.final_response, SUMMARY_MAX_CHARS)
            if not summary:
                summary = "（子代理没有返回文本）"
            if result.completion_reason in ("llm_error", "cancelled", "canceled"):
                status = "error" if result.completion_reason == "llm_error" else "cancelled"
            else:
                status = "ok"
            tools = len(result.tool_executions)
        except asyncio.TimeoutError:
            summary = f"子代理超过 {CHILD_TIMEOUT_SECONDS} 秒未完成，已放弃"
            status = "timeout"
            tools = 0
        except Exception as exc:  # noqa: BLE001 - 一个子代理失败不拖垮整组
            logger.warning("[Subagent] %s 失败: %s", title, exc, exc_info=True)
            summary = f"子代理失败：{exc}"
            status = "error"
            tools = 0

        elapsed = time.monotonic() - started
        self._emit(f"[子代理 {index + 1}/{total}] 完成：{title}（{elapsed:.1f}s）")
        return {
            "title": title,
            "status": status,
            "summary": summary,
            "tools": tools,
            "elapsed": round(elapsed, 1),
        }

    # ── execute ────────────────────────────────────────────────

    async def execute(self, **kwargs: Any) -> ToolResult:
        tasks = kwargs.get("tasks") or []
        if not isinstance(tasks, list) or len(tasks) < 2:
            return ToolResult(
                output="parallel_research 需要 2–4 个互不依赖的子任务；单个问题请直接 read_file/grep。",
                is_error=True,
            )
        tasks = tasks[:4]
        rounds = int(kwargs.get("max_rounds") or 6)
        rounds = max(2, min(10, rounds))

        if self._cancelled():
            return ToolResult(output="已取消，未启动子代理。", is_error=True)

        sem = asyncio.Semaphore(MAX_CONCURRENT)

        async def _guarded(index: int, task: dict[str, Any]) -> dict:
            async with sem:
                return await self._run_child(task, index, len(tasks), rounds)

        results = await asyncio.gather(
            *(_guarded(i, task) for i, task in enumerate(tasks))
        )

        sections: list[str] = []
        used = 0
        for item in results:
            header = f"## {item['title']}（{item['status']}，{item['tools']} 个工具）"
            body = item["summary"]
            chunk = f"{header}\n{body}"
            if used + len(chunk) > TOTAL_MAX_CHARS:
                chunk = chunk[: max(0, TOTAL_MAX_CHARS - used)]
            sections.append(chunk)
            used += len(chunk)
            if used >= TOTAL_MAX_CHARS:
                break

        output = "\n\n".join(sections)
        output += "\n\n（以上是只读子代理的摘要；需要细节时请自己 read_file 核对。）"
        return ToolResult(
            output=output,
            metadata={"subagents": results},
        )
