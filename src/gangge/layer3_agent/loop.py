"""Agentic Loop — the core engine of the AI assistant.

Implements the Plan & Execute pattern:
1. Send messages to LLM
2. If tool_use → check permission → execute → add result → loop
3. If end_turn → return final response
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Awaitable

from gangge.layer3_agent.tools.registry import ToolRegistry
from gangge.layer3_agent.tools.base import ToolResult
from gangge.layer3_agent.prompts.system import (
    build_system_prompt,
    build_dynamic_state_text,
    build_qa_system_prompt,
    detect_empty_workspace,
)
from gangge.layer3_agent.progress_emitter import ProgressEmitter, EventType
from gangge.runtime.intent import READ_ONLY_TOOLS
from gangge.runtime.intent import (
    AI_INTENT_SYSTEM_PROMPT,
    AI_INTENT_SYSTEM_PROMPT_EN,
    keyword_hint,
    parse_ai_intent,
)
from gangge.runtime.intent import last_user_text as _last_user_text
from gangge.i18n import t, tr_ui
from gangge.layer4_tools.mcp_client import MCPClientManager
from gangge.layer4_permission.guard import (
    PermissionGuard,
    PermissionDecision,
    PermissionRequest,
)
from gangge.layer5_llm.base import (
    BaseLLM,
    ContentBlock,
    ContentType,
    LLMResponse,
    Message,
    Role,
)

logger = logging.getLogger(__name__)


class TurnBuffer:
    """
    方案C：单轮对话暂存区。
    收集 LLM 文字输出、tool_use、tool_result，
    聚合成标准 LLM 消息格式供存入 DB。
    """

    def __init__(self):
        self.text_parts: list[str] = []
        self.tool_uses: list[dict] = []
        self.tool_results: list[dict] = []

    def add_text(self, text: str):
        self.text_parts.append(text)

    def add_tool_use(self, tool_use_id: str, tool_name: str, tool_input: dict):
        self.tool_uses.append({
            "type": "tool_use",
            "id": tool_use_id,
            "name": tool_name,
            "input": tool_input,
        })

    def add_tool_result(self, tool_use_id: str, output: str, is_error: bool = False):
        self.tool_results.append({
            "role": "tool",
            "tool_use_id": tool_use_id,
            "content": output,
            "is_error": is_error,
        })

    def to_db_messages(self) -> list[dict]:
        """聚合成标准 LLM 消息格式。"""
        content = []
        full_text = "".join(self.text_parts).strip()
        if full_text:
            content.append({"type": "text", "text": full_text})
        content.extend(self.tool_uses)

        messages = []
        if content:
            messages.append({"role": "assistant", "content": content})
        messages.extend(self.tool_results)
        return messages

    def is_empty(self) -> bool:
        return not self.text_parts and not self.tool_uses and not self.tool_results


# ── Verification detection ───────────────────────────────────────────────
# "跑过一次 bash" 不等于"验证过"：`bash ls` 也能让 verified_after_write 为真。
# 这里按命令内容判定，避免弱模型用无意义命令冒充"已验证"。
_VERIFY_CMD_RE = re.compile(
    r"(?:^|[\s;&|])(?:"
    r"pytest|py\.test|unittest|-m\s+(?:py_compile|compileall|pytest|unittest|mypy|ruff)|"
    r"ruff\s+check|pyright|mypy|tsc|eslint|"
    r"npm\s+(?:run\s+)?test|yarn\s+test|pnpm\s+(?:run\s+)?test|"
    r"go\s+(?:test|vet|build)|cargo\s+(?:test|check|build)|"
    r"make\s+(?:test|check)|tox"
    r")",
    re.IGNORECASE,
)

#: 这两个工具本身就是验证动作，``bash`` 则要看命令内容。
_VERIFY_TOOLS = ("lint_check", "run_tests")


def is_verification_command(command: str) -> bool:
    """这条 shell 命令算不算"验证"（测试 / 编译 / 静态检查）？"""
    return bool(_VERIFY_CMD_RE.search(command or ""))


def _first_user_text(messages: Any) -> str:
    """取第一条用户消息的纯文本（整个会话最初的任务）。

    末条消息只是"这次要做什么"，单独拿它当任务标题，就会出现
    "把按钮改蓝"成为整个任务提交信息的情况。
    """
    for msg in messages or []:
        if getattr(msg, "role", None) != Role.USER:
            continue
        getter = getattr(msg, "get_text", None)
        text = str(getter() if callable(getter) else getattr(msg, "content", "") or "").strip()
        if not text or text.startswith("[系统提示]") or text.startswith("##"):
            continue
        return text
    return ""


def describe_verification(tool: str, arguments: dict[str, Any] | None) -> str:
    """一句话描述这次验证用的是什么，供动态状态注入。"""
    args = arguments or {}
    detail = str(args.get("command") or args.get("path") or args.get("pattern") or "")
    detail = " ".join(detail.split())
    if len(detail) > 80:
        detail = detail[:77] + "..."
    return f"`{tool} {detail}`".replace(" `", " `").strip()


def thinking_carryover_note(response: Any, max_chars: int = 1200) -> str:
    """把"只思考、没行动"那一轮的 reasoning 压成一条可回传的笔记。

    为什么需要它：reasoning 按协议不能回放（``openai_compat`` 只回传正文），
    所以一轮"想了 8 万字、既没正文也没工具调用"的回复，在下一轮请求里就只剩
    一条空的 assistant 消息。模型等于失忆，只能把同一段分析从头再推一遍——
    实测连续三轮各 8 万字符，而且这部分的 token 照常计费。

    这里取头部（任务复述）和尾部（收敛后的结论/下一步），中间标注省略。只在
    **没有任何工具调用**的轮次使用：正常轮次的结论已经通过工具参数落账，再回放
    一遍反而会让模型以为自己已经做过了。
    """
    blocks = getattr(response, "content", None) or []
    raw = "\n".join(
        block.text.strip()
        for block in blocks
        if getattr(block, "type", None) == ContentType.THINKING
        and getattr(block, "text", "")
    ).strip()
    if not raw:
        return ""

    limit = max(200, int(max_chars or 1200))
    if len(raw) > limit:
        head_len = limit // 4
        tail_len = limit - head_len
        head = raw[:head_len].strip()
        tail = raw[-tail_len:].strip()
        omitted = len(raw) - len(head) - len(tail)
        body = f"{head}\n…（中间省略 {omitted} 字符）…\n{tail}"
    else:
        body = raw

    return (
        "【上一轮你的分析笔记（只思考、未执行；过长已截断）】\n"
        f"{body}\n"
        "【这段分析已经在这里了，不要再从头推导；直接调用工具执行下一步。】"
    )


def _reasoning_text(response: Any) -> str:
    """取一轮回复里的 reasoning 正文（可能为空）。"""
    blocks = getattr(response, "content", None) or []
    return "\n".join(
        block.text.strip()
        for block in blocks
        if getattr(block, "type", None) == ContentType.THINKING
        and getattr(block, "text", "")
    ).strip()


def reasoning_repeats_itself(text: str) -> bool:
    """单轮内部就在复读：同一句出现多次，或唯一句占比过低。

    实测 GLM-4.7-flash 会在一轮里把"我注意到转换过程中存在一些微妙的细节…"
    这样的四句话原样重写十几遍，长度不算大，但一句新内容都没有。
    """
    raw = (text or "").strip()
    if len(raw) < 600:
        return False
    parts = [
        p.strip()
        for p in re.split(r"[。！？!?\n]+", raw)
        if len(p.strip()) >= 12
    ]
    if len(parts) < 6:
        return False
    counts: dict[str, int] = {}
    for part in parts:
        key = part[:60]
        counts[key] = counts.get(key, 0) + 1
    if max(counts.values()) >= 3:
        return True
    return len(counts) / len(parts) <= 0.35


def reasoning_is_looping(prev: str, cur: str) -> bool:
    """两轮推理是不是在绕同一段话，而不是往前推进。

    弱模型（实测 GLM-4.7-flash）会把同一段分析反复重写：长度从 3 万涨到
    11 万字符，结论一个字没变。它每轮都在"重新发现"同一个 KeyError。
    按句子集合算重合度，比整段比较更稳——模型会换几个字，但句子几乎一样。
    """
    a = " ".join((prev or "").split())
    b = " ".join((cur or "").split())
    if len(a) < 800 or len(b) < 800:
        return False

    def sentences(text: str) -> set[str]:
        parts = re.split(r"[。！？!?\n]+", text)
        return {p.strip()[:60] for p in parts if len(p.strip()) >= 12}

    sa, sb = sentences(a), sentences(b)
    if not sa or not sb:
        return False
    overlap = len(sa & sb) / max(1, len(sa | sb))
    return overlap >= 0.6


def _with_thinking_note(prompt: str, note: str) -> str:
    """把分析笔记拼在指令前面；没有笔记时原样返回。"""
    if not note:
        return prompt
    return f"{note}\n\n{prompt}"


#: 从被截断的中段里"抢救"出来的行：报错、失败用例、编译器诊断。
#: 只认明确的错误标记——``line 12`` 这种太泛，会把正常代码行也算进来。
_ERROR_LINE_RE = re.compile(
    r"(Traceback|FAILED|FATAL|✗|❌|File \"|"
    r"[A-Za-z_]{2,}(?:Error|Exception)\b|"                       # ValueError / JSONDecodeError
    r"(?<![A-Za-z])(?:error|errors|Error|ERROR|Exception|exception|failed|失败|异常)\b|"
    r"[EWF]\d{3}\b|TS\d+\b|:\d+:\s*(?:error|warning))"
)


#: 压缩"被重读取代"的旧读取结果时，用它抽出文件里定义了哪些函数/类，
#: 作为替代正文的"目录"保留下来（见 AgenticLoop._symbol_outline）。
_SYMBOL_RE = re.compile(
    r"^[ \t]*(?:export\s+|pub(?:\([^)]*\))?\s+|async\s+|static\s+|public\s+|"
    r"private\s+|protected\s+|final\s+|abstract\s+)*"
    r"(?:def|fn|class|struct|interface|enum|trait|impl|function|type)\s+"
    r"([A-Za-z_$][\w$]*)",
    re.MULTILINE,
)

#: progress.md 里“已完成的文件”条目：  - [x] `main.py` [write_file, 第9轮]
_PROGRESS_FILE_RE = re.compile(r"^- \[x\] `([^`]+)`")


def read_progress_files(progress_file: Path, workspace: Path) -> dict[str, dict]:
    """从已有 progress.md 读回“已完成的文件”。

    桌面端每次任务都用磁盘重建 file_registry，上一轮写过的文件因此丢掉
    ``last_action``：于是“继续”时“上次的产出”是空的，progress.md 的
    “已完成的文件”也只剩本轮动过的文件。继续的任务要把这份产出接回来。
    """
    try:
        text = progress_file.read_text(encoding="utf-8")
    except OSError:
        return {}
    found: dict[str, dict] = {}
    in_section = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("### "):
            in_section = "已完成的文件" in line
            continue
        if not in_section:
            continue
        match = _PROGRESS_FILE_RE.match(line)
        if not match:
            continue
        rel = match.group(1)
        if not (workspace / rel).is_file():
            continue
        round_match = re.search(r"第(\d+)轮", line)
        found[rel] = {
            "last_action": "write_file",
            "round": int(round_match.group(1)) if round_match else "?",
        }
    return found


def _error_lines(text: str, budget: int) -> str:
    """挑出报错行，最多占 ``budget`` 个字符。"""
    if not text or budget <= 0:
        return ""
    picked = [ln.strip() for ln in text.splitlines() if _ERROR_LINE_RE.search(ln)]
    if not picked:
        return ""
    out: list[str] = []
    used = 0
    for line in picked[:40]:
        line = line[:300]
        if used + len(line) > budget:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


#: 模型在"想调工具但没有工具"时会把这些标签写进正文。它们不是答案，
#: 原样交给用户就是 2026-11-23 那三轮看到的一坨 XML。
_PSEUDO_TOOL_CALL_MARKERS = (
    "<tool_call>",
    "</tool_call>",
    "<function=",
    "<parameter=",
    '"tool_calls"',
    '"tool_call"',
)


def looks_like_pseudo_tool_call(text: str) -> bool:
    """正文里是不是伪装成答案的工具调用。"""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _PSEUDO_TOOL_CALL_MARKERS)


CONTINUE_KEYWORDS = ("继续", "接着做", "继续做", "continue", "go on", "keep going")


def is_continue_text(text: str) -> bool:
    """用户这句话是不是在说“继续”。GUI 和 loop 共用同一套判定。"""
    lowered = (text or "").lower()
    return any(kw in lowered for kw in CONTINUE_KEYWORDS)


def _retry_after_seconds(exc: Exception) -> int | None:
    """从 429 响应头里取 ``Retry-After``（秒）；拿不到就返回 None。"""
    try:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) or {}
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw is None:
            return None
        # 可能是秒数，也可能是 HTTP 日期；日期形式交给退避表处理
        return max(1, min(300, int(float(str(raw).strip()))))
    except Exception:
        return None


def usage_totals(usage: Any) -> dict[str, int]:
    """把适配器的 usage 归一化成 ``{"input": …, "output": …}``。

    适配器统一用 ``input_tokens/output_tokens``（和 Anthropic 一致），而
    ``LoopResult.total_tokens`` 与桌面端读的是 ``input/output``。问答路径以前
    直接把原始 dict 塞进去，界面就一直显示"输入=0, 输出=0"。
    """
    data = usage if isinstance(usage, dict) else {}
    out = {
        "input": int(data.get("input", data.get("input_tokens", 0)) or 0),
        "output": int(data.get("output", data.get("output_tokens", 0)) or 0),
    }
    # 其中命中缓存的部分。有它才能按缓存价（便宜 10~50 倍）算费用，
    # 不然整段按正价算，成本会高估一个量级。只在真有命中时带这个键，
    # 免得没缓存的 provider 平白多出一个恒为 0 的字段。
    cached = int(data.get("cached", data.get("cached_input_tokens", 0)) or 0)
    if cached:
        out["cached"] = cached
    return out


@dataclass
class LoopConfig:
    """Configuration for the agentic loop."""

    max_tool_rounds: int = 30        # Max tool-call iterations (可在 .env 中通过 MAX_ROUNDS 覆盖)
    llm_timeout: float = float(os.environ.get("LLM_TIMEOUT", "600"))  # LLM response timeout in seconds (本地模型/思考型模型可能较慢，可通过 LLM_TIMEOUT 覆盖)
    # 单次 LLM 调用的硬上限。真正判定"卡住"的是 adapter 的流式看门狗（首包 /
    # chunk 间隔）；这里只是兜底，所以给一个远大于它的值。可用 LLM_HARD_TIMEOUT 覆盖。
    llm_hard_timeout: float = float(os.environ.get("LLM_HARD_TIMEOUT", "3600") or 3600)
    max_tokens: int = 8192
    system_prompt: str = ""
    workspace_dir: str = "."
    project_context: str = ""
    plan_mode: bool = False
    #: 只读子代理不需要 shadow git 检查点；关掉能避免多个子代理同时
    #: 在同一个工作区 init/commit 而互相抢锁。
    enable_git_checkpoint: bool = True
    #: 只读模式：不写 memory bank / progress / changelog / 文件清单。
    #: 子代理靠它保证“只读”不是只靠工具白名单。
    read_only: bool = False

    #: 让模型先判断"这句是问答还是要动手"，关键词只作为提示；两者冲突时
    #: 再问一次模型复核。默认关闭：单测和子代理不需要多付一次很短的请求。
    enable_ai_intent: bool = False

    # ── Project map: file index injected into system prompt ──
    project_map: str = ""

    # ── Symbol table & dependency graph from repo_index ──
    symbol_table: str = ""
    dep_graph_summary: str = ""

    # ── File registry: tracks all file modifications ──
    file_registry: dict[str, dict] = field(default_factory=dict)
    # {"src/main.py": {"classes":["App"],"functions":["main"],"last_action":"write","round":5}}

    # ── Summary compression: auto-compress old rounds ──
    enable_summary_compression: bool = True
    summary_compression_interval: int = 5  # every N rounds

    # 压缩触发线：按"上一次请求实际占了窗口多少"。不能用 92%——128K 窗口下那只
    # 剩约 10K，而下一轮还要输出 max_tokens 并接住新的工具结果，很容易顶到边上。
    # 80% 大约留出 25K。可用 COMPRESSION_THRESHOLD 覆盖。
    compression_threshold: float = float(
        os.environ.get("COMPRESSION_THRESHOLD", "0.80") or 0.80
    )

    # ── Token-budget history（推荐）：高水位才压缩 ──
    # 每轮裁剪/回缩都会改写历史前缀，让 prompt cache 失效；而命中价通常
    # 只有未命中的 1/20–1/50。保留稳定的前缀（哪怕原始 prompt 更大）
    # 比"每轮少发一点"更便宜。超过高水位时一次裁到低水位。
    enable_token_budget_history: bool = os.environ.get(
        "TOKEN_BUDGET_HISTORY", "1"
    ).strip().lower() not in ("0", "false", "off", "no")
    history_high_water_tokens: int = int(
        os.environ.get("HISTORY_HIGH_WATER_TOKENS", "120000") or 120000
    )
    history_low_water_tokens: int = int(
        os.environ.get("HISTORY_LOW_WATER_TOKENS", "60000") or 60000
    )
    #: 距上一轮超过这么久，前缀缓存多半已过期；这一轮做一次免费瘦身
    #: （只回缩写入正文，不调 LLM），把必然未命中的 prompt 变小。
    cache_ttl_seconds: int = int(os.environ.get("CACHE_TTL_SECONDS", "600") or 600)

    # ── Sliding window: keep only recent N rounds, discard older ──
    enable_sliding_window: bool = True
    # only keep recent N user/assistant pairs（可用 MAX_HISTORY_ROUNDS 覆盖）
    max_history_rounds: int = int(os.environ.get("MAX_HISTORY_ROUNDS", "6") or 6)

    # ── Tool result truncation ──
    enable_tool_result_truncation: bool = True
    # 单条工具输出保留的字符上限（可用 TOOL_RESULT_MAX_CHARS 覆盖）
    tool_result_max_chars: int = int(os.environ.get("TOOL_RESULT_MAX_CHARS", "6000") or 6000)

    # ── 单个工具的执行上限 ──
    # 工具自己超时是一回事，"工具卡住根本不返回"是另一回事（MCP 阻塞、
    # 进程挂起、前台服务器）。外层兜底：到点就放弃并让 turn 收尾，
    # 否则整个任务会一直显示"运行中"，用户只能关程序。
    tool_timeout: float = float(os.environ.get("TOOL_TIMEOUT", "900") or 900)

    # ── Tool-call argument trimming ──
    # write_file 的正文跟随着 assistant 消息留在历史里，之后每次请求都会重发。
    # 文件已经落盘、工具结果也确认过，旧副本纯粹重复计费，read_file 可以取回。
    enable_tool_use_arg_trim: bool = True
    tool_use_arg_max_chars: int = int(os.environ.get("TOOL_USE_ARG_MAX_CHARS", "2000") or 2000)
    # 最近几轮不动：模型可能正基于刚写的内容继续编辑
    tool_use_arg_keep_rounds: int = 2

    # ── Idle round (thinking without action) ──
    # reasoning 按协议不回传（见 openai_compat 的注释），所以"只想不做"的那一轮
    # 在下一轮上下文里什么都不剩，模型会把同一段分析从头再推一遍。实测连续
    # 三轮各 8 万字符，占了全部输出 token 的一半以上。
    #
    # 处理：把这一轮思考的"头部（任务复述）+ 尾部（结论/下一步）"压成一条
    # user 消息注入，让下一轮基于它继续；同时限制连续空转次数，避免无限重想。
    enable_thinking_carryover: bool = os.environ.get(
        "THINKING_CARRYOVER", "1"
    ).strip().lower() not in ("0", "false", "off", "no")
    thinking_carryover_max_chars: int = int(
        os.environ.get("THINKING_CARRYOVER_MAX_CHARS", "1200") or 1200
    )
    #: 连续多少轮"只思考、不调工具"后收尾（可在 .env 用 MAX_IDLE_ROUNDS 覆盖）。
    max_idle_rounds: int = int(os.environ.get("MAX_IDLE_ROUNDS", "2") or 2)

    # ── Lazy project map: only inject full index on first round ──
    enable_lazy_project_map: bool = True

    # ── Memory Bank: project-level progress tracking ──
    memory_bank_progress: str = ""
    memory_bank_changelog: str = ""
    memory_bank_decisions: str = ""

    # ── .ganggerules: project-specific rules ──
    ganggerules: str = ""

    # ── ask_user callback: pause loop and wait for user input ──
    ask_user_callback: Callable[[str], Awaitable[str]] | None = None

    # ── Streaming: forward model deltas to the UI as they arrive ──
    # Off only for hosts that cannot render partial output (or adapters that do
    # not support it — those fall back to a single shot automatically).
    enable_streaming: bool = True


@dataclass
class ToolExecution:
    """Record of a single tool execution."""

    tool_name: str
    input: dict[str, Any]
    output: str
    is_error: bool = False
    permission: str = ""  # "auto" | "allowed" | "denied"
    metadata: dict[str, Any] = field(default_factory=dict)  # e.g. {"diff": "...", "before_content": "..."}


@dataclass
class LoopResult:
    """Result of the agentic loop."""

    final_response: str
    tool_executions: list[ToolExecution] = field(default_factory=list)
    total_rounds: int = 0
    total_tokens: dict[str, int] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)  # e.g. {"memory_bank_update": "..."}
    completion_reason: str = ""  # e.g. "all_todos_done", "model_end_turn", "consecutive_readonly", "max_rounds"


# Callback types
StreamCallback = Callable[[ContentBlock], Awaitable[None]]


class _DeltaBatcher:
    """Coalesce token deltas into line-sized UI updates.

    A token-level emit means one Qt queued signal or one Textual message per
    token — that floods the UI thread and *looks* slower than blocking output.
    Batching on newline (or a character budget) keeps the cadence a reader
    actually perceives, at a fraction of the wakeups.
    """

    def __init__(self, emit: Callable[[ContentBlock], Awaitable[None]], min_chars: int = 48):
        self._emit = emit
        self._min_chars = min_chars
        self._buffer: list[str] = []
        self._size = 0
        self._reasoning: list[str] = []
        self._think_last_emit = 0.0   # 上次推送实时思考片段的时间
        self._think_acc = 0           # 距上次推送累积的字符数
        self._think_buf: list[str] = []   # 尚未推给实时窗口的增量
        self.deltas = 0          # raw text/reasoning deltas received
        self.emitted_chars = 0   # answer characters pushed to the UI
        self.thinking_chars = 0  # reasoning characters pushed to the UI

    async def __call__(self, block: ContentBlock) -> None:
        if block.type == ContentType.THINKING:
            # 主界面仍然只在调用结束时给一张折叠卡片（"思考过程"），逐 token
            # 建卡是纯噪声。这里额外按 0.35s / 500 字符节流推一份增量，只供
            # "实时思考"窗口用；用户没开窗口时 UI 直接丢弃，不产生布局变化。
            if block.text:
                self.deltas += 1
                self._reasoning.append(block.text)
                now = time.monotonic()
                self._think_buf.append(block.text)
                self._think_acc += len(block.text)
                if now - self._think_last_emit >= 0.35 or self._think_acc >= 500:
                    # 推累积缓冲而不是当前片段：只发当前 delta 会在节流时丢字，
                    # 窗口里看到的思考就变成断断续续的碎片。
                    pending = "".join(self._think_buf)
                    self._think_buf.clear()
                    self._think_last_emit = now
                    self._think_acc = 0
                    await self._emit(ContentBlock(
                        type=ContentType.THINKING,
                        text=pending,
                        partial=True,
                    ))
            return

        if block.type == ContentType.TEXT:
            if not block.text:
                return
            if self._reasoning:
                # Reasoning must land before the answer it explains.
                await self._flush_thinking()
            self.deltas += 1
            self._buffer.append(block.text)
            self._size += len(block.text)
            if self._size >= self._min_chars or "\n" in block.text:
                await self.flush()
            return

        await self.flush()
        await self._emit(block)

    async def _flush_thinking(self) -> None:
        # 先把还没推给实时窗口的尾巴补上，否则窗口会比完整卡片少一段。
        if self._think_buf:
            tail = "".join(self._think_buf)
            self._think_buf.clear()
            self._think_acc = 0
            await self._emit(ContentBlock(
                type=ContentType.THINKING, text=tail, partial=True,
            ))
        if not self._reasoning:
            return
        text = "".join(self._reasoning)
        self._reasoning.clear()
        self.thinking_chars += len(text)
        await self._emit(ContentBlock(type=ContentType.THINKING, text=text))

    async def flush(self) -> None:
        await self._flush_thinking()
        if not self._buffer:
            return
        text = "".join(self._buffer)
        self._buffer.clear()
        self._size = 0
        self.emitted_chars += len(text)
        await self._emit(ContentBlock(type=ContentType.TEXT, text=text))


@dataclass
class _ToolRound:
    """What one round of tool calls changed, handed back to the turn loop."""

    results_message: Message
    any_succeeded: bool
    modified_files: bool
    productive: bool


class AgenticLoop:
    """The core agentic loop engine.

    Orchestrates LLM calls, tool executions, and permission checks.
    """

    def __init__(
        self,
        llm: BaseLLM,
        tools: ToolRegistry,
        permission_guard: PermissionGuard,
        config: LoopConfig | None = None,
        cancel_check: Callable[[], bool] | None = None,
        tool_service: Any | None = None,
        context: Any | None = None,
        llm_factory: Any | None = None,
        todo_state: Any | None = None,
    ):
        self.llm = llm
        # Optional request gateway (``runtime.llm``). When present every model
        # call goes through ``llm/request`` / ``llm/response``, so prompt
        # rewriting, secret redaction, tool suppression and per-task model
        # routing are plugins instead of edits here.
        self.llm_factory = llm_factory
        self.tools = tools
        # Optional execution gateway (``runtime.tools``). When present, every
        # tool call runs through the plugin pipeline — argument repair, result
        # pruning and repeat detection are attached there instead of here, so
        # the loop stays unaware of them.
        self.tool_service = tool_service
        # Optional event bus (``runtime.ctx``). When present the loop asks
        # ``agent/turn-stopping`` before accepting a stop, so "the model said
        # it is done but nothing was changed" policy lives in a plugin.
        self.context = context
        self.guard = permission_guard
        self.config = config or LoopConfig()
        self._cancel_check = cancel_check
        # 让模型适配器也看得到取消信号：客户端断开后，本地服务必须停止生成，
        # 否则界面已经报错收工，推理进程还在占着显存继续跑。
        if self.llm is not None:
            setattr(self.llm, "cancel_check", cancel_check)
        self._stream_callback: StreamCallback | None = None
        # ── Progress Emitter ──
        self.emitter = ProgressEmitter()
        self._text_callback: Callable[[ContentBlock], None] | None = None
        # ── PATCH: MCP Client Manager ──
        self.mcp_manager: MCPClientManager | None = None
        self._init_mcp()
        self._profile: str = ""  # set by run()
        # ── Todo state ──
        # 宿主可以传进来一份（desktop 按工作目录复用，见 todo.get_state_for），
        # 这样"继续"时清单还在；不传则本 loop 自建一份，保持原有隔离语义。
        from gangge.layer3_agent.tools.todo import TodoState, publish_active_state

        self.todo_state = todo_state if todo_state is not None else TodoState()
        for _tool in getattr(self.tools, "_tools", {}).values():
            if getattr(_tool, "name", "") == "TodoWrite":
                _tool._state = self.todo_state
        # 界面按 500ms 轮询镜像任务清单。工具与 loop 现在都写这份私有 state，
        # 不登记的话界面读到的还是模块级单例（永远空 → 任务窗口一直没内容）。
        # 只读子代理不能登记：否则并行子代理会把主任务的清单顶掉。
        if not self.config.read_only:
            publish_active_state(self.todo_state)
        self._llm_failures: int = 0  # consecutive LLM call failures
        self._last_streamed: int = 0  # chars already shown to the UI by streaming
        # 最近一次验证结果：滑窗/压缩会把它从历史里裁掉，所以每轮重新注入
        self._last_verification_note: str = ""
        #: 待办全勾完但最近一次验证没过时，先拦一次收尾，把“修失败用例”喂回去。
        self._pending_verification_fix: str = ""
        self._verification_block_count: int = 0
        #: 思考循环检测：上一轮的 reasoning，以及连续重复的轮数。
        self._last_reasoning_text: str = ""
        self._thinking_loop_streak: int = 0
        #: (path, offset, limit) → (mtime, round)。同一段被反复读时直接
        #: 返回"未变化"，而不是把同样的内容再塞进上下文。
        self._recent_reads: dict[tuple[str, int, int], tuple[float, int]] = {}
        # 上一个任务留下的验证结论。以前新任务直接把它清空，于是"上一次跑
        # 测试挂了"这件事跨任务就消失了，模型换个任务继续踩同一个坑。
        self._carryover_verification_note: str = ""
        #: 最近一次验证的一行结论（``run_tests 未通过：1 failed ...``），
        #: 写进 progress.md 的"验证状态"。进度百分比看不出质量，这一行能。
        self._last_validation: str = ""

    def set_stream_callback(self, callback: StreamCallback) -> None:
        """Set callback for streaming content blocks."""
        self._stream_callback = callback

    def set_text_callback(self, callback: Callable[[ContentBlock], None]) -> None:
        """Set a synchronous text callback for progress messages."""
        self._text_callback = callback

    def _init_mcp(self):
        """初始化 MCP 客户端管理器（只连被选中的 server）。

        选择优先级：``GANGGE_MCP_SERVERS``（由 ``--mcp`` 或 ``/mcp`` 命令设置）>
        配置里的 ``enabled``。没选中的 server 不启动进程、不产生工具定义，
        因此不占任何 token。

        连上之后把工具注册进 registry：
        - 大 server（估算超过阈值）→ 注册但不可见，等 ``tool_search`` 揭示；
        - 小 server → 直接 reveal，省掉一次搜索往返。
        """
        if self.config.read_only:
            # 子代理不启动 MCP 进程：并发下会重复拉起服务，也违背只读定位。
            return
        ws = self.config.workspace_dir or "."
        try:
            self.mcp_manager = MCPClientManager.from_workspace(ws)
            # 即使一个 server 都没配，也把"自己新增 server"的能力挂上——
            # 否则模型永远只能用手头已有的工具。
            from gangge.layer3_agent.tools.mcp_admin import MCPAddServerTool

            self.tools.register(MCPAddServerTool(self.mcp_manager, self.tools, ws))

            tools = self.mcp_manager.get_all_tools()
            if not tools:
                return
            from gangge.layer3_agent.tools.mcp_proxy import register_mcp_tools

            defer = self.mcp_manager.should_defer()
            register_mcp_tools(self.tools, self.mcp_manager, reveal=not defer)
            names = [t.full_name for t in tools]
            logger.info(
                f"[MCP] 已加载 {len(tools)} 个外部工具"
                f"（{'延迟揭示' if defer else '直接可见'}）: {', '.join(names)}"
            )
        except Exception as e:
            logger.info(f"[MCP] 初始化跳过: {e}")
            self.mcp_manager = None

    def _ensure_memory_bank(self) -> None:
        """Auto-load memory bank files from .gangge/ directory.

        Reads progress.md, changelog.md, and decisions.md into config fields
        so they get injected into the system prompt. Read-only subagents never
        create the directory or default files.
        """
        if self.config.read_only:
            # 子代理不该继承主任务的进度/决策记忆，否则摘要会从“当前进度”开始。
            return
        gangge_dir = Path(self.config.workspace_dir) / ".gangge"
        progress_file = gangge_dir / "progress.md"
        changelog_file = gangge_dir / "changelog.md"
        decisions_file = gangge_dir / "decisions.md"

        if not gangge_dir.exists():
            gangge_dir.mkdir(parents=True, exist_ok=True)
        if not progress_file.exists():
            progress_file.write_text(t("memory_progress_title"), encoding="utf-8")
        if not changelog_file.exists():
            changelog_file.write_text(t("memory_changelog_title"), encoding="utf-8")
        if not decisions_file.exists():
            decisions_file.write_text(t("memory_decisions_title"), encoding="utf-8")

        # Read content
        try:
            self.config.memory_bank_progress = progress_file.read_text(encoding="utf-8").strip()
        except Exception:
            self.config.memory_bank_progress = ""
        try:
            self.config.memory_bank_changelog = changelog_file.read_text(encoding="utf-8").strip()
        except Exception:
            self.config.memory_bank_changelog = ""
        try:
            self.config.memory_bank_decisions = decisions_file.read_text(encoding="utf-8").strip()
        except Exception:
            self.config.memory_bank_decisions = ""

    def _save_memory_bank_update(self, update_text: str) -> None:
        """Save memory bank update text to .gangge/ files.

        Parses the LLM's memory-bank block and writes to progress.md, changelog.md, and decisions.md.
        """
        if not update_text.strip():
            return
        if self.config.read_only:
            return
        gangge_dir = Path(self.config.workspace_dir) / ".gangge"
        progress_file = gangge_dir / "progress.md"
        changelog_file = gangge_dir / "changelog.md"
        decisions_file = gangge_dir / "decisions.md"

        import re as _re
        progress_match = _re.search(r"(?:progress|进度)[：:]\s*(.+?)(?=(?:changelog|变更日志|decision|决策)[：:]|$)", update_text, _re.IGNORECASE | _re.DOTALL)
        changelog_match = _re.search(r"(?:changelog|变更日志)[：:]\s*(.+?)(?=(?:decision|决策)[：:]|$)", update_text, _re.IGNORECASE | _re.DOTALL)
        decisions_match = _re.search(r"(?:decision|决策)[：:]\s*(.+?)$", update_text, _re.IGNORECASE | _re.DOTALL)

        if progress_match:
            new_progress = progress_match.group(1).strip()
            if new_progress:
                try:
                    progress_file.write_text(f"# 项目进度\n\n{new_progress}\n", encoding="utf-8")
                    self.config.memory_bank_progress = new_progress
                    logger.info(f"[Memory Bank] progress.md 已更新")
                except Exception as e:
                    logger.warning(f"[Memory Bank] 写入 progress.md 失败: {e}")

        if changelog_match:
            new_changelog = changelog_match.group(1).strip()
            if new_changelog:
                new_entry = f"\n## {datetime.now().strftime('%Y-%m-%d')}\n{new_changelog}\n"
                try:
                    existing = changelog_file.read_text(encoding="utf-8") if changelog_file.exists() else ""
                    changelog_file.write_text(existing + new_entry, encoding="utf-8")
                    self.config.memory_bank_changelog = new_changelog
                    logger.info(f"[Memory Bank] changelog.md 已更新")
                except Exception as e:
                    logger.warning(f"[Memory Bank] 写入 changelog.md 失败: {e}")

        if decisions_match:
            new_decision = decisions_match.group(1).strip()
            if new_decision:
                new_entry = f"\n### {datetime.now().strftime('%Y-%m-%d %H:%M')}\n{new_decision}\n"
                try:
                    existing = decisions_file.read_text(encoding="utf-8") if decisions_file.exists() else ""
                    decisions_file.write_text(existing + new_entry, encoding="utf-8")
                    self.config.memory_bank_decisions = (existing + new_entry).strip()
                    logger.info(f"[Memory Bank] decisions.md 已更新")
                except Exception as e:
                    logger.warning(f"[Memory Bank] 写入 decisions.md 失败: {e}")

    @staticmethod
    def _validation_summary(executions: list["ToolExecution"]) -> str:
        """把最近一次验证结果压成一行，写进 progress.md。

        以前 progress 只报“85%”，但那一项恰恰是失败的；进度不等于质量。
        """
        for ex in reversed(executions):
            # bash 里跑的 pytest/编译也算验证：模型经常不用 run_tests 而是直接
            # 拼 bash 命令，只看工具名会让“验证状态”一行永远写不出来。
            is_verify = ex.tool_name in ("run_tests", "lint_check")
            if not is_verify and ex.tool_name == "bash":
                is_verify = is_verification_command(
                    str((ex.input or {}).get("command") or "")
                )
            if not is_verify:
                continue
            text = (ex.output or "").strip()
            line = ""
            for raw in text.splitlines():
                candidate = raw.strip()
                if candidate and any(
                    kw in candidate
                    for kw in ("FAILED", "通过", "失败", "没有收集到", "failed", "passed")
                ):
                    line = candidate
                    break
            if not line:
                line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            verdict = "未通过" if ex.is_error else "通过"
            return f"{ex.tool_name} {verdict}：{line[:120]}"
        return ""

    def _patch_progress_validation(self, validation: str) -> None:
        """只更新 progress.md 里的“验证状态”一行，不动其他内容。"""
        if self.config.read_only or not self.config.workspace_dir:
            return
        path = Path(self.config.workspace_dir) / ".gangge" / "progress.md"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        lines = [ln for ln in lines if not ln.startswith("验证状态:")]
        insert_at = 1
        for i, ln in enumerate(lines):
            if ln.startswith("最后更新:"):
                insert_at = i + 1
                break
        lines.insert(insert_at, f"验证状态: {validation}")
        try:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.config.memory_bank_progress = "\n".join(lines)
        except OSError:
            logger.debug("[Memory Bank] 写入验证状态失败", exc_info=True)

    def _current_todos(self) -> list[dict]:
        """当前任务清单（由 TodoWrite 维护）。取不到时返回空列表。"""
        try:
            return self.todo_state.get_all()
        except Exception:
            logger.debug("[Memory Bank] 读取任务清单失败", exc_info=True)
            return []

    @staticmethod
    def _replace_round_block(text: str, marker: str, block: str) -> str:
        """写入某一轮的变更块：已有同轮记录就整体替换，否则追加。

        changelog 以 ``## 标题`` 分块，块内为纯文本行。
        """
        kept: list[str] = []
        skipping = False
        for line in text.splitlines():
            if line.startswith("## "):
                skipping = marker in line
                if skipping:
                    continue
            if not skipping:
                kept.append(line)
        body = "\n".join(kept).strip()
        return f"{body}\n\n{block}" if body else block

    def _auto_save_progress(
        self,
        file_registry: dict[str, dict],
        round_num: int,
        user_task_desc: str = "",
    ) -> None:
        """Auto-save progress to .gangge/progress.md after each file write.

        This is the key fix: progress.md is updated in real-time by code,
        not waiting for the LLM to output a memory-bank block.
        """
        if self.config.read_only or not self.config.workspace_dir:
            return
        gangge_dir = Path(self.config.workspace_dir) / ".gangge"
        gangge_dir.mkdir(parents=True, exist_ok=True)
        progress_file = gangge_dir / "progress.md"
        changelog_file = gangge_dir / "changelog.md"

        written_files = sorted(
            p for p, info in file_registry.items()
            if info.get("last_action") in ("write_file", "edit_file")
        )
        validation = getattr(self, "_last_validation", "")
        if not written_files:
            # 没有新文件也要落验证状态：测试通常在最后一次写盘之后才跑。
            if validation:
                self._patch_progress_validation(validation)
            return

        total = len(written_files)

        # 进度必须来自任务清单；"已写文件数 / 已写文件数" 恒等于 100%，不能当进度用
        todos = self._current_todos()
        if todos:
            done_count = sum(1 for t in todos if t.get("status") == "completed")
            progress_line = f"进度: {int(done_count / len(todos) * 100)}%（{done_count}/{len(todos)} 项任务）"
        else:
            progress_line = "进度: 进行中（本任务未创建任务清单）"

        lines = [
            progress_line,
            f"已修改文件数: {total}",
            f"最后更新: 第 {round_num + 1} 轮",
        ]
        if validation:
            lines.append(f"验证状态: {validation}")
        lines += [
            "",
            "### 已完成的文件",
        ]
        for p in written_files:
            info = file_registry[p]
            action = info.get("last_action", "?")
            rnd = info.get("round", "?")
            detail = ""
            if info.get("classes"):
                detail += f" (classes: {', '.join(info['classes'][:5])})"
            if info.get("functions"):
                detail += f" (funcs: {', '.join(info['functions'][:8])})"
            lines.append(f"- [x] `{p}` [{action}, 第{rnd}轮]{detail}")

        pending_items = [
            str(t.get("content", "")).strip()
            for t in todos
            if t.get("status") != "completed" and str(t.get("content", "")).strip()
        ]
        lines.append("")
        lines.append("### 下一步")
        if pending_items:
            for item in pending_items[:5]:
                lines.append(f"- [ ] {item}")
            if len(pending_items) > 5:
                lines.append(f"- [ ] 另有 {len(pending_items) - 5} 项待完成")
        elif todos:
            lines.append("- 无（任务清单已全部完成）")
        else:
            lines.append("- [ ] 继续完成剩余文件（本任务未创建清单）")

        new_progress = "\n".join(lines)
        try:
            progress_file.write_text(f"# 项目进度\n\n{new_progress}\n", encoding="utf-8")
            self.config.memory_bank_progress = new_progress
        except Exception as e:
            logger.warning(f"[Memory Bank] 自动保存 progress.md 失败: {e}")

        # 同一轮内每写一个文件都会走到这里：按轮次合并，同一轮的记录整体替换，
        # 不再追加一串时间戳相同、文件列表逐次变长的近重复条目。
        this_round = round_num + 1
        round_files = [p for p in written_files if file_registry[p].get("round") == this_round]
        if not round_files and not any("round" in info for info in file_registry.values()):
            # 老数据没记轮次才退回"最近写入"；本轮确实没写文件（例如只跑了
            # TodoWrite / 测试）时留空，否则会给每轮都刷一条重复的变更记录。
            round_files = written_files[-3:]
        if round_files:
            marker = f"(第{this_round}轮自动记录)"
            listed = ", ".join(f"`{p}`" for p in round_files[:10])
            if len(round_files) > 10:
                listed += f" 等 {len(round_files)} 个文件"
            changelog_entry = (
                f"## {datetime.now().strftime('%Y-%m-%d %H:%M')} {marker}\n"
                f"- 已完成: {listed}\n"
            )
            try:
                existing = changelog_file.read_text(encoding="utf-8") if changelog_file.exists() else ""
                updated = self._replace_round_block(existing, marker, changelog_entry)
                if updated != existing:
                    changelog_file.write_text(updated, encoding="utf-8")
                    self.config.memory_bank_changelog = updated.strip()
            except Exception as e:
                logger.warning(f"[Memory Bank] 自动保存 changelog.md 失败: {e}")

    def _reclaim_background_processes(self) -> None:
        """Kill shell commands this turn started and left running.

        A turn that runs ``python app.py`` and never stops it leaves a process
        holding a port, invisibly, after "✅ 完成". Cleaning up on the way out is
        the only place that knows the turn is over.
        """
        try:
            from gangge.layer3_agent.tools.bash import cleanup_tracked_processes

            # 只回收本任务起的子进程：另一个任务（另一个标签/另一个 loop）
            # 正在用的 dev server 不能被这次收尾顺手杀掉。
            count = cleanup_tracked_processes(self.config.workspace_dir)
            if count:
                logger.warning("[Loop] 任务结束，已回收 %d 个残留子进程", count)
        except Exception:
            logger.debug("[Loop] 回收子进程失败", exc_info=True)

        # 浏览器同理：一个 workspace 一个实例，收尾时放掉自己那个，
        # 别把别的标签正在验证的页面一起关了。
        try:
            from gangge.layer3_agent.tools.browser_debug import _BrowserSession

            _BrowserSession.close_instance(self.config.workspace_dir)
        except Exception:
            logger.debug("[Loop] 关闭浏览器会话失败", exc_info=True)

    async def _sleep_unless_cancelled(self, seconds: float, slice_seconds: float = 0.5) -> bool:
        """Sleep in slices, returning True as soon as a cancel is requested.

        A plain ``await asyncio.sleep(backoff)`` makes the stop button wait the
        whole backoff out — up to 30s on the third rate-limit retry.
        """
        if seconds <= 0:
            return bool(self._cancel_check and self._cancel_check())
        waited = 0.0
        while waited < seconds:
            if self._cancel_check and self._cancel_check():
                return True
            await asyncio.sleep(min(slice_seconds, seconds - waited))
            waited += slice_seconds
        return bool(self._cancel_check and self._cancel_check())

    async def _git_checkpoint(self, label: str) -> str | None:
        """Run Shadow Git checkpoint in a thread to avoid blocking the event loop."""
        if not self.config.enable_git_checkpoint or not self.config.workspace_dir:
            return None
        try:
            from gangge.layer4_tools.shadow_git import ShadowGit
            sg = ShadowGit(self.config.workspace_dir)
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: sg.checkpoint(label) if (sg.is_available() or sg.ensure_init()) else None,
            )
            if result:
                logger.info(f"Shadow Git checkpoint: {result}")
            return result
        except Exception as e:
            logger.warning(f"Shadow Git checkpoint failed: {e}")
            return None

    def _get_all_tool_defs(self, phase: int | None = None) -> list:
        """获取工具 definitions 列表，按阶段过滤。

        Args:
            phase: 如果提供，只返回该阶段及以下的工具。
                   如果 None，返回全部工具。
        """
        # MCP 工具已注册进 registry（见 ``_init_mcp``），这里不再单独 extend：
        # 它们和本地工具一样受 is_visible 约束——没被揭示就不会随请求发送。
        # 注册失败时（registry 不可用）才退回直接注入，保证功能不会彻底消失。
        defs = list(self.tools.get_definitions(phase=phase))
        if self.mcp_manager and not any(
            self.tools.get(t.full_name) for t in self.mcp_manager.get_all_tools()
        ):
            defs.extend(self.mcp_manager.build_tool_definitions())
        return defs

    async def _judge_intent(self, text: str, hint: str, hits: list[str]) -> str:
        """让模型先判"问答还是动手"，关键词只当提示。

        冲突时再问一次模型复核；复核失败/输出非法就回到关键词结论。
        这比继续维护"分析一下/分析/梳理/看看"的词表更稳：关键词漏了，
        模型还能按语义把"分析项目"判成 task。
        """
        if not (text or "").strip() or self.llm is None:
            return hint

        from gangge.i18n import get_language

        english = get_language() == "en"
        system_prompt = AI_INTENT_SYSTEM_PROMPT_EN if english else AI_INTENT_SYSTEM_PROMPT
        if english:
            hint_line = f"Keyword hint (for reference only, not a rule): {hint}"
            if hits:
                hint_line += f"; matched: {', '.join(hits)}"
            first_prompt = f"User message:\n{text}\n\n{hint_line}"
        else:
            hint_line = f"关键词提示（仅供参考，不是规则）：{hint}"
            if hits:
                hint_line += f"；命中：{'、'.join(hits)}"
            first_prompt = f"用户消息：\n{text}\n\n{hint_line}"

        try:
            first_response = await self.llm.chat(
                messages=[Message(role=Role.USER, content=first_prompt)],
                tools=None,
                system=system_prompt,
            )
            first = parse_ai_intent(getattr(first_response, "text", "") or "")
            logger.info(
                "[Loop] AI 意图初判=%s 关键词提示=%s usage=%s",
                first or "<invalid>", hint,
                usage_totals(getattr(first_response, "usage", {}) or {}),
            )
            if not first:
                return hint
            if first == hint:
                return first

            # 冲突：把关键词命中项摆到模型面前，让它复核一次。
            if english:
                remind_prompt = (
                    f"User message:\n{text}\n\n"
                    f"The keyword hint says this is {hint} (matched: {', '.join(hits) or 'none'}), "
                    f"but you classified it as {first}. Re-check: ignore the keyword hint if it "
                    "does not fit the meaning; output task if the project really needs to be "
                    "inspected or changed, answer if an explanation is enough.\n"
                    "Output one word only."
                )
            else:
                remind_prompt = (
                    f"用户消息：\n{text}\n\n"
                    f"关键词提示认为这句话是 {hint}（命中：{'、'.join(hits) or '无'}），"
                    f"但你刚才判断为 {first}。请复核：如果关键词提示不符合语义，可以忽略；"
                    "如果确实需要查看项目或动手，输出 task；如果只需解释，输出 answer。\n"
                    "只输出一个词。"
                )
            second_response = await self.llm.chat(
                messages=[Message(role=Role.USER, content=remind_prompt)],
                tools=None,
                system=system_prompt,
            )
            second = parse_ai_intent(getattr(second_response, "text", "") or "")
            final = second or first
            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=tr_ui(
                    "🧭 关键词提示为 {hint}，AI 复核后判为 {final}\n",
                    hint=hint, final=final,
                ),
            ))
            return final
        except Exception:  # noqa: BLE001 - 判定失败不能挡住任务
            logger.debug("[Loop] AI 意图判定失败，回退关键词", exc_info=True)
            return hint

    def _build_qa_system_prompt(self) -> str:
        """问答模式的系统提示：只读、不催工具。

        刻意不用主线提示——那条写着"每次回复必须包含工具调用"，在只读场景里
        会把模型逼出伪工具调用（正文里的 ``<tool_call>``）。
        """
        from gangge.i18n import get_language

        return build_qa_system_prompt(
            workspace_dir=self.config.workspace_dir,
            project_context=self.config.project_context or "",
            lang=get_language(),
        )

    def _build_static_system_prompt(self) -> str:
        """Build static system prompt — called once, byte-identical across rounds.

        This enables LLM API prompt caching: only content that never changes
        during the session goes here. Dynamic state (progress, changelog,
        decisions, todo, round warnings) is injected separately as a user message.
        """
        from gangge.i18n import get_language

        lang = get_language()
        english = lang == "en"
        prompt = build_system_prompt(
            workspace_dir=self.config.workspace_dir,
            project_context=self.config.project_context[:500] if self.config.project_context else "",
            plan_mode=self.config.plan_mode,
            lang=lang,
        )

        # ── Inject .ganggerules (stable per session) ──
        if self.config.ganggerules:
            heading = "## Project rules (.ganggerules)" if english else "## 项目规则 (.ganggerules)"
            prompt += f"\n\n{heading}\n{self.config.ganggerules[:500]}"

        # ── MCP 外部工具索引（本会话内稳定，可留在缓存前缀里）──
        # 只写"有哪些 server、几个工具、怎么取"，不写 schema：Blender 9 个工具
        # 完整定义约 1.2k tokens，这一行约 60。
        if self.mcp_manager:
            hint = self.mcp_manager.prompt_hint() if self.mcp_manager.should_defer() else ""
            if hint:
                heading = "## MCP external tools" if english else "## MCP 外部工具"
                prompt += f"\n\n{heading}\n{hint}"
            if self.tools.get("mcp_add_server") is not None:
                # 一行索引就够：这条提示常年驻留，别写成长段说明
                if english:
                    prompt += (
                        "\n\nIf an external capability is missing (e.g. 3D modelling), use "
                        'tool_search("mcp") to find mcp_add_server and add an MCP server '
                        "yourself (you will be asked to confirm before it runs)."
                    )
                else:
                    prompt += (
                        "\n\n缺少外部能力（如 3D 建模）时，可用 "
                        'tool_search("mcp") 找到 mcp_add_server 自行添加 MCP 服务（执行前会请你确认）。'
                    )

        # ── Coding profile: inject test verification instruction ──
        if getattr(self, "_profile", "") == "coding":
            if english:
                prompt += (
                    "\n\n## Test verification\n"
                    "After implementing code, you must run pytest to verify correctness:\n"
                    "1. If the project has tests, run `pytest -v` and make sure they pass\n"
                    "2. If there are no tests, create basic tests and run them\n"
                    "3. If tests fail, fix the code before finishing\n"
                )
                prompt += (
                    "\n## Environment and dependencies\n"
                    "Install dependencies with bash (pip/npm/curl and similar).\n"
                    "You may download resources with curl or Invoke-WebRequest.\n"
                    "Extract archives with unzip or Expand-Archive.\n"
                )
            else:
                prompt += (
                    "\n\n## 测试验证\n"
                    "代码实现完成后，必须运行 pytest 验证代码正确性：\n"
                    "1. 如果项目有测试文件，运行 `pytest -v` 确认现有测试通过\n"
                    "2. 如果没有测试文件，创建基本测试文件并运行\n"
                    "3. 测试失败则修复后再结束\n"
                )
                prompt += (
                    "\n## 环境与依赖\n"
                    "需要安装依赖时，直接使用 bash 运行 pip/npm/curl 等命令。\n"
                    "可以从网络下载资源文件，使用 curl 或 Invoke-WebRequest。\n"
                    "解压文件使用 unzip 或 Expand-Archive。\n"
                )

        # ── Novel profile: inject novel writing prompt ──
        if getattr(self, "_profile", "") == "novel":
            if english:
                from gangge.layer3_agent.prompts.system import NOVEL_PROMPT_EN
                prompt += "\n\n" + NOVEL_PROMPT_EN
            else:
                from gangge.layer3_agent.prompts.system import NOVEL_PROMPT
                prompt += "\n\n" + NOVEL_PROMPT

        return prompt

    def _build_completion_summary(self) -> str:
        """Build a completion summary from completed todo items.

        Uses the actual work done (completed todos) instead of
        the user's original message, which may be negative feedback
        or a new request — not a description of what was accomplished.
        """
        todo_state = self.todo_state
        all_todos = todo_state.get_all()
        completed = [t for t in all_todos if t.get("status") == "completed"]
        if completed:
            # 40 字会把"给设置页加上深色模式开关"切成"给设置页加上深色模式"，
            # 提交标题于是全都长得一样。80 字 + 6 项，标题才有区分度。
            items = "; ".join(t["content"][:80] for t in completed[:6])
            return f"completed: {items}"
        return "task completed"

    def _build_dynamic_state_text(self, round_num: int = 0) -> str:
        """Build dynamic state text that changes between rounds.

        Returns a string to be injected as a user message, NOT into system prompt.
        Keeps the static system prompt byte-identical for API caching.
        """
        # ── TodoWrite state ──
        todo_state = self.todo_state
        todo_injection = todo_state.format_for_injection()

        # ── Approaching max rounds warning ──
        from gangge.i18n import get_language

        lang = get_language()
        round_warning = ""
        remaining = self.config.max_tool_rounds - round_num
        if remaining <= 3:
            if lang == "en":
                round_warning = (
                    f"⚠️ Running out of rounds ({remaining} left)\n"
                    "Stop calling new tools; report current progress and remaining work.\n"
                )
            else:
                round_warning = (
                    f"⚠️ 轮数即将耗尽 (剩余 {remaining} 轮)\n"
                    "停止调用新工具，输出当前进度和剩余工作。\n"
                )

        # 长度预算统一由 build_dynamic_state_text 负责：这里再切一刀会让
        # 上面的预算形同虚设，而且 changelog/decisions 必须保留末尾记录。
        verification = "\n".join(
            part for part in (self._carryover_verification_note, self._last_verification_note)
            if part and part.strip()
        )
        return build_dynamic_state_text(
            memory_bank_progress=self.config.memory_bank_progress,
            memory_bank_changelog=self.config.memory_bank_changelog,
            memory_bank_decisions=self.config.memory_bank_decisions,
            todo_injection=todo_injection,
            last_verification=verification,
            round_warning=round_warning,
            lang=lang,
        )

    def _emit_metrics_for_round(
        self,
        round_num: int,
        response: Any,
        total_tokens: dict[str, int],
        system: str,
        tool_defs: list[Any],
        call_messages: list[Message],
        static_system: str,
        state_text: str,
    ) -> None:
        """Emit per-round experimental metrics via ProgressEmitter.

        Pure local computation — does NOT send extra API requests.
        All data is derived from already-assembled request/response.
        """
        import hashlib

        # ── Prompt sizes (chars) ──
        system_chars = len(system or "")
        tools_chars = 0
        for td in (tool_defs or []):
            try:
                tools_chars += len(td.description) + len(json.dumps(td.input_schema, ensure_ascii=False))
            except Exception:
                pass
        messages_chars = 0
        for m in (call_messages or []):
            try:
                messages_chars += len(m.get_text())
                for b in m.content:
                    if b.type == ContentType.TOOL_USE:
                        messages_chars += len(json.dumps(b.tool_input, ensure_ascii=False))
            except Exception:
                pass
        total_prompt_chars = system_chars + tools_chars + messages_chars

        # ── Cache estimation: static system prompt hash ──
        static_hash = hashlib.md5((static_system or "").encode("utf-8")).hexdigest()[:12]
        dynamic_state_chars = len(state_text or "")
        # First round: no cache possible. Later rounds: cache hit if static hash unchanged.
        prev_hash = getattr(self, "_prev_static_hash", None)
        cache_estimated_hit = bool(prev_hash) and prev_hash == static_hash
        self._prev_static_hash = static_hash

        # ── Token usage ──
        input_tokens = response.usage.get("input_tokens", 0) if response.usage else 0
        output_tokens = response.usage.get("output_tokens", 0) if response.usage else 0
        cumulative_input = total_tokens.get("input", 0)
        cumulative_output = total_tokens.get("output", 0)

        # ── Context window usage ──
        # 口径同上：看本轮请求占了多少窗口，累计值不能当占用率。
        context_window = self.llm.max_context_tokens if self.llm else 0
        usage_ratio = (input_tokens / context_window) if context_window > 0 else 0.0

        # ── Tool calls this round ──
        tool_calls_this_round: list[str] = []
        if response.tool_calls:
            tool_calls_this_round = [tc.name for tc in response.tool_calls]

        self.emitter.emit_metrics(
            round=round_num,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cumulative_input=cumulative_input,
            cumulative_output=cumulative_output,
            system_chars=system_chars,
            tools_chars=tools_chars,
            messages_chars=messages_chars,
            total_prompt_chars=total_prompt_chars,
            tools_count=len(tool_defs or []),
            messages_count=len(call_messages or []),
            context_window=context_window,
            usage_ratio=usage_ratio,
            static_system_hash=static_hash,
            dynamic_state_chars=dynamic_state_chars,
            cache_estimated_hit=cache_estimated_hit,
            tool_calls_this_round=tool_calls_this_round,
            model=getattr(response, "model", "") or getattr(self.llm, "model", ""),
        )

    @staticmethod
    def _path_mentioned(path: str, text: str) -> bool:
        """``path`` 是否作为**完整路径**出现在 ``text`` 里。

        裸 ``path in text`` 会让 ``app.py`` 命中 ``myapp.py``、日志正文，或者
        另一个目录里的同名文件，于是一段与本次读取无关的工具结果被当成
        "重复读取"压成 80 字。这里要求路径两端都不是文件名字符。
        """
        if not path or not text:
            return False
        wordy = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        start = 0
        while True:
            idx = text.find(path, start)
            if idx < 0:
                return False
            before = text[idx - 1] if idx > 0 else ""
            end = idx + len(path)
            after = text[end] if end < len(text) else ""
            if (not before or before not in wordy) and (not after or after not in wordy):
                return True
            start = idx + 1

    def _repeated_read_note(
        self, name: str, arguments: dict[str, Any], round_num: int
    ) -> str:
        """拦下"同一段代码连着读好几轮"。

        实测里这类空转很常见：连着 4 轮读 400 行附近、4 轮读 175 行、4 轮读
        20 行，内容一个字没变，却每轮都整段进上下文，最后 stalled 收尾。

        被拦时**不刷新**记录，所以间隔会自然变大：连读第 4 次就放行了。这样
        既压掉空转，又不会把"确实需要重看"的路彻底堵死。
        """
        if name != "read_file":
            return ""
        path = str(arguments.get("path") or "")
        if not path:
            return ""

        try:
            mtime = Path(path).stat().st_mtime
        except OSError:
            return ""

        key = (path, int(arguments.get("offset") or 0), int(arguments.get("limit") or 0))
        previous = self._recent_reads.get(key)
        if previous is None:
            return ""

        prev_mtime, prev_round, prev_output = previous
        if prev_mtime != mtime or round_num - prev_round > 2:
            return ""

        snippet = (prev_output or "").strip()
        if len(snippet) > 1500:
            snippet = snippet[:1500] + "\n…(更早的内容已截断)"
        return (
            f"[未执行] 与第 {prev_round + 1} 轮的调用完全相同：`{path}` 这一段已经读过，"
            f"文件此后没有改动。直接复用上次的结果，省下一次读取和一份重复上下文：\n"
            f"---\n{snippet}\n---\n"
            f"需要看别的区间请换 offset/limit；否则请基于上面的内容动手修改。"
        )

    def _remember_read(
        self, arguments: dict[str, Any], round_num: int, output: str
    ) -> None:
        """记下这次读取，供 ``_repeated_read_note`` 判断"刚读过、没变"。"""
        path = str(arguments.get("path") or "")
        if not path:
            return
        try:
            mtime = Path(path).stat().st_mtime
        except OSError:
            return
        key = (path, int(arguments.get("offset") or 0), int(arguments.get("limit") or 0))
        self._recent_reads[key] = (mtime, round_num, output)

    def _deduplicate_reads(
        self, messages: list[Message], reads_cache: dict[str, int], current_round: int
    ) -> list[Message]:
        """把"被后续重读取代"的旧文件读取压成提纲。

        语义是**去重**，不是"凡是读过的都压"：同一路径在上下文里可能留下
        多份读取结果，只有最后一份需要完整内容；更早的副本压成
        400 字头部 + 该文件的定义清单（函数 / 类名），既省 token 又不至于
        让模型瞎猜文件里有什么。

        两个必须守住的边界：

        * 标准工具输出全部落在 ``TOOL_RESULT``（``add_tool_result`` 只产出
          这一种），压它时必须原样保留 ``tool_call_id`` 与 ``is_error``，
          否则 API 会因为 tool_call 和 result 不配对直接报错。旧实现只处理
          TEXT block，等于从来没生效过；
        * 每个文件**最后一次**出现的那份永不压缩 —— 模型手里始终留着一份
          完整正文，不会出现"读完这个文件，内容却不见了"。

        ``current_round`` 保留是为了兼容调用方：本轮读取一定是最后一份，
        位置判断已经把它排除在外。
        """
        if not reads_cache or len(messages) <= 4:
            return messages

        _block_kinds = (ContentType.TEXT, ContentType.TOOL_RESULT)

        # 每个文件最新一次读取落在哪条消息上：那一份必须保留全文。
        # 倒序扫描 —— 第一次命中就是最新的一份，找到后该路径整轮跳过，
        # 不必对每个 block 都把全部路径重扫一遍（读过几十个文件时这很贵）。
        last_pos: dict[str, int] = {}
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.role != Role.TOOL:
                continue
            for block in msg.content:
                if block.type not in _block_kinds:
                    continue
                text = block.text or ""
                if len(text) <= self._DEDUP_MIN_CHARS:
                    continue
                for path in reads_cache:
                    if path in last_pos:
                        continue
                    # `in` 是 C 层常数级否定，绝大多数 block 到这一步就结束；
                    # 只有疑似命中才做边界校验（避免 app.py 命中 myapp.py）。
                    if path in text and self._path_mentioned(path, text):
                        last_pos[path] = i

        if not last_pos:
            return messages

        result = []
        for i, msg in enumerate(messages):
            if msg.role != Role.TOOL:
                result.append(msg)
                continue
            new_blocks = []
            changed = False
            for block in msg.content:
                if block.type not in _block_kinds:
                    new_blocks.append(block)
                    continue
                text = block.text or ""
                if len(text) <= self._DEDUP_MIN_CHARS:
                    new_blocks.append(block)
                    continue
                hit = ""
                for path in reads_cache:
                    if last_pos.get(path, -1) <= i:
                        continue
                    if path in text and self._path_mentioned(path, text):
                        hit = path
                        break
                if not hit:
                    new_blocks.append(block)
                    continue
                new_blocks.append(self._compact_read_block(block, hit, text))
                changed = True
            if changed:
                result.append(Message(role=msg.role, content=new_blocks))
            else:
                result.append(msg)
        return result

    @staticmethod
    def _compact_read_block(block: ContentBlock, path: str, text: str) -> ContentBlock:
        """把一份过期的读取结果压成"头部 + 结构提纲"，保留协议字段。"""
        head = text[:AgenticLoop._DEDUP_HEAD_CHARS]
        body = head
        if len(text) > AgenticLoop._DEDUP_HEAD_CHARS:
            body += f"\n…[中间省略 {len(text) - AgenticLoop._DEDUP_HEAD_CHARS} 字符]"
        outline = AgenticLoop._symbol_outline(text)
        if outline:
            body += f"\n该文件里定义的内容：{outline}"
        body += (
            f"\n\n[同一个文件 {path} 后来又重新读过，这里保留的是旧副本，已压缩。"
            "需要完整正文请重新 read_file（会拿到最新的一份）]\n"
        )
        return ContentBlock(
            type=block.type,
            text=body,
            tool_call_id=block.tool_call_id,
            is_error=block.is_error,
        )

    #: 压缩收益从这里开始：保留 400 字头 + 提纲，更短的结果压了不划算。
    _DEDUP_MIN_CHARS = 1200
    #: 压缩后保留的头部字符数（imports / 文件头注释通常都在这段里）。
    _DEDUP_HEAD_CHARS = 400

    @staticmethod
    def _symbol_outline(text: str, limit: int = 20) -> str:
        """从源码里抽出定义名，作为压缩后的"目录"。

        模型压缩后失去的是正文，但仍需要知道文件里有哪些函数 / 类，
        否则只能凭文件名猜或者重新读一遍。
        """
        names: list[str] = []
        seen: set[str] = set()
        for match in _SYMBOL_RE.finditer(text or ""):
            name = match.group(1)
            if name in seen:
                continue
            seen.add(name)
            names.append(name)
            if len(names) >= limit:
                break
        return "、".join(f"`{n}`" for n in names)

    async def _compress_history(
        self, messages: list[Message], round_num: int
    ) -> list[Message]:
        """Compress old conversation rounds into a summary.

        CRITICAL: must not split tool_calls/tool message pairs.
        Scans backwards to find a safe split point.
        """
        if len(messages) <= 4:
            return messages

        # 在"轮次边界"处切分：保留最后两轮，把更早的内容压成摘要。
        #
        # 原来是从尾部往回找 USER 消息。单任务里只有开头那一条 USER，于是
        # 指针一路退到 index 0，`safe_idx < 2` 直接返回原消息 —— 压缩从来没
        # 生效过，调用方却照样提示"已自动压缩"。
        keep_rounds = 2
        boundaries = self._round_boundaries(messages)
        if len(boundaries) <= keep_rounds:
            return messages
        safe_idx = boundaries[-keep_rounds]

        # Need at least 2 messages before safe point to make compression worthwhile
        if safe_idx < 2:
            return messages

        # 用户的约束（"别动 X"）常常排在长消息的后半段。以前这里对所有
        # 消息统一取 [:500]，且 get_text() 只含 TEXT block —— 约束一旦超出
        # 500 字就再也不会回到上下文里。assistant/tool 的正文可以压，
        # 用户的指令必须留原文（只设一个防爆预算）。
        _user_text_keep = 6000
        history_text = ""
        for msg in messages[:safe_idx]:
            t = msg.get_text()
            if not t.strip():
                continue
            if msg.role == Role.USER:
                if len(t) > _user_text_keep:
                    t = t[:_user_text_keep] + "\n…（用户消息过长，后文已省略）"
            else:
                t = t[:500]
            history_text += f"[{msg.role.value}]: {t}\n"

        try:
            summary_response = await self._chat(
                messages=[
                    Message(
                        role=Role.USER,
                        content=(
                            "压缩以下对话为一段 300 字以内的摘要。要求：\n"
                            "1. 用户提出的硬性约束、禁止事项（例如“别动 X”）必须逐条保留，用原话；\n"
                            "2. 保留已创建/修改的文件路径、关键决策、当前进度与未完成项；\n"
                            "3. 只输出摘要，不要多余内容。\n\n"
                            + history_text
                        ),
                    )
                ],
                tools=None,
                system="你是一个对话摘要助手，只输出摘要，不要多余内容。",
                # Never stream a compression summary into the chat: the user
                # asked for work, not for a progress digest.
                stream=False,
            )
            summary = summary_response.text.strip()
            logger.info(f"History compressed at round {round_num}: {len(summary)} chars")
        except Exception as e:
            logger.warning(f"History compression failed: {e}")
            return messages

        # Replace compressed portion with summary, keeping tool pairs intact
        compressed = [
            Message(
                role=Role.SYSTEM,
                content=f"[历史摘要 — 第 {round_num} 轮压缩]\n{summary}",
            )
        ] + messages[safe_idx:]
        return compressed

    @staticmethod
    def _round_boundaries(messages: list[Message]) -> list[int]:
        """Indices of messages the model can act from: a USER turn, or an
        assistant turn that requested tools.

        These are the only safe places to start a trimmed window, and they are
        what "round" means for a *single* task. Counting USER messages alone
        made ``max_history_rounds`` a no-op there: one USER message at the top,
        then a dozen tool rounds.
        """
        boundaries: list[int] = []
        for i, msg in enumerate(messages):
            if msg.role == Role.USER:
                boundaries.append(i)
            elif msg.role == Role.ASSISTANT and any(
                block.type == ContentType.TOOL_USE for block in msg.content
            ):
                boundaries.append(i)
        return boundaries

    @staticmethod
    def compact_history_for_continue(messages: list[Message]) -> list[Message]:
        """“继续”用的极简历史：任务锚点 + 最后一段纯文本结论。

        保留原始工具输出会让模型重新消化旧过程（实测第二次“继续”第一轮
        就撞满 32768 输出上限）。真正的续接信息——待办、已改文件——由
        ``_build_dynamic_state_text`` 和 file_registry 另外注入。
        """
        if not messages:
            return messages
        compact: list[Message] = []
        if messages[0].role == Role.USER:
            compact.append(messages[0])
        last_text = ""
        for msg in reversed(messages):
            if msg.role != Role.ASSISTANT:
                continue
            if any(b.type == ContentType.TOOL_USE for b in msg.content):
                continue
            text = (msg.get_text() or "").strip()
            if text:
                last_text = text
                break
        if last_text:
            if not last_text.startswith("[上次结论]"):
                last_text = f"[上次结论]\n{last_text[:1500]}"
            compact.append(Message(
                role=Role.ASSISTANT,
                content=[ContentBlock(type=ContentType.TEXT, text=last_text)],
            ))
        return compact

    def _trim_history(
        self, messages: list[Message], keep_rounds: int | None = None
    ) -> list[Message]:
        """Sliding window: keep only recent N rounds, discard older messages.

        A "round" is a boundary the model can act from (see
        :meth:`_round_boundaries`): a USER message or an assistant turn with
        tool calls. The first USER message is always kept — it carries the
        task itself, and a window of tool history with no goal is worse than
        no history at all.

        This is simpler and more reliable than summary compression.
        """
        max_rounds = (
            self.config.max_history_rounds if keep_rounds is None else keep_rounds
        )
        if max_rounds <= 0:
            return messages

        boundaries = self._round_boundaries(messages)

        # If we have fewer rounds than max, no trimming needed
        if len(boundaries) <= max_rounds:
            return messages

        # Find the start index of the (len - max_rounds)-th round
        # This is where we start keeping messages
        cutoff_idx = boundaries[-max_rounds]

        # ``cutoff_idx`` is already a legal start: a round boundary is never a
        # tool result, so it cannot land inside an assistant(tool_use) + tool
        # results group. (The old back-and-forth walk assumed boundaries were
        # USER messages and would retreat to index 0 for tool-heavy turns.)
        kept = messages[cutoff_idx:]
        dropped = cutoff_idx

        anchored = dropped > 0 and messages[0].role == Role.USER
        if anchored:
            # Keep the task statement in front of the window.
            kept = [messages[0], *kept]

        # 被裁掉那一段里的用户指令不能跟着消失：滑窗按"轮"裁剪，工具轮
        # 一多，用户中途说的"别动 X"会连同整段一起被丢掉，而模型之后
        # 再也看不到它。保留原文（不是摘要），放在任务锚点之后。
        _extra_user = [
            m.get_text().strip()
            for m in messages[(1 if anchored else 0):cutoff_idx]
            if m.role == Role.USER and m.get_text().strip()
        ]
        if _extra_user:
            _ctx_msg = Message(
                role=Role.USER,
                content=[ContentBlock(
                    type=ContentType.TEXT,
                    text="[先前对话里的用户指令 — 已从上下文裁剪，此处保留原文]\n"
                         + "\n".join(f"- {t[:800]}" for t in _extra_user[-6:]),
                )],
            )
            kept = [kept[0], _ctx_msg, *kept[1:]] if anchored else [_ctx_msg, *kept]

        logger.info(
            "[Loop] 历史裁剪: 丢弃 %d 条旧消息，保留最近 %d 轮%s",
            dropped,
            max_rounds,
            " + 任务锚点" if anchored else "",
        )
        return kept

    #: Tools whose arguments carry a whole file body worth compressing.
    _BULKY_TOOL_ARGS = ("write_file", "apply_patch")

    def _history_high_water(self) -> int:
        """历史输入的高水位（token）。超过它才压缩；0 = 关闭。"""
        high = int(self.config.history_high_water_tokens or 0)
        if high <= 0:
            return 0
        window = int(getattr(self.llm, "max_context_tokens", 0) or 0)
        if window > 0:
            # 小窗口模型（32K/64K）不能等到 12 万；而且必须给输出上限留够
            # 空间——128K 窗口配 64K 输出时，80% 的高水位会把它挤爆。
            max_out = int(
                getattr(self.llm, "max_tokens", 0) or self.config.max_tokens or 0
            )
            reserve = int(max_out * 1.1) + 8000
            window_high = max(8000, window - reserve)
            high = min(
                high,
                int(window * self.config.compression_threshold),
                window_high,
            )
        return max(0, high)

    def _history_low_water(self, high: int) -> int:
        """压缩后要降到的目标（token）。一次裁一大块，别每轮挪一格。"""
        low = int(self.config.history_low_water_tokens or 0)
        if low <= 0 or (high > 0 and low >= high):
            low = high // 2
        return max(1, low)

    def _compact_history(
        self,
        messages: list[Message],
        target_tokens: int,
        ref_tokens: int,
        round_num: int,
    ) -> list[Message]:
        """一次压到位：回缩旧写入正文 + 裁到目标预算。

        只在超过高水位时调用。平时不改历史，保持前缀稳定，让 prompt cache
        在连续轮次之间命中——命中价通常只有未命中的 1/20–1/50。
        """
        boundaries = self._round_boundaries(messages)
        if not boundaries:
            return messages
        # ``ref_tokens`` 是上一轮实际 prompt（含系统提示），拿它算每轮均值
        # 会偏高，于是保留的轮数偏少；方向是"多裁一点"，可接受。
        avg = ref_tokens / len(boundaries)
        keep = max(2, int(target_tokens / avg)) if avg > 0 else self.config.max_history_rounds
        keep = min(keep, max(1, len(boundaries) - 1))
        compacted = self._trim_history(messages, keep_rounds=keep)
        # 压缩本来就是一次大跳变，没必要再为缓存保留写入正文。
        compacted = self._shrink_tool_use_args(compacted, keep_rounds=0)
        logger.info(
            "[Loop] 高水位压缩: 第 %d 轮，保留 %d 轮（目标 %d tok）",
            round_num,
            keep,
            target_tokens,
        )
        return compacted

    def _shrink_tool_use_args(
        self, messages: list[Message], keep_rounds: int | None = None
    ) -> list[Message]:
        """Replace file bodies inside older tool calls with a placeholder.

        ``write_file`` carries the entire file as an argument, which means the
        assistant message holds it forever and every later request re-sends it.
        Once the tool result confirms the write and the file is on disk, the
        copy buys nothing: ``read_file`` can bring it back when it is needed.

        Only rounds older than ``tool_use_arg_keep_rounds`` are touched, so a
        model that is actively editing what it just wrote still sees it.

        The list is edited **in place**: the caller (the host, the session
        store) holds a reference to it, and returning a fresh list would leave
        them appending to a history the loop no longer reads.
        """
        limit = self.config.tool_use_arg_max_chars
        keep = max(
            0,
            self.config.tool_use_arg_keep_rounds
            if keep_rounds is None
            else keep_rounds,
        )
        if not self.config.enable_tool_use_arg_trim or limit <= 0:
            return messages

        boundaries = self._round_boundaries(messages)
        if len(boundaries) <= keep:
            return messages
        frozen_until = boundaries[-keep] if keep else len(messages)

        shrunk = 0
        for i in range(frozen_until):
            msg = messages[i]
            if msg.role != Role.ASSISTANT:
                continue
            blocks: list[ContentBlock] = []
            changed = False
            for block in msg.content:
                body = (
                    (getattr(block, "tool_input", None) or {}).get("content")
                    if block.type == ContentType.TOOL_USE
                    and getattr(block, "tool_name", "") in self._BULKY_TOOL_ARGS
                    else None
                )
                if isinstance(body, str) and len(body) > limit:
                    data = dict(block.tool_input or {})
                    path = data.get("path", "?")
                    data["content"] = (
                        f"<{len(body)} 字符已省略；文件已写入，需要时用 read_file 读取 {path}>"
                    )
                    blocks.append(replace(block, tool_input=data))
                    changed = True
                    shrunk += 1
                    continue
                blocks.append(block)
            if changed:
                messages[i] = replace(msg, content=blocks)

        if shrunk:
            logger.debug(
                "[Loop] 已回缩 %d 处历史工具调用正文（保留最近 %d 轮完整）", shrunk, keep
            )
        return messages

    async def _emit(self, block: ContentBlock) -> None:
        """Emit a content block to the stream callback."""
        if self._stream_callback:
            await self._stream_callback(block)

    async def _emit_stream_delta(self, block: ContentBlock) -> None:
        """Forward one model delta, and announce it on the ``llm/stream`` topic."""
        from gangge.runtime import events as runtime_events

        self._emit_lifecycle(
            runtime_events.LLM_STREAM,
            {"type": block.type.value, "text": (block.text or "")[:120]},
        )
        await self._emit(block)

    def _get_permission_action(self, tool_name: str, tool_input: dict) -> str:
        """Extract the action string for permission checking.

        For ``apply_patch`` the action is *every* path the patch touches,
        joined so the guard can judge the worst one — a patch that writes to
        the workspace and to a system directory in one call must not be allowed
        because the first path happened to be benign.
        """
        if tool_name == "bash":
            return tool_input.get("command", "") or ""
        if tool_name in ("read_file", "write_file", "edit_file"):
            return tool_input.get("path", "") or ""
        if tool_name == "apply_patch":
            paths: list[str] = []
            try:
                from gangge.layer3_agent.tools.patch import parse_patch

                for op in parse_patch(tool_input.get("patch") or ""):
                    paths.append(op.path)
                    if op.move_to:
                        paths.append(op.move_to)
            except Exception:
                paths = []
            return "; ".join(paths) if paths else "apply_patch"
        return tool_name or ""

    @staticmethod
    def _is_verification_call(tool_name: str, arguments: dict[str, Any] | None) -> bool:
        """这次调用算不算"验证"？``bash`` 要看命令内容，其余按工具名。"""
        if tool_name in _VERIFY_TOOLS:
            return True
        if tool_name == "bash":
            return is_verification_command(str((arguments or {}).get("command") or ""))
        return False

    async def _auto_lint_check(self, file_path: str) -> str:
        """Run a quick lint check on a modified file. Returns summary or empty string."""
        try:
            from gangge.layer3_agent.tools.lint_check import LintCheckTool
            checker = LintCheckTool(workspace=self.config.workspace_dir)
            result = await checker.execute(path=file_path)
            if result.is_error:
                return f"[lint] {result.output}"
            return ""
        except Exception:
            return ""

    async def _consult_turn_stopping(
        self,
        round_num: int,
        text: str,
        executions: "list[ToolExecution]",
        file_registry: dict,
        todo_all: list,
        todo_pending: list,
        user_task: str,
        is_empty_dir: bool,
    ) -> Any | None:
        """Ask ``agent/turn-stopping`` listeners whether the turn may end.

        Returns whatever the last listener returned (a ``TurnDirective`` by
        convention), or ``None`` when nobody has an opinion — then the loop's
        built-in rules decide exactly as before. Plugins cannot make the loop
        unsafe: they can only answer "one more round" a bounded number of times,
        because the loop's ``max_tool_rounds`` still applies.
        """
        if self.context is None:
            return None
        # Imported lazily so layer 3 stays usable without the runtime package.
        from gangge.runtime import events as runtime_events

        write_tools = ("write_file", "edit_file", "apply_patch", "create_tool")
        last_write = max(
            (i for i, e in enumerate(executions) if e.tool_name in write_tools),
            default=-1,
        )
        files_touched = [
            path
            for path, info in file_registry.items()
            if info.get("last_action") in write_tools
        ]
        verified_after_write = (
            any(
                not e.is_error and self._is_verification_call(e.tool_name, e.input)
                for e in executions[last_write + 1 :]
            )
            if last_write >= 0
            else False
        )
        verification_kind = "code"
        verification_note = ""
        if last_write >= 0 and files_touched:
            # 文档/结构化数据/Office 不跑测试，做一次轻量结构校验：
            # .txt/.md 存在且非空即通过；json/csv 能解析；docx/xlsx/pptx/pdf
            # 能打开且结构非空。代码文件仍走原来的 run_tests / lint_check。
            from gangge.runtime.file_verify import verify_files

            ok, verification_kind, verification_note = verify_files(
                files_touched[:20], self.config.workspace_dir
            )
            if ok and verification_kind != "code":
                verified_after_write = True
        state = {
            "round": round_num,
            "text": text or "",
            "user_task": user_task or "",
            "is_empty_dir": is_empty_dir,
            "has_modified_files": last_write >= 0,
            # 只认"真的验证过"：lint_check / run_tests，或 bash 里跑的是
            # pytest / tsc / ruff 这类命令。`bash ls` 不算——否则弱模型一句
            # 列目录就能骗过 require_verification。
            "verified_after_write": verified_after_write,
            "verification_kind": verification_kind,
            "verification_note": verification_note,
            "tool_history": [
                {"name": e.tool_name, "is_error": e.is_error} for e in executions[-30:]
            ],
            "files_touched": files_touched,
            "todo_all": list(todo_all or []),
            "todo_pending": list(todo_pending or []),
        }
        try:
            return await self.context.serial(runtime_events.AGENT_TURN_STOPPING, state)
        except Exception:
            logger.exception("[Loop] agent/turn-stopping listener failed")
            return None

    async def _chat(
        self,
        messages: list[Message],
        tools: list[Any] | None = None,
        system: str = "",
        stream: bool = True,
    ) -> Any:
        """Send one request, streaming deltas to the UI when possible.

        ``adapter=self.llm`` pins the instance the loop was built with, so a
        factory default can never silently replace it — the waterfall only gets
        to edit the request, not the identity of the caller.

        Streaming is transparent to the caller: the deltas are forwarded while
        the request is in flight, and the *assembled* response is returned.
        ``self._last_streamed`` records how much text the UI already saw, so the
        caller does not print the answer a second time.
        """
        batcher: _DeltaBatcher | None = None
        if stream and self.config.enable_streaming and self._stream_callback is not None:
            batcher = _DeltaBatcher(self._emit_stream_delta)
        self._last_streamed = 0

        try:
            if self.llm_factory is not None:
                return await self.llm_factory.chat(
                    messages=messages,
                    tools=tools,
                    system=system,
                    adapter=self.llm,
                    on_delta=batcher,
                )
            if batcher is not None and getattr(self.llm, "supports_streaming", False):
                return await self.llm.chat_stream(
                    messages=messages,
                    tools=tools,
                    system=system,
                    on_delta=batcher,
                )
            return await self.llm.chat(messages=messages, tools=tools, system=system)
        finally:
            if batcher is not None:
                await batcher.flush()
                # ``flush`` has already emitted the full thinking card, so a
                # reasoning-only turn (thinking + tool calls, no answer text)
                # counts as shown as well. Counting only answer characters made
                # the caller re-emit the whole thinking block — a 92k-character
                # reasoning appeared twice in the same round.
                self._last_streamed = batcher.emitted_chars + batcher.thinking_chars

    def _emit_lifecycle(self, event: str, payload: dict) -> None:
        """Fire-and-forget lifecycle event. Never raises into the loop."""
        if self.context is None:
            return
        try:
            self.context.emit(event, payload)
        except Exception:
            logger.debug("[Loop] lifecycle listener failed: %s", event, exc_info=True)

    # ── step lifecycle ──
    # In this loop a *step* covers one model request. The tool executions that
    # follow a request are bracketed by their own ``tool/call`` → ``tool/result``
    # pair, which is where per-tool latency belongs. Splitting it this way keeps
    # the step honest and needs no restructuring of the round body.

    def _begin_step(self, round_num: int, n_messages: int, n_tools: int) -> dict:
        from gangge.runtime import events as runtime_events

        step = {"round": round_num, "started": time.monotonic()}
        self._emit_lifecycle(
            runtime_events.STEP_START,
            {"round": round_num, "messages": n_messages, "tools": n_tools},
        )
        return step

    def _end_step(self, step: dict | None, response: Any = None, error: str = "") -> None:
        from gangge.runtime import events as runtime_events

        started = (step or {}).get("started")
        latency = round((time.monotonic() - started) * 1000, 1) if started else 0.0

        stop_reason = ""
        text_chars = 0
        tool_calls = 0
        usage: dict[str, Any] = {}
        if response is not None:
            stop_reason = getattr(response, "stop_reason", "") or ""
            text_chars = len(getattr(response, "text", "") or "")
            tool_calls = len(getattr(response, "tool_calls", None) or [])
            usage = getattr(response, "usage", None) or {}

        self._emit_lifecycle(
            runtime_events.STEP_END,
            {
                "round": (step or {}).get("round", -1),
                "latency_ms": latency,
                "stop_reason": stop_reason,
                "tool_calls": tool_calls,
                "text_chars": text_chars,
                "usage": usage,
                "error": error,
            },
        )

    def _repair_message_chain(self, messages: list[Message]) -> int:
        """Close an interrupted turn so the history stays valid.

        If a turn is cancelled (Ctrl+C, stop button, ``task.cancel()``) while
        tool calls are in flight, the transcript can end with an assistant
        message that requested N tools but carries fewer than N results.
        Providers reject that history outright — "tool_use ids were found
        without tool_result blocks" — so the *next* message fails before the
        model ever sees it.

        The fix mirrors DeepSeek Harness: give each unmatched ``tool_use`` a
        synthetic error result that says the outcome is unknown and what to do
        about it. Only the tail is repaired; a hole in the middle of the history
        is reported instead of silently rewoven.

        Returns the number of results inserted.
        """
        if not messages:
            return 0

        last = len(messages) - 1
        while last >= 0 and messages[last].role != Role.ASSISTANT:
            last -= 1
        if last < 0 or not any(b.type == ContentType.TOOL_USE for b in messages[last].content):
            return 0

        answered = {
            b.tool_call_id
            for msg in messages
            for b in msg.content
            if b.type == ContentType.TOOL_RESULT
        }
        missing = [
            b for b in messages[last].content
            if b.type == ContentType.TOOL_USE and b.tool_call_id not in answered
        ]
        if not missing:
            return 0

        # Merge into the first tool-result message that already follows the
        # assistant, so every result for one request stays in a single message.
        target = None
        for msg in messages[last + 1 :]:
            if msg.role == Role.TOOL:
                target = msg
                break
        if target is None:
            target = Message(role=Role.TOOL)
            messages.append(target)

        for block in missing:
            target.content.append(ContentBlock(
                type=ContentType.TOOL_RESULT,
                tool_call_id=block.tool_call_id,
                is_error=True,
                text=(
                    f"[中断] 工具 `{block.tool_name}` 的调用被取消，结果未知。\n"
                    "如果它是只读或幂等操作，可以重试；否则请先确认是否已经生效，"
                    "避免重复执行造成副作用。"
                ),
            ))

        logger.warning(
            "[Loop] repaired interrupted turn: %d unmatched tool call(s) closed", len(missing)
        )
        self._emit_lifecycle(
            "turn/repaired",
            {"count": len(missing), "tools": [b.tool_name for b in missing]},
        )
        return len(missing)

    async def run(self, messages: list[Message]) -> LoopResult:
        """Run one turn, bracketed by ``turn/start`` → ``turn/end``.

        The bracket lives here rather than at each of the loop's exit points so
        that every path — normal stop, max rounds, exception — produces exactly
        one ``turn/end``. Subscribers (memory bank, telemetry, a stop policy)
        can rely on that.
        """
        from gangge.runtime import events as runtime_events

        self._emit_lifecycle(runtime_events.TURN_START, {"messages": len(messages)})
        try:
            result = await self._run_turn(messages)
        except BaseException as exc:
            # A cancelled turn can leave an assistant message that requested
            # tools without results. Close it before anyone sends the history
            # again, or the *next* request fails with a 400.
            self._repair_message_chain(messages)
            self._emit_lifecycle(
                runtime_events.TURN_ABORTED, {"error": type(exc).__name__, "detail": str(exc)[:300]}
            )
            raise
        finally:
            # 任务结束后，它启动的后台命令不该继续占着端口。
            self._reclaim_background_processes()

        self._repair_message_chain(messages)

        write_tools = ("write_file", "edit_file", "create_tool")
        touched = [
            path
            for path, info in self.config.file_registry.items()
            if info.get("last_action") in write_tools
        ]
        self._emit_lifecycle(
            runtime_events.TURN_END,
            {
                "completion_reason": result.completion_reason,
                "total_rounds": result.total_rounds,
                "files": touched,
                # Only a change is worth a changelog line; a pure Q&A turn
                # should not append anything.
                "summary": (result.final_response or "").strip()[:300] if touched else "",
            },
        )
        return result

    async def _finish_turn(
        self,
        *,
        final_response: str,
        executions: list[ToolExecution],
        round_num: int,
        total_tokens: dict[str, int],
        completion_reason: str,
        has_modified_files: bool,
        shadow_checkpoint: str | None,
        memory_bank_update: str = "",
    ) -> LoopResult:
        """Close a turn: post-task checkpoint, done signal, result payload.

        Every exit path used to rebuild this by hand — four near-identical
        blocks, one of which had already drifted (it forgot ``emit_done``). One
        constructor means a new exit path cannot get the payload wrong.
        """
        after_checkpoint = None
        if has_modified_files:
            after_checkpoint = await self._git_checkpoint(
                f"checkpoint: {self._build_completion_summary()}"
            )

        self.emitter.emit_done(total_steps=round_num + 1)
        return LoopResult(
            final_response=final_response,
            tool_executions=executions,
            total_rounds=round_num + 1,
            total_tokens=total_tokens,
            extra={
                "memory_bank_update": memory_bank_update,
                "shadow_checkpoint_before": shadow_checkpoint or "",
                "shadow_checkpoint_after": after_checkpoint or "",
            },
            completion_reason=completion_reason,
        )

    def _finalize(
        self,
        *,
        final_response: str,
        executions: list[ToolExecution],
        rounds: int,
        total_tokens: dict[str, int],
        completion_reason: str,
        emit_done: bool = True,
    ) -> LoopResult:
        """Close a turn that does not go through ``_finish_turn``.

        Every early exit (timeout, LLM error, cancel, round limit, Q&A) used to
        build its own ``LoopResult``, and they drifted: only some emitted
        ``DONE``, and none logged *why* the turn ended — which is precisely the
        information missing when a run stops unexpectedly.
        """
        logger.info(
            "[Loop] 结束: reason=%s rounds=%d tokens(in=%d,out=%d)",
            completion_reason,
            rounds,
            total_tokens.get("input", 0),
            total_tokens.get("output", 0),
        )
        if emit_done:
            self.emitter.emit_done(total_steps=rounds)
        return LoopResult(
            final_response=final_response,
            tool_executions=executions,
            total_rounds=rounds,
            total_tokens=total_tokens,
            completion_reason=completion_reason,
        )

    def _describe_unfinished(self) -> str:
        """What is still undone, in words the user can act on.

        Abnormal exits (stalled / round limit / cancel) cut the model off before
        it can write a closing summary, so the UI was left with the single
        sentence "待办未完成" and no idea which items those were. The pending
        list and the last verification verdict are both in memory at that
        moment — this turns them into the delivery status.
        """
        lines: list[str] = []

        pending = self.todo_state.get_pending()
        if pending:
            lines.append(f"{len(pending)} 项待办未完成：")
            # 上限保持 5 项（这是接口契约，测试也在盯）：只放宽每项的字数，
            # 60 字会把"给设置页加上深色模式开关"切成半句话。
            for todo in pending[:5]:
                content = str(todo.get("content", "")).strip() or "(未命名任务)"
                lines.append(f"- {content[:120]}")
            if len(pending) > 5:
                lines.append(f"- … 等共 {len(pending)} 项")

        note = (self._last_verification_note or "").strip()
        if note:
            # 只留首行 80 字，等于只告诉用户"未通过"，把失败用例和报错全扔掉。
            _note_lines = [ln.strip() for ln in note.splitlines() if ln.strip()]
            lines.append(f"最后一次验证：{_note_lines[0][:160]}")
            for _ln in _note_lines[1:3]:
                lines.append(f"  {_ln[:200]}")

        return "\n".join(lines)

    async def _emit_unfinished(self, headline: str) -> str:
        """Emit the unfinished report into the output stream; return it as text.

        Emitting matters: the host skips ``final_response`` once anything has
        already been streamed (re-printing would double every answer), and every
        abnormal exit is a turn that already spoke. Putting it only in
        ``final_response`` would leave it invisible.
        """
        detail = self._describe_unfinished()
        if detail:
            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=f"\n{headline}\n{detail}\n",
            ))
        return detail

    async def _execute_tool_calls(
        self,
        response: Any,
        *,
        round_num: int,
        user_task_desc: str,
        executions: list[ToolExecution],
        file_registry: dict[str, Any],
        reads_cache: dict[str, int],
        has_modified_files: bool,
        any_tool_succeeded: bool,
    ) -> _ToolRound:
        """Run every tool call of one model response, in order.

        The per-call pipeline is: phase bookkeeping → permission → invoke →
        truncate → record (todo / reads / file registry) → show. Denied calls
        still produce a tool result, because a model that is told "denied" can
        adapt, while a model that gets silence retries the same thing.

        Returns the round's counters rather than mutating the caller's locals;
        ``executions``, ``reads_cache`` and ``file_registry`` are shared
        accumulators and are updated in place.
        """
        results = Message(role=Role.TOOL)
        await self._emit(ContentBlock(
            type=ContentType.TEXT,
            text=f"🔧 AI 调用了 {len(response.tool_calls)} 个工具:\n",
        ))

        productive = False
        for tool_call in response.tool_calls:
            name = tool_call.name
            arguments = tool_call.input or {}

            # Phase counter is telemetry only — visibility is decided by the
            # registry (profile core + tool_search), not by this number.
            self._note_tool_phase(name)

            permission = await self.guard.check(
                tool_name=name,
                action=self._get_permission_action(name, arguments),
                context={"input": arguments},
            )
            self.emitter.emit_tool_start(name, arguments)

            if permission.decision == PermissionDecision.DENY:
                results.add_tool_result(
                    call_id=tool_call.id,
                    result=f"权限被拒绝: {permission.reason}",
                    is_error=True,
                )
                executions.append(ToolExecution(
                    tool_name=name,
                    input=arguments,
                    output=f"DENIED: {permission.reason}",
                    is_error=True,
                    permission="denied",
                ))
                self.emitter.emit_tool_end(name, False)
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=f"  ✗ {name}: 权限被拒绝\n",
                ))
                continue

            repeated_read = self._repeated_read_note(name, arguments, round_num)
            if repeated_read:
                result = ToolResult(output=repeated_read)
                elapsed_ms = 0
            else:
                # 把本任务写过的文件告诉 run_tests，让它只跑受影响的测试。
                # 工具本身拿不到 file_registry，这一层注入比让模型自己猜可靠。
                if name == "run_tests":
                    run_tests_tool = self.tools.get("run_tests")
                    if run_tests_tool is not None:
                        run_tests_tool.changed_files = [
                            str(p) for p, info in file_registry.items()
                            if info.get("last_action") in ("write_file", "edit_file")
                        ]
                started = time.monotonic()
                result = await self._invoke_tool_guarded(name, arguments, tool_call.id)
                elapsed_ms = int((time.monotonic() - started) * 1000)

            output = self._truncate_tool_output(result.output)

            # 记住最后一次验证结论：历史会被滑窗裁掉，动态状态每轮重新注入。
            if self._is_verification_call(name, arguments):
                label = describe_verification(name, arguments)
                if result.is_error:
                    # 800 而不是 300：测试失败的有效信息在报错尾部（失败用例 +
                    # 断言差异），300 字常常只截到 pytest 的启动横幅。
                    self._last_verification_note = f"❌ {label} 未通过\n{result.output[:800]}"
                else:
                    self._last_verification_note = f"✅ {label} 已通过"

            # File changes are recorded *before* the result is sealed into the
            # message, so the post-write lint finding travels with it. The old
            # order appended lint to a local variable after the message had been
            # built, which meant lint results never reached the model at all.
            if not result.is_error and name in ("write_file", "edit_file", "apply_patch"):
                has_modified_files = True
                lint_note = await self._record_file_change(
                    name, arguments, file_registry, round_num, user_task_desc
                )
                if lint_note:
                    output += f"\n\n{lint_note}"
            elif not result.is_error and name.lower() == "todowrite":
                # TodoWrite 只改任务清单、不写文件。不在这里刷新的话，progress.md
                # 会停在最后一次写文件的状态：收尾轮只剩跑测试/标记完成时，
                # 记录就永远显示"进行中 xx%"，和实际不符。
                self._auto_save_progress(file_registry, round_num, user_task_desc)

            results.add_tool_result(
                call_id=tool_call.id,
                result=output,
                is_error=result.is_error,
            )
            executions.append(ToolExecution(
                tool_name=name,
                input=arguments,
                output=result.output[:2000],
                is_error=result.is_error,
                permission=permission.decision.value,
                metadata=result.metadata,
            ))
            # 验证结果一落地就记进 progress.md：跑测试的轮次通常不写文件，
            # 只在写盘时保存的话，"未通过"这一行永远等不到下一次保存。
            if self._is_verification_call(name, arguments):
                validation = self._validation_summary(executions)
                if validation:
                    self._last_validation = validation
                    self._patch_progress_validation(validation)
            self.emitter.emit_tool_end(name, not result.is_error, elapsed_ms)

            # Productive = something changed on disk, a command ran, or the work was
            # actually verified. Reads and searches never count, which is what the
            # stall guard keys off.
            #
            # 进展 ≠ 成功。一次跑挂的 pytest、一个报错的 bash 同样是信息：排障时
            # 连续几轮失败是常态，把它算成"无进展"会让 stall guard 在模型正缩小
            # 范围的时候强行收尾（vtracer 那次就断在第 20 轮）。所以这段判定必须
            # 在 is_error 的 continue 之前。
            if name in (
                "write_file", "edit_file", "apply_patch", "bash", "novel_write_chapter",
                "run_tests", "lint_check", "browser_debug",
            ):
                productive = True

            if result.is_error:
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=f"  ✗ {self._display_tool_name(name)}: {result.output[:100]}...\n",
                ))
                # 结构化结果：宿主用它画工具卡（参数 / 完整输出 / 耗时 / 报错）。
                # 上面那行纯文本只够在终端里扫一眼，网页端需要可折叠的完整信息。
                await self._emit(ContentBlock(
                    type=ContentType.TOOL_RESULT,
                    tool_call_id=tool_call.id,
                    tool_name=name,
                    text=output,
                    is_error=True,
                    elapsed_ms=elapsed_ms,
                ))
                continue

            any_tool_succeeded = True

            # ── Runtime auto-advance Todo state ──
            # The system manages todo progress, not the model.
            todo_state = self.todo_state
            if todo_state.auto_advance(name, arguments, success=True):
                current = todo_state.get_current()
                if current:
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=f"  📋 自动推进: ▶️ {current['content']}\n",
                    ))

            if name == "read_file":
                path = arguments.get("path", "")
                if path and path not in reads_cache:
                    reads_cache[path] = round_num + 1
                self._remember_read(arguments, round_num, output)

            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=f"  ✓ {self._display_tool_name(name)}: {result.output[:100]}...\n",
            ))
            await self._emit(ContentBlock(
                type=ContentType.TOOL_RESULT,
                tool_call_id=tool_call.id,
                tool_name=name,
                text=output,
                is_error=False,
                elapsed_ms=elapsed_ms,
            ))

        return _ToolRound(
            results_message=results,
            any_succeeded=any_tool_succeeded,
            modified_files=has_modified_files,
            productive=productive,
        )

    async def _invoke_tool(
        self, name: str, arguments: dict[str, Any], call_id: str
    ) -> ToolResult:
        """Route one call to the right executor.

        Four back-ends: ``ask_user`` (needs the host's prompt), MCP servers,
        the plugin pipeline (schema repair / pruning / repeat hints), and the
        plain registry. Anything that can block is awaited off-loop.
        """
        if name == "ask_user":
            question = arguments.get("question", "")
            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=f"\n[yellow]❓ {question}[/yellow]\n",
            ))
            answer = (
                await self.config.ask_user_callback(question)
                if self.config.ask_user_callback
                else ""
            )
            return ToolResult(output=answer or "(用户未提供输入)")

        if (
            self.mcp_manager
            and self.mcp_manager.has_tool(name)
            and name not in self.tools
        ):
            # 兜底路径：正常情况下 MCP 工具已注册成 MCPToolProxy（走下面的
            # tool_service / registry，享受校验与结果裁剪）；只有注册失败时
            # 才直接打 manager。
            # MCP clients are synchronous (blocking HTTP / stdio); running them
            # on the loop thread freezes streaming and the UI for the duration
            # of the call.
            output = await asyncio.to_thread(self.mcp_manager.call_tool, name, arguments)
            return ToolResult(output=output, is_error=str(output).startswith("[错误]"))

        if self.tool_service is not None:
            return await self.tool_service.execute(name, arguments, call_id)

        return await self.tools.execute(name, arguments)

    async def _invoke_tool_guarded(
        self, name: str, arguments: dict[str, Any], call_id: str
    ) -> ToolResult:
        """工具级超时 + 取消感知。

        以前 ``_invoke_tool`` 是裸 await：一个不返回的工具（前台起的服务器、
        卡住的 MCP 调用）会让整个 turn 永远停在"运行中"，用户只能关程序，
        而且关闭前什么都没入库。这里加一层上限，并在收到取消时主动回收
        本会话的子进程——阻塞在 ``reader.join`` 的 bash 会因此立刻 EOF。
        """
        timeout = max(1.0, float(self.config.tool_timeout or 0))
        task = asyncio.ensure_future(self._invoke_tool(name, arguments, call_id))
        deadline = time.monotonic() + timeout

        def _settle() -> ToolResult:
            try:
                return task.result()
            except asyncio.CancelledError:
                # 用户中断/外层取消必须继续往上抛。这里是 BaseException 的
                # 第一个分支：吞掉 CancelledError 会把它变成一条普通的
                # "[工具异常]"，循环继续跑，Ctrl+C 就失效了。
                raise
            except BaseException as exc:
                return ToolResult(output=f"[工具异常] {name}: {exc}", is_error=True)

        while True:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            if done:
                return _settle()

            cancelled = bool(self._cancel_check and self._cancel_check())
            if not cancelled and time.monotonic() < deadline:
                continue

            # 回收子进程，让阻塞中的工具立刻拿到 EOF 返回。
            self._reclaim_background_processes()
            done, _ = await asyncio.wait({task}, timeout=3.0)
            if done:
                # 进程是我们刚杀掉的，工具本身只会返回 "(无输出) [exit 1]"。
                # 不补一句说明，模型会以为命令写错了，换个写法再试一次。
                settled = _settle()
                reason = (
                    f"[已取消] 工具 {name} 在执行中被用户取消，子进程已回收。"
                    if cancelled
                    else (
                        f"[工具超时] {name} 超过 {int(timeout)} 秒未返回，子进程已回收。"
                        "如果是服务器或常驻进程，请改成后台启动。"
                    )
                )
                return ToolResult(
                    output=f"{settled.output}\n{reason}".strip(), is_error=True
                )

            task.cancel()
            try:
                await task
            except BaseException:
                pass
            if cancelled:
                return ToolResult(
                    output=f"[已取消] 工具 {name} 执行被用户中止", is_error=True
                )
            return ToolResult(
                output=(
                    f"[工具超时] {name} 超过 {int(timeout)} 秒没有返回，已放弃。\n"
                    "如果是服务器或常驻进程，请改成后台启动；"
                    "bash 会自动识别常见的服务命令（http.server / npm run dev / uvicorn 等）。"
                ),
                is_error=True,
            )

    def _truncate_tool_output(self, output: str) -> str:
        """Cap long output, keeping the head, the tail, **and every error line**.

        Errors and summaries live at the end; truncating from the front alone
        was hiding exactly the part the model needed. Head/tail alone is still
        wrong for a 2000-line pytest run — the failing assertions sit in the
        middle. So part of the budget goes to error-looking lines first, and
        the rest is filled with head + tail.
        """
        if (
            not self.config.enable_tool_result_truncation
            or len(output) <= self.config.tool_result_max_chars
        ):
            return output
        max_len = self.config.tool_result_max_chars
        head_len = max_len * 2 // 5
        tail_len = max(0, max_len - head_len - 160)
        middle_end = len(output) - tail_len if tail_len else len(output)
        hot = _error_lines(output[head_len:middle_end], budget=max_len // 3)
        parts = [output[:head_len]]
        if hot:
            parts.append(f"\n...(中间省略，以下为报错行)...\n{hot}")
        parts.append(f"\n...(中间截断，共{len(output)}字符)...\n")
        if tail_len:
            parts.append(output[-tail_len:])
        return "".join(parts)

    async def _record_file_change(
        self,
        name: str,
        arguments: dict[str, Any],
        file_registry: dict[str, Any],
        round_num: int,
        user_task_desc: str,
    ) -> str:
        """Track a written file, refresh the progress journal, return lint notes."""
        path = arguments.get("path", "")
        lint_note = ""

        if path:
            lint_note = await self._auto_lint_check(path) or ""
            if lint_note:
                # 自动检查失败 = 最近一次验证未通过，用它覆盖上一条"已通过"
                self._last_verification_note = f"❌ 写入 {path} 后自动检查未通过\n{lint_note[:800]}"
            elif self._last_verification_note.startswith(f"❌ 写入 {path}"):
                # 同一个文件后来改好了。留着旧失败会让收尾报告说"验证未通过"，
                # 而下一轮"继续"时模型会拿着这个过期前提去修一个已经不存在的错误。
                self._last_verification_note = ""
            try:
                source = Path(path)
                classes: list[str] = []
                functions: list[str] = []
                if source.exists():
                    content = source.read_text(encoding="utf-8", errors="replace")
                    for line in content.splitlines():
                        stripped = line.strip()
                        if stripped.startswith("class ") and ":" in stripped:
                            classes.append(
                                stripped.split("(")[0].replace("class ", "").replace(":", "").strip()
                            )
                        elif stripped.startswith(("def ", "async def ")):
                            functions.append(
                                stripped.replace("async def ", "")
                                .replace("def ", "")
                                .split("(")[0]
                                .strip()
                            )
                    file_registry[path] = {
                        "classes": classes[:10],
                        "functions": functions[:15],
                        "last_action": name,
                        "round": round_num + 1,
                    }
                else:
                    file_registry[path] = {"last_action": name, "round": round_num + 1}
            except Exception:
                file_registry[path] = {"last_action": name, "round": round_num + 1}

        self._auto_save_progress(file_registry, round_num, user_task_desc)
        return lint_note

    def _note_tool_phase(self, tool_name: str) -> None:
        """Keep the phase counter monotone, for status display/telemetry."""
        from gangge.layer3_agent.tools.registry import TOOL_PHASES, DEFAULT_PHASE

        tool_phase = TOOL_PHASES.get(tool_name, DEFAULT_PHASE)
        current_phase = self.tools.get_current_phase()
        if tool_phase > current_phase:
            self.tools.set_phase(tool_phase)
            logger.debug("[Loop] phase %s→%s for %s", current_phase, tool_phase, tool_name)

    @staticmethod
    def _display_tool_name(tool_name: str) -> str:
        if "__" in tool_name:
            server, name = tool_name.split("__", 1)
            return f"[MCP:{server}] {name}"
        return tool_name

    def _verification_failed(self) -> bool:
        """最近一次验证是不是失败状态（``❌`` 开头）。"""
        return (self._last_verification_note or "").strip().startswith("❌")

    async def _post_round_outcome(
        self,
        *,
        response: Any,
        round_num: int,
        executions: list[ToolExecution],
        total_tokens: dict[str, int],
        has_modified_files: bool,
        any_tool_succeeded: bool,
        this_round_productive: bool,
        shadow_checkpoint: str | None,
        consecutive_readonly_rounds: int,
        stalled_rounds: int,
    ) -> tuple[LoopResult | None, int, int]:
        """Decide whether the turn should end after a round's tools ran.

        Three independent stop rules, in priority order:

        * **read-only grace** — files are done and the model has spent three
          rounds only reading; it is reviewing, not working.
        * **stall guard** — something was delivered but nothing productive
          happened for four rounds (eight when todos are still pending, since
          reading one's own output is legitimate self-checking).
        * **todos complete** — the model's own plan says it is finished, even if
          it keeps calling tools.

        Returns ``(result_or_None, readonly_counter, stall_counter)``. Counters
        come back because they are per-turn state that survives the round.
        """
        write_tools = {
            "write_file", "edit_file", "apply_patch", "bash", "novel_write_chapter",
            "novel_init", "novel_setup", "novel_outline", "create_tool",
        }
        round_had_write = any(tc.name in write_tools for tc in response.tool_calls)
        if round_had_write:
            consecutive_readonly_rounds = 0
        elif any_tool_succeeded and has_modified_files:
            consecutive_readonly_rounds += 1

        if consecutive_readonly_rounds >= 3:
            todo_state = self.todo_state
            if todo_state.get_pending():
                consecutive_readonly_rounds = 0
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui("⚠️ 还有待办任务未完成，请继续执行\n"),
                ))
            elif self._is_new_task and not todo_state.get_all():
                consecutive_readonly_rounds = 0
                self._is_new_task = False
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui("⚠️ 检测到新任务：请调用 TodoWrite 制定计划后执行\n"),
                ))
            else:
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text="📋 连续3轮仅使用只读工具，任务已完成，自动退出\n",
                ))
                return (
                    await self._finish_turn(
                        final_response="",
                        executions=executions,
                        round_num=round_num,
                        total_tokens=total_tokens,
                        completion_reason="consecutive_readonly",
                        has_modified_files=has_modified_files,
                        shadow_checkpoint=shadow_checkpoint,
                    ),
                    consecutive_readonly_rounds,
                    stalled_rounds,
                )

        if this_round_productive:
            stalled_rounds = 0
        else:
            stalled_rounds += 1
            pending_now = self.todo_state.get_pending()
            # 有待办时，读文件多为"写完之后自查"，不该按摸鱼处理：2026-11-25
            # 那次任务刚读完自己写的三个文件就被判 4 轮无进展收尾，用户被迫
            # 连说三次"继续"。这里把阈值放宽到 8，并在第 4 轮先提醒一次。
            stall_limit = 8 if pending_now else 4
            if pending_now and stalled_rounds == 4:
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui("⚠️ 只读操作不算进展；还有待办未完成，请直接用 write_file/edit_file 落地改动\n"),
                ))
            if stalled_rounds >= stall_limit and has_modified_files:
                pending = pending_now
                if pending:
                    # 不要替用户把待办涂成完成：界面上写着"未完成"，内部状态却是
                    # 6/6，下一次"继续"时模型读到的是"都做完了"，真正的收尾就被跳过了。
                    logger.warning(
                        "[Loop] 自动收尾，%d 项待办保留未完成状态: %s",
                        len(pending),
                        " / ".join(str(t.get("content", ""))[:30] for t in pending[:3]),
                    )
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text="📋 核心产出已生成，但后续待办持续数轮无进展，已自动收尾\n",
                    ))
                    detail = await self._emit_unfinished("⚠️ 尚未完成：")
                    stalled_response = "核心产出已生成；剩余待办因当前环境无法继续推进，已自动收尾。"
                    if detail:
                        stalled_response = f"{stalled_response}\n\n{detail}"
                    return (
                        await self._finish_turn(
                            final_response=stalled_response,
                            executions=executions,
                            round_num=round_num,
                            total_tokens=total_tokens,
                            completion_reason="stalled_no_progress",
                            has_modified_files=has_modified_files,
                            shadow_checkpoint=shadow_checkpoint,
                        ),
                        consecutive_readonly_rounds,
                        stalled_rounds,
                    )
                stalled_rounds = 0

        todo_state = self.todo_state
        if todo_state.get_all() and not todo_state.get_pending():
            # 待办全勾完 ≠ 任务完成：最近一次验证如果没过，不能就这么收尾。
            # 实测一次 53 轮的运行，结束时测试还是 "6 failed"，模型却把所有
            # 待办勾完直接退出——用户只能自己回来问“为什么坏了”。
            if self._verification_failed() and self._verification_block_count < 2:
                self._verification_block_count += 1
                self._pending_verification_fix = (
                    "最近一次验证没有通过，不能把待办全部标记为完成。"
                    "先修掉失败的用例/报错，再重新验证；确实验证不了，就如实说明卡在哪。"
                )
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui("⚠️ 最近一次验证未通过，暂不收尾，继续修复\n"),
                ))
                return None, consecutive_readonly_rounds, stalled_rounds

            still_failing = self._verification_failed()
            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=(
                    "⚠️ 验证仍未通过，已按待办完成收尾\n"
                    if still_failing
                    else "📋 所有任务已完成，自动退出\n"
                ),
            ))
            return (
                await self._finish_turn(
                    final_response="",
                    executions=executions,
                    round_num=round_num,
                    total_tokens=total_tokens,
                    completion_reason=(
                        "verification_failed" if still_failing else "all_todos_done"
                    ),
                    has_modified_files=has_modified_files,
                    shadow_checkpoint=shadow_checkpoint,
                ),
                consecutive_readonly_rounds,
                stalled_rounds,
            )

        return None, consecutive_readonly_rounds, stalled_rounds

    async def _run_turn(self, messages: list[Message]) -> LoopResult:
        """Run the agentic loop — simple while loop + TodoWrite + tool layering.

        Core design (inspired by Claude Code):
        - Software manages state (todo, context, permissions)
        - Model only decides "what to do next"
        - Tool layering: start with explore tools, open more as needed
        - TodoWrite: model maintains task list via tool, system injects every round
        - Token-based compression: auto-compress at 92% context usage

        Args:
            messages: Conversation history (will be modified in place).

        Returns:
            LoopResult with final response and execution records.
        """
        # ── Reset tool phase for new task ──
        self.tools.reset_phase()

        # ── Detect agent profile from user message ──
        # This determines which tools the model can see.
        # Coding → 12 tools, Novel → 22 tools, Research → 9 tools
        user_message = ""
        for msg in reversed(messages):
            if msg.role == Role.USER:
                text = msg.get_text().strip()
                if text and not text.startswith("[系统提示]"):
                    user_message = text
                    break

        from gangge.layer3_agent.tools.registry import detect_agent_profile
        profile = detect_agent_profile(user_message)
        self._profile = profile  # store for _build_system_prompt
        self.tools.set_profile(profile)
        profile_desc = {
            "coding": "编程", "novel": "小说创作", "research": "研究搜索",
            "media": "演示视频", "office": "文档处理",
        }.get(profile, profile)
        logger.info(f"[Loop] Agent profile: {profile} ({profile_desc})")

        # ── Quick Q&A pre-check: skip the write loop for explanation questions ──
        # 判定统一走 gangge.runtime.intent：loop 与 stop_guard 共用一份词表，
        # 否则"创建一个 HTML"会在两条路径上得到相反结论（这里算任务、护栏算闲聊）。
        #
        # 注意这里给的是**只读**工具面，不是空列表。以前的 tools=[] 让模型看不见
        # 任何文件，而系统提示仍要求"每次回复必须包含工具调用"，于是它把调用写成
        # 正文里的 <tool_call>…，用户收到的是一坨 XML，整轮 0 次工具调用结束。
        last_user_text = _last_user_text(messages)
        qa_seed_tokens: dict[str, int] = {"input": 0, "output": 0}
        # 从问答路径掉回工具循环时，这仍然是个提问——别拿"新任务要先用
        # TodoWrite 制定计划"去催它（用户只是问了一句为什么）。
        qa_fallback = False
        keyword_intent, keyword_hits = keyword_hint(last_user_text)
        intent = keyword_intent
        if self.config.enable_ai_intent and last_user_text.strip():
            intent = await self._judge_intent(last_user_text, keyword_intent, keyword_hits)
        logger.info(
            "[Loop] 意图=%s（关键词提示=%s，命中=%s，AI判定启用=%s）",
            intent, keyword_intent, keyword_hits, self.config.enable_ai_intent,
        )
        if intent == "answer":
            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=tr_ui("📋 检测到问答请求，先查再答\n"),
            ))
            qa_step = self._begin_step(0, len(messages), 0)
            # 直接按名字从 registry 取，不套 profile 过滤：问答里"联网查一下"
            # 是刚需（版本差异、平台行为都在项目之外），而只读集合本身没有
            # 破坏性，不该因为当前 profile 是 novel/coding 就被挡掉。
            qa_tools = [
                qa_tool.to_definition()
                for name in READ_ONLY_TOOLS
                if (qa_tool := self.tools.get(name)) is not None
            ]
            response = await self._chat(
                messages=messages,
                tools=qa_tools,
                system=self._build_qa_system_prompt(),
            )
            answer_text = (response.text or "").strip()
            # "好的，让我先看看项目结构"不是答案，是开场白。问答路径只发一次
            # 请求、不执行工具，把它当最终结果就是"说要分析、实际什么都没看"。
            promise_to_act = bool(re.search(
                r"(让我|我先|我来|我这就|稍等).{0,8}(看看|看一下|查一下|找一下|读一下|分析|确认)",
                answer_text,
            ))
            if (
                not answer_text
                or looks_like_pseudo_tool_call(answer_text)
                or getattr(response, "tool_calls", None)
                or promise_to_act
            ):
                # 兜底：没答出来、答的是伪装成正文的工具调用、或者只是说
                # "让我先看看"——都别交给用户，直接转回正常工具循环。
                qa_seed_tokens = usage_totals(response.usage)
                qa_fallback = True
                self._end_step(qa_step, response=response)
                logger.warning(
                    "[Loop] Q&A path produced no usable answer "
                    "(empty=%s, pseudo_call=%s, tool_calls=%s, promise=%s); "
                    "falling back to the tool loop",
                    not answer_text,
                    bool(answer_text),
                    bool(getattr(response, "tool_calls", None)),
                    promise_to_act,
                )
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui("↩️ 这个问题需要看代码，改用工具模式继续\n"),
                ))
            else:
                # Show the answer. Without this the Q&A path returned text the host
                # was expected to print itself — which the desktop UI never did, so
                # "解释一下…" asked and then appeared to hang.
                if not self._last_streamed:
                    for block in response.content:
                        if block.type in (ContentType.TEXT, ContentType.THINKING):
                            await self._emit(block)
                # 问答也是完整的一轮：回答必须写回 messages，宿主才会把它存进
                # 会话库。少了这一步，切走再切回来，AI 的回复就消失了；下一轮
                # 请求里也只有提问、没有自己刚说过的话。
                messages.append(Message(role=Role.ASSISTANT, content=response.content))
                self._end_step(qa_step, response=response)
                return self._finalize(
                    final_response=answer_text,
                    executions=[],
                    rounds=1,
                    total_tokens=usage_totals(response.usage),
                    completion_reason="single_turn_answer",
                )

        # ── Build static system prompt (once, byte-identical for caching) ──
        # All dynamic state is injected as user messages per round
        static_system = self._build_static_system_prompt()

        # ── Clear stale todo state ──
        todo_state = self.todo_state
        # 用户说"继续"意味着接着上次没做完的活干，所以清单一律保留。
        _should_keep_todos = "继续" in last_user_text or "continue" in last_user_text.lower()
        # 但清单已经全做完时，"继续"指的是新需求：留着它会让本轮开头就命中
        # "所有任务已完成，自动退出"，用户一句话就被弹回来。
        if _should_keep_todos and not todo_state.get_pending():
            _should_keep_todos = False
        self._is_new_task = False  # set below
        # 新任务：本任务的验证结论从零开始，但上一任务的结论要留一句话——
        # 它往往是"这个仓库里某条测试是坏的"这类跨任务仍然成立的事实。
        if self._last_verification_note.strip():
            self._carryover_verification_note = (
                "（上一任务）" + self._last_verification_note.strip()
            )
        self._last_verification_note = ""
        self._last_validation = ""
        self._pending_verification_fix = ""
        self._verification_block_count = 0
        self._last_reasoning_text = ""
        self._thinking_loop_streak = 0
        if not _should_keep_todos:
            todo_state.clear()
            # new task: don't exit until model creates at least one todo。
            # 但"问答掉回来的"不算新任务——它只是问了一句，催它建 todo 很奇怪。
            self._is_new_task = not qa_fallback

        # ── Load Memory Bank from .gangge/ files ──
        self._ensure_memory_bank()

        # ── Extract user task description for commit messages ──
        # 只用末条消息会让"把按钮改蓝"变成整个任务的标题；只用首条又会
        # 让三次 checkpoint 顶同一个标题。两个都取：任务全貌 → 本次指令。
        _current_brief = " ".join(last_user_text.split())[:80]
        _overall_brief = " ".join(_first_user_text(messages).split())[:80]
        if _overall_brief and _current_brief and _overall_brief != _current_brief:
            user_task_desc = f"{_overall_brief} → {_current_brief}"
        else:
            user_task_desc = _current_brief or _overall_brief

        # ── Shadow Git: auto-checkpoint before AI starts ──
        shadow_checkpoint = await self._git_checkpoint(
            f"checkpoint: before task — {user_task_desc}" if user_task_desc else "checkpoint: before AI task"
        )

        tool_defs = self._get_all_tool_defs(phase=self.tools.get_current_phase())
        is_empty_dir = detect_empty_workspace(self.config.workspace_dir)
        executions: list[ToolExecution] = []
        # 问答路径先花掉的那次请求也算数（它没答成，但 token 是真花了）。
        total_tokens: dict[str, int] = dict(qa_seed_tokens)
        # 最近一次请求的输入 token 数 ≈ 当前上下文占用。压缩阈值必须看它，
        # 不能看 total_tokens（那是全程累计值，只会单调上涨）。
        last_request_tokens = 0
        #: 上一轮开始的时间。用来判断"距上次请求是否超过缓存 TTL"。
        self._last_round_at = 0.0
        has_modified_files = False
        any_tool_succeeded = False
        consecutive_readonly_rounds = 0  # Track rounds with only read tools
        stalled_rounds = 0  # Consecutive rounds without productive output
        idle_rounds = 0  # 连续"只思考、不调工具"的轮数（有工具调用的轮次会清零）
        truncation_warned = False  # 输出被 max_tokens 截断时只提醒一次
        truncation_streak = 0  # 连续被截断的轮数（成功一轮即清零）
        file_registry = dict(self.config.file_registry)  # mutable copy
        reads_cache: dict[str, int] = {}  # path -> round_number for de-dup
        memory_bank_update = ""  # extracted from LLM's final response

        # ── Detect "continue" intent from user's last message ──
        is_continue = False
        for msg in reversed(messages):
            if msg.role == Role.USER:
                last_user_text = msg.get_text().strip().lower()
                continue_keywords = list(CONTINUE_KEYWORDS)
                is_continue = any(kw in last_user_text for kw in continue_keywords)
                break

        if is_continue:
            # “继续”先给产出、再给状态：产物（写过哪些文件、验证过没有）
            # 比处理过程更能说明“做到哪了”。工具调用/结果和中间正文全部丢掉，
            # 只保留任务锚点和最后一段结论。
            # 桌面端每次运行都会重建 registry，这里把上一轮的产出接回来，
            # 否则“上次的产出”和 progress.md 的“已完成的文件”都会残缺。
            workspace = Path(self.config.workspace_dir or ".")
            for rel, prev in read_progress_files(
                workspace / ".gangge" / "progress.md", workspace
            ).items():
                info = file_registry.get(rel)
                # 初次扫描会把已有文件标成 last_action="existing"，不能直接
                # setdefault —— 那样仍然会被“已完成的文件”过滤掉。
                if not info or info.get("last_action") not in ("write_file", "edit_file"):
                    merged = dict(info or {})
                    merged.update(prev)
                    file_registry[rel] = merged
            messages[:] = self.compact_history_for_continue(messages)
            # 跨会话留下的历史里可能带着上一段任务的写入正文全文；
            # 一次性瘦身，避免"继续"的第一发就带上几十个文件。
            self._shrink_tool_use_args(messages, keep_rounds=0)
            continue_state = self._build_dynamic_state_text(round_num=0)
            file_list_summary = ""
            if file_registry:
                modified = sorted(
                    p for p, info in file_registry.items()
                    if info.get("last_action") in ("write_file", "edit_file")
                )
                if modified:
                    file_list_summary = (
                        "### 上次的产出（已写入，不需要再读）\n"
                        + "\n".join(f"- `{p}`" for p in modified)
                        + "\n\n"
                    )
            inject_text = (
                "\n\n[系统提示] 用户说'继续'，上次任务尚未完成。"
                "下面是「产出」和「当前状态」，先看产出，再从中断的地方接着做。"
                "不要从头 read_file 整个项目；"
                "不要读取 .gangge/changelog.md 或 .gangge/progress.md——状态已经在这里了。"
                "\n\n"
                f"{file_list_summary}"
                f"{continue_state}"
                "\n\n请立刻继续执行下一步，已经完成的文件不要再读。"
            )
            messages.append(Message(
                role=Role.USER,
                content=[ContentBlock(type=ContentType.TEXT, text=inject_text)],
            ))

        cancelled_at_round: int | None = None

        # 用 while 而不是 for range：限流重试不该吃掉工具轮次。
        # 之前 429 重试走 continue，range 照样前进一格 —— 实测三次会话 60 轮里
        # 17 轮是纯重试（第三段 17 轮中 8 轮），真正能干活的被压掉一半。
        budget = self.config.max_tool_rounds
        round_num = -1
        while round_num + 1 < budget:
            round_num += 1
            logger.info(f"Agentic loop round {round_num + 1}")

            # ── Emit round indicator ──
            self.emitter.emit(EventType.ROUND, f"第 {round_num + 1} 轮")
            await self._emit(ContentBlock(
                type=ContentType.TEXT,
                text=f"\n[dim]── 第 {round_num + 1} 轮 ──[/dim]\n",
            ))

            # 待办勾完但验证没过：上一轮已拦下收尾，这里把修复指令喂回去。
            if self._pending_verification_fix:
                note = self._pending_verification_fix
                self._pending_verification_fix = ""
                messages.append(Message(
                    role=Role.USER,
                    content=[ContentBlock(type=ContentType.TEXT, text=note)],
                ))

            # ── Cancel check: allow external stop button to interrupt ──
            if self._cancel_check and self._cancel_check():
                cancelled_at_round = round_num
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui("\n⏹ 任务已取消\n"),
                ))
                break

            # ── Approaching max rounds: inject urgency hint ──
            remaining = budget - round_num
            if remaining <= 2:
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text=tr_ui(
                        "⚠️ 即将达到最大轮数限制（剩余 {remaining} 轮），请尽快总结当前进度并输出最终回复！\n",
                        remaining=remaining,
                    ),
                ))

            # ── Use cached static system prompt (byte-identical across rounds) ──
            # Dynamic state (progress, changelog, decisions, todo) is injected
            # as a user message below to preserve system prompt caching.
            self.config.file_registry = file_registry
            system = static_system
            self.emitter.emit(EventType.THINKING, f"正在思考...")

            # ── Tool exposure ──
            # What the model can see is decided by the registry: the profile's
            # core set, plus everything ``tool_search`` already revealed. The
            # old keyword heuristics that lived here ("a todo mentions 测试 →
            # unlock bash", "empty dir → unlock write") are gone: they fired on
            # negations, misfired on real repos, and guessed where asking works
            # better. Nothing below depends on the phase counter any more.

            # ── Refresh tool definitions (tools may have been unlocked) ──
            current_phase = self.tools.get_current_phase()
            tool_defs = self._get_all_tool_defs(phase=current_phase)

            # ── History compaction: 高水位 / 缓存变冷时才动手 ──
            # 平时不改历史：每轮裁剪/回缩会改写前缀，把可命中的内容变成
            # 未命中。命中价通常只有未命中的 1/20–1/50，保留稳定前缀更划算。
            if round_num > 0:
                if self.config.enable_token_budget_history:
                    high = self._history_high_water()
                    low = self._history_low_water(high)
                    now = time.monotonic()
                    gap = (now - self._last_round_at) if self._last_round_at else 0.0
                    cold = (
                        self.config.cache_ttl_seconds > 0
                        and gap >= self.config.cache_ttl_seconds
                    )
                    if high > 0 and last_request_tokens >= high:
                        _before = len(messages)
                        messages = self._compact_history(
                            messages, low, last_request_tokens, round_num
                        )
                        await self._emit(ContentBlock(
                            type=ContentType.TEXT,
                            text=(
                                f"\n📦 上下文压缩: 上轮 {last_request_tokens} tok，"
                                f"已裁到约 {low} tok（{_before}→{len(messages)} 条）\n"
                            ),
                        ))
                        self.emitter.emit_metrics(
                            round=round_num,
                            compression_before=_before,
                            compression_after=len(messages),
                            compressed=True,
                            usage_ratio=(
                                last_request_tokens / self.llm.max_context_tokens
                                if self.llm.max_context_tokens
                                else 0.0
                            ),
                        )
                    elif cold:
                        # 缓存多半已过期：下一发无论如何都是全量未命中。
                        # 这时只做不花钱的本地瘦身，把必然未命中的 prompt 变小。
                        messages = self._shrink_tool_use_args(messages, keep_rounds=0)
                        if reads_cache:
                            messages = self._deduplicate_reads(
                                messages, reads_cache, round_num + 1
                            )
                        await self._emit(ContentBlock(
                            type=ContentType.TEXT,
                            text=(
                                f"\n🧊 距上轮 {int(gap)}s，缓存可能已过期，"
                                "已瘦身旧写入\n"
                            ),
                        ))
                else:
                    # 旧路径：每轮滑窗/摘要压缩（会打碎缓存，仅作回退）
                    if last_request_tokens > 0 and self.llm.max_context_tokens > 0:
                        usage_ratio = last_request_tokens / self.llm.max_context_tokens
                        if usage_ratio > self.config.compression_threshold:
                            _before = len(messages)
                            messages = await self._compress_history(messages, round_num)
                            _after = len(messages)
                            if _after < _before:
                                await self._emit(ContentBlock(
                                    type=ContentType.TEXT,
                                    text=tr_ui(
                                        "\n📦 上下文压缩: 使用率 {ratio}，已自动压缩旧对话\n",
                                        ratio=f"{usage_ratio:.0%}",
                                    ),
                                ))
                            else:
                                # 压缩没生效（历史太短或没有安全切点）：退回滑窗。
                                messages = self._trim_history(messages)
                            self.emitter.emit_metrics(
                                round=round_num,
                                compression_before=_before,
                                compression_after=_after,
                                compressed=True,
                                usage_ratio=usage_ratio,
                            )
                    elif self.config.enable_sliding_window:
                        messages = self._trim_history(messages)
                    elif (
                        self.config.enable_summary_compression
                        and round_num % self.config.summary_compression_interval == 0
                    ):
                        messages = await self._compress_history(messages, round_num)
                        await self._emit(ContentBlock(
                            type=ContentType.TEXT,
                            text=tr_ui("\n📦 历史压缩: 第 {round} 轮\n", round=round_num),
                        ))
                    messages = self._shrink_tool_use_args(messages)
                    if reads_cache:
                        messages = self._deduplicate_reads(
                            messages, reads_cache, round_num + 1
                        )

            self._last_round_at = time.monotonic()

            # ── Inject dynamic state as a user message (NOT into system prompt) ──
            # This keeps the static system prompt byte-identical for API caching.
            # Construct call_messages = persistent history + ephemeral state update
            state_text = self._build_dynamic_state_text(round_num=round_num)
            if state_text:
                call_messages = list(messages) + [
                    Message(
                        role=Role.USER,
                        content=[ContentBlock(type=ContentType.TEXT, text=state_text)],
                    )
                ]
            else:
                call_messages = messages

            # 1. Call LLM (streaming; bounded by ``llm_timeout``)
            # No "等待回复" placeholder here any more: with streaming the first
            # delta arrives as soon as the model starts, and a placeholder would
            # end up glued to the front of every answer.
            step = self._begin_step(round_num, len(call_messages), len(tool_defs))
            # 真正的"卡住"判定下移到 adapter 的流式看门狗（首包 / chunk 间隔）。
            # 这里只留一个远大于它的兜底：思考型模型连续输出几分钟 reasoning
            # 是正常行为，用 llm_timeout 当总上限会把好好的请求砍掉。
            total_budget = max(self.config.llm_timeout * 6, self.config.llm_hard_timeout)
            try:
                response = await asyncio.wait_for(
                    self._chat(
                        messages=call_messages,
                        tools=tool_defs,
                        system=system,
                    ),
                    timeout=total_budget,
                )
            except asyncio.TimeoutError:
                error_text = f"LLM 调用超时（{total_budget:.0f}s 总时长上限），任务未完成"
                logger.error(error_text)
                self.emitter.emit(EventType.ERROR, error_text)
                self._end_step(step, error="timeout")
                detail = await self._emit_unfinished("⚠️ 尚未完成：")
                return self._finalize(
                    final_response=error_text + (f"\n\n{detail}" if detail else ""),
                    executions=executions,
                    rounds=round_num,
                    total_tokens=total_tokens,
                    completion_reason="llm_timeout",
                )
            except Exception as e:
                error_str = str(e)
                self._end_step(step, error=error_str[:160])
                # ── Retryable errors (rate limit / server overload) ──
                # 429 = too many requests, 503 = service unavailable, 5xx = server error
                is_retryable = any(code in error_str for code in ("429", "503", "502", "500"))
                if is_retryable:
                    # Count consecutive failures to cap retries
                    consecutive_failures = getattr(self, "_llm_failures", 0) + 1
                    self._llm_failures = consecutive_failures
                    # 429 大多是按分钟计的 token 配额，5/15/30 三档经常还在同一个
                    # 限流窗口里，第三次必然失败，整单任务就废了。放宽到 5 次、
                    # 退避拉到 2 分钟，并优先采用服务端给的 Retry-After。
                    max_retries = 5
                    backoff_ladder = [5, 15, 30, 60, 120]
                    if consecutive_failures <= max_retries:
                        base = _retry_after_seconds(e) or backoff_ladder[consecutive_failures - 1]
                        # 加 ±20% 抖动，避免多个并发任务卡在同一秒同时重试
                        backoff = max(1, int(base * random.uniform(0.8, 1.2)))
                        await self._emit(ContentBlock(
                            type=ContentType.TEXT,
                            text=tr_ui(
                        "⏳ API 限流/服务繁忙，{backoff} 秒后自动重试（第 {n}/{max} 次）...\n",
                        backoff=backoff, n=consecutive_failures, max=max_retries,
                    ),
                        ))
                        if await self._sleep_unless_cancelled(backoff):
                            cancelled_at_round = round_num
                            await self._emit(ContentBlock(
                                type=ContentType.TEXT,
                                text="\n⏹ 任务已取消（限流等待中）\n",
                            ))
                            break
                        # 这一轮是重试，不是工作：补回预算并回退编号。
                        # 不回退的话，用户看到的"第 11 轮"其实什么都没做。
                        budget += 1
                        round_num -= 1
                        continue  # retry this round
                    else:
                        error_text = f"LLM 调用失败（已重试 {max_retries} 次仍限流）: {e}"
                else:
                    error_text = f"LLM 调用失败: {e}"

                logger.error(error_text)
                self.emitter.emit(EventType.ERROR, error_text)

                self._auto_save_progress(
                    file_registry, round_num, user_task_desc
                )

                detail = await self._emit_unfinished("⚠️ 尚未完成：")
                return self._finalize(
                    final_response=error_text + (f"\n\n{detail}" if detail else ""),
                    executions=executions,
                    rounds=round_num,
                    total_tokens=total_tokens,
                    completion_reason="llm_error",
                )

            # Track token usage
            total_tokens["input"] = total_tokens.get("input", 0) + response.usage.get("input_tokens", 0)
            total_tokens["output"] = total_tokens.get("output", 0) + response.usage.get("output_tokens", 0)
            cached_now = int(response.usage.get("cached_input_tokens", 0) or 0)
            if cached_now:
                total_tokens["cached"] = total_tokens.get("cached", 0) + cached_now
            # 这一轮的 input_tokens 才是"当前上下文有多大"，压缩阈值用它。
            last_request_tokens = response.usage.get("input_tokens", 0)

            # ── Experimental Mode: emit per-round metrics ──
            try:
                self._emit_metrics_for_round(
                    round_num=round_num,
                    response=response,
                    total_tokens=total_tokens,
                    system=system,
                    tool_defs=tool_defs,
                    call_messages=call_messages,
                    static_system=static_system,
                    state_text=state_text,
                )
            except Exception:
                # 指标不是主流程，但静默失败会让实验面板的数据缺口无从解释。
                logger.debug("[Loop] 本轮指标上报失败", exc_info=True)

            # Reset consecutive failure counter on success
            self._llm_failures = 0

            # 2. Add assistant message to history
            assistant_msg = Message(role=Role.ASSISTANT, content=response.content)
            messages.append(assistant_msg)

            # 3. Show text content to the UI — unless it was already streamed.
            # ``_last_streamed`` is how many characters went out live during the
            # call; re-emitting the assembled blocks would duplicate the answer.
            if not self._last_streamed:
                for block in response.content:
                    if block.type in (ContentType.TEXT, ContentType.THINKING):
                        await self._emit(block)

            # Step ends here: the request completed. Tool execution that follows
            # is bracketed by tool/call → tool/result, so both durations are
            # observable without splitting the round body in two.
            self._end_step(step, response=response)

            # 4. If no tool calls → check if done, then exit
            # Core principle: the model decides when to stop by not calling tools.
            has_tool_call = response.stop_reason == "tool_use" and response.tool_calls
            if has_tool_call:
                idle_rounds = 0
            if not has_tool_call:
                text = response.text or ""
                truncated = response.stop_reason == "max_tokens"
                truncation_streak = truncation_streak + 1 if truncated else 0

                # 思考循环检测：同一段分析反复重写时，回放它只会让循环继续。
                cur_reasoning = _reasoning_text(response)
                # 适配器在流式阶段掐断的（思考超长且无动作）也算循环。
                aborted_reasoning = response.stop_reason == "reasoning_loop"
                loop_hit = (
                    aborted_reasoning
                    or reasoning_repeats_itself(cur_reasoning)
                    or reasoning_is_looping(self._last_reasoning_text, cur_reasoning)
                )
                self._thinking_loop_streak = (
                    self._thinking_loop_streak + 1 if loop_hit else 0
                )
                if cur_reasoning:
                    self._last_reasoning_text = cur_reasoning
                if loop_hit:
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=(
                            "🔁 思考复读被中止：本轮只输出推理、没有动作，已停止生成\n"
                            if aborted_reasoning
                            else (
                                f"🔁 检测到思考重复（连续 {self._thinking_loop_streak} 轮），"
                                "本轮不再回放分析\n"
                            )
                        ),
                    ))
                if truncated and truncation_streak >= 2:
                    # 连续两轮都被思考吃光输出：自动降思考强度，否则下一轮
                    # 大概率继续截断（实测同一任务连撞三次，白等几分钟）。
                    if getattr(self.llm, "thinking_level", "") not in (
                        "", "minimal", "low", "none",
                    ):
                        try:
                            self.llm.thinking_level = "low"
                            note = "🔧 已连续两次输出被截断，自动把思考强度降到 low"
                            logger.warning(note)
                            await self._emit(ContentBlock(
                                type=ContentType.TEXT, text=note + "\n",
                            ))
                        except Exception:
                            pass
                if truncated and not truncation_warned:
                    truncation_warned = True
                    limit = getattr(self.llm, "max_tokens", "") or "?"
                    warning = (
                        f"⚠️ 单次输出上限 {limit} 被推理用尽，回复在思考中途被截断"
                        "（finish_reason=length）。正在从断点续写；频繁出现时把 "
                        "MAX_TOKENS 调大，或用 LLM_REASONING_EFFORT=low 降低思考强度。"
                    )
                    logger.warning(warning)
                    self.emitter.emit(EventType.WARNING, warning)
                    await self._emit(ContentBlock(type=ContentType.TEXT, text=warning + "\n"))
                # 只思考、没行动：reasoning 不回传，不落一条笔记的话下一轮等于
                # 失忆，模型会把同一段分析从头再推一遍（实测 8 万字符 × 3 轮）。
                idle_note = (
                    thinking_carryover_note(response, self.config.thinking_carryover_max_chars)
                    if self.config.enable_thinking_carryover
                    else ""
                )
                if loop_hit:
                    # 重复的推理再喂回去就是"自我强化"：它会把同一段话再推一遍。
                    idle_note = ""
                elif len(cur_reasoning) > 20000:
                    # 单轮就写了几万字符：只保留最后一点结论，别把整段分析带回下一轮。
                    idle_note = thinking_carryover_note(response, 400)

                # ── Check Todo state: if all tasks completed, exit immediately ──
                todo_pending = todo_state.get_pending()
                if not todo_pending and todo_state.get_all():
                    # All todos completed —但验证没过时先别收尾（见 _post_round_outcome）
                    if self._verification_failed() and self._verification_block_count < 2:
                        self._verification_block_count += 1
                        await self._emit(ContentBlock(
                            type=ContentType.TEXT,
                            text=tr_ui("⚠️ 最近一次验证未通过，暂不收尾，继续修复\n"),
                        ))
                        messages.append(Message(
                            role=Role.USER,
                            content=[ContentBlock(
                                type=ContentType.TEXT,
                                text=(
                                    "最近一次验证没有通过。不要收尾，先修掉失败的用例/报错，"
                                    "再重新验证一次，确认通过后再结束。"
                                ),
                            )],
                        ))
                        idle_rounds = 0
                        continue
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=tr_ui("📋 所有任务已完成，自动退出\n"),
                    ))

                # ── Only force retry in the first 2 rounds to get things started ──
                # "Nothing attempted yet" is the real signal, not "nothing
                # succeeded": if the model's only call was denied or failed, it
                # already knows and has decided to stop and report. Nudging it
                # again just repeats the same message one round later.
                elif (
                    round_num <= 1
                    and not executions
                    and not has_modified_files
                    and not qa_fallback  # 问答掉回来的：它本来就该直接回答
                ):
                    # Early rounds with no tool use — give a nudge
                    idle_rounds += 1
                    self.emitter.emit(EventType.WARNING,
                                      f"第 {round_num+1} 轮未调用工具，正在引导")
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=tr_ui("⚠️ AI 未使用工具，正在引导...\n"),
                    ))
                    if is_empty_dir:
                        force_msg = (
                            "当前工作目录是空的，不需要探索，直接开始构建。\n"
                            "请立刻调用 write_file 或 bash 开始创建第一个文件。"
                        )
                    else:
                        force_msg = (
                            "请立刻调用工具开始执行任务（write_file / edit_file / bash / read_file）。\n"
                            "不要只输出文字规划，直接行动。"
                        )
                    messages.append(Message(
                        role=Role.USER,
                        content=[ContentBlock(
                            type=ContentType.TEXT,
                            text=_with_thinking_note(force_msg, idle_note),
                        )],
                    ))
                    continue

                # ── Model answered with meaningful text — not a task, just a Q&A ──
                # If the model produced a substantial response (>100 chars) without
                # calling tools, it likely answered a question (like "解释一下").
                # Don't force tool use — exit normally. 但被 max_tokens 截断的回复
                # 不算"回答完了"：它可能正想到一半，必须继续而不是收尾。
                if not todo_state.get_all() and len(text) > 100 and not truncated:
                    self._is_new_task = False
                    # 前置换行：模型最后一句常常不带换行，直接追加会粘成
                    # "🎉 任务完📋 已收到回答"，看起来像输出坏了。
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=tr_ui("\n📋 已收到回答\n"),
                    ))

                # ── All other cases: model stopped calling tools ──
                # If there are still pending todos → nudge, don't exit
                todo_pending = todo_state.get_pending()

                # ── New task, no todos created yet — force model to plan ──
                if self._is_new_task and not todo_state.get_all():
                    self._is_new_task = False  # prevent infinite nudging
                    idle_rounds += 1
                    self.emitter.emit(EventType.WARNING,
                                      f"第 {round_num+1} 轮未调用工具，新任务需要先规划")
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=tr_ui("⚠️ 新任务，请先调用 TodoWrite 创建任务列表再开始执行\n"),
                    ))
                    force_msg = (
                        "这是一个新任务。请先调用 TodoWrite 创建任务计划，"
                        "然后按步骤调用工具执行。"
                    )
                    messages.append(Message(
                        role=Role.USER,
                        content=[ContentBlock(
                            type=ContentType.TEXT,
                            text=_with_thinking_note(force_msg, idle_note),
                        )],
                    ))
                    continue

                if todo_pending:
                    idle_rounds += 1
                    # 连续空转有上限：再想下去只是把同一段分析重写一遍。
                    # 保留未完成待办交给下一次"继续"，而不是假装做完了。
                    if idle_rounds > max(1, int(self.config.max_idle_rounds)):
                        self.emitter.emit(
                            EventType.WARNING,
                            f"连续 {idle_rounds} 轮只思考未调用工具，已收尾",
                        )
                        await self._emit(ContentBlock(
                            type=ContentType.TEXT,
                            text=(
                                f"📋 连续 {idle_rounds} 轮只输出分析、未调用工具，"
                                "已收尾并保留未完成项\n"
                            ),
                        ))
                        detail = await self._emit_unfinished(
                            "⚠️ 尚未完成（模型连续多轮未执行）："
                        )
                        return self._finalize(
                            final_response=(
                                "模型连续多轮只输出分析、没有调用工具，任务已收尾。"
                                + (f"\n\n{detail}" if detail else "")
                            ),
                            executions=executions,
                            rounds=round_num + 1,
                            total_tokens=total_tokens,
                            completion_reason="idle_no_action",
                        )

                    next_todo = todo_state.get_current()
                    todo_hint = f" 当前待办: {next_todo['content']}" if next_todo else ""
                    self.emitter.emit(EventType.WARNING,
                                      f"第 {round_num+1} 轮未调用工具，仍有待办任务{todo_hint}")
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=f"⚠️ AI 未使用工具，仍有待办任务{todo_hint}\n",
                    ))
                    if self._thinking_loop_streak >= 2:
                        # 光说"别重复"没用，得换一种定位方式：用运行结果说话。
                        force_msg = (
                            "你已经连续多轮重复同一段分析，而且这一轮又没有调用工具。"
                            "停止推演，也不要再读同一段代码。换用数据定位："
                            "用 bash 写一个 5 行以内的最小脚本，打印关键输入和中间值，"
                            "根据实际输出判断问题，然后 edit_file 只改一处。"
                        )
                    elif self._thinking_loop_streak == 1:
                        force_msg = (
                            "你这一轮的分析和上一轮几乎一样，没有推进。"
                            "停止重复分析，立刻执行一个具体动作："
                            "bash 打印实际运行值，或 edit_file 改一处。"
                        )
                    elif truncated:
                        force_msg = (
                            "你上一条回复在推理中途触发输出上限被截断，没有产生工具调用。"
                            "请从分析笔记的末尾接着想，不要从头重写；"
                            "结论已经足够就立刻调用工具执行。"
                        )
                    else:
                        force_msg = "请立即调用工具执行当前待办任务，不要只输出文字。"
                    messages.append(Message(
                        role=Role.USER,
                        content=[ContentBlock(
                            type=ContentType.TEXT,
                            text=_with_thinking_note(force_msg, idle_note),
                        )],
                    ))
                    continue

                # ── agent/turn-stopping: last vote before accepting a stop ──
                # A weak model's most expensive failure is stopping without
                # acting ("我已分析完毕，你可以自己改"). Plugins subscribed to
                # this event can refuse the stop once and inject a directive.
                directive = await self._consult_turn_stopping(
                    round_num=round_num,
                    text=text,
                    executions=executions,
                    file_registry=file_registry,
                    todo_all=todo_state.get_all(),
                    todo_pending=todo_state.get_pending(),
                    user_task=user_task_desc,
                    is_empty_dir=is_empty_dir,
                )
                if directive is not None and getattr(directive, "action", "") == "continue":
                    reason = getattr(directive, "reason", "") or "继续执行"
                    await self._emit(ContentBlock(
                        type=ContentType.TEXT,
                        text=f"🔁 {reason}\n",
                    ))
                    messages.append(Message(
                        role=Role.USER,
                        content=[ContentBlock(
                            type=ContentType.TEXT,
                            text=getattr(directive, "message", "") or "请继续，直到任务真正完成。",
                        )],
                    ))
                    continue

                # No pending todos, model chose to stop → exit normally
                # This is the Claude Code way: no tool call = done.

                # ── Extract Memory Bank update from final response ──
                final_text = response.text
                mb_extracted = ""
                if "```memory-bank" in final_text:
                    import re as _re
                    m = _re.search(r"```memory-bank\n(.*?)```", final_text, _re.DOTALL)
                    if m:
                        mb_extracted = m.group(1).strip()
                # ── Save Memory Bank update to files ──
                if mb_extracted:
                    self._save_memory_bank_update(mb_extracted)

                return await self._finish_turn(
                    final_response=final_text,
                    executions=executions,
                    round_num=round_num,
                    total_tokens=total_tokens,
                    completion_reason="model_end_turn",
                    has_modified_files=has_modified_files,
                    shadow_checkpoint=shadow_checkpoint,
                    memory_bank_update=mb_extracted,
                )

            # ── Cancel check before tools ──
            # The model may have taken a while to answer while the user pressed
            # stop. Starting a fresh batch of side effects after that would be
            # the worst possible reading of "stop". The assistant message that
            # requested these tools has no results yet; ``_repair_message_chain``
            # closes it on the way out.
            if self._cancel_check and self._cancel_check():
                cancelled_at_round = round_num
                await self._emit(ContentBlock(
                    type=ContentType.TEXT,
                    text="\n⏹ 任务已取消（本轮工具调用未执行）\n",
                ))
                break

            # 5. Run the tools this round asked for.
            round_io = await self._execute_tool_calls(
                response,
                round_num=round_num,
                user_task_desc=user_task_desc,
                executions=executions,
                file_registry=file_registry,
                reads_cache=reads_cache,
                has_modified_files=has_modified_files,
                any_tool_succeeded=any_tool_succeeded,
            )
            messages.append(round_io.results_message)
            any_tool_succeeded = round_io.any_succeeded
            has_modified_files = round_io.modified_files
            this_round_productive = round_io.productive

            # ── Round guard: should this round be the last one? ──
            outcome, consecutive_readonly_rounds, stalled_rounds = await self._post_round_outcome(
                response=response,
                round_num=round_num,
                executions=executions,
                total_tokens=total_tokens,
                has_modified_files=has_modified_files,
                any_tool_succeeded=any_tool_succeeded,
                this_round_productive=this_round_productive,
                shadow_checkpoint=shadow_checkpoint,
                consecutive_readonly_rounds=consecutive_readonly_rounds,
                stalled_rounds=stalled_rounds,
            )
            if outcome is not None:
                return outcome

        # ── Cancelled: its own exit path ──
        # ``break`` used to fall straight through to the max-rounds branch, so a
        # user cancel was logged, saved and reported as "round limit reached".
        if cancelled_at_round is not None:
            logger.warning("[Loop] 用户取消任务（第 %d 轮）", cancelled_at_round + 1)
            self.emitter.emit(EventType.WARNING, "任务已被用户取消")
            self._auto_save_progress(file_registry, cancelled_at_round, user_task_desc)
            detail = await self._emit_unfinished("⏹ 已取消，尚未完成：")
            return self._finalize(
                final_response="[任务已被用户取消]" + (f"\n\n{detail}" if detail else ""),
                executions=executions,
                rounds=cancelled_at_round + 1,
                total_tokens=total_tokens,
                completion_reason="cancelled",
            )

        self.emitter.emit(EventType.WARNING, "达到最大工具调用轮数限制")

        if self.config.workspace_dir and not self.config.read_only:
            gangge_dir = Path(self.config.workspace_dir) / ".gangge"
            gangge_dir.mkdir(parents=True, exist_ok=True)
            changelog_file = gangge_dir / "changelog.md"
            progress_file = gangge_dir / "progress.md"

            written_files = sorted(
                p for p, info in file_registry.items()
                if info.get("last_action") in ("write_file", "edit_file")
            )

            incomplete_entry = (
                f"\n## {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
                f"### 未完成的工作\n"
                f"- [ ] 任务未完成，已达到最大工具调用轮数限制（{self.config.max_tool_rounds} 轮）\n"
            )
            if written_files:
                incomplete_entry += (
                    f"### 已完成的文件（{len(written_files)} 个）\n"
                    + "\n".join(f"- [x] `{p}`" for p in written_files)
                    + "\n"
                )
            incomplete_entry += (
                "- [ ] 用户说'继续'时，请从上次中断处继续，不要从头开始\n"
            )
            try:
                existing = changelog_file.read_text(encoding="utf-8") if changelog_file.exists() else ""
                changelog_file.write_text(existing + incomplete_entry, encoding="utf-8")
                self.config.memory_bank_changelog = (existing + incomplete_entry).strip()
                logger.info("[Loop] 已自动记录未完成的工作到 changelog.md")
            except Exception as e:
                logger.warning(f"[Loop] 写入 changelog.md 失败: {e}")

            self._auto_save_progress(
                file_registry, self.config.max_tool_rounds, user_task_desc
            )

        detail = await self._emit_unfinished("⚠️ 轮数已用尽，尚未完成：")
        return self._finalize(
            final_response="[达到最大工具调用轮数限制]" + (f"\n\n{detail}" if detail else ""),
            executions=executions,
            rounds=self.config.max_tool_rounds,
            total_tokens=total_tokens,
            completion_reason="max_rounds",
        )
