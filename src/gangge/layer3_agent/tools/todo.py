"""TodoWrite tool — maintain a structured task list across loop rounds.

This is the single most important tool for keeping the agent on track.
Claude Code uses the same pattern: the model writes todos, the system
injects them back every round so the model never loses track of where it is.

Design principles:
- Model calls TodoWrite to create/update tasks
- Loop automatically injects current todo state as a system reminder
- No LLM thinking required to "remember" what to do next
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from gangge.layer3_agent.tools.base import BaseTool, ToolResult

logger = logging.getLogger(__name__)


# ── Global todo state (shared across tool instance and loop) ──

class TodoState:
    """State holder for the current todo list.

    The loop reads from this every round to inject into the system prompt.
    The model writes to this via the TodoWrite tool.

    ``storage_path`` is optional. When given, every mutation is mirrored to disk
    so the list survives a restart — and, more importantly, survives the
    next-request loop rebuild that used to reset it to empty.
    """

    def __init__(self, storage_path: str | Path | None = None):
        self._todos: list[dict] = []
        self._storage = Path(storage_path) if storage_path else None
        # Each todo: {"id": str, "content": str, "status": "pending"|"in_progress"|"completed", "priority": "high"|"medium"|"low"}
        if self._storage is not None:
            self._load()

    # ── persistence ──
    def _load(self) -> None:
        try:
            if not self._storage or not self._storage.is_file():
                return
            data = json.loads(self._storage.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._todos = [t for t in data if isinstance(t, dict)]
        except Exception:  # noqa: BLE001 - a corrupt file must not block a turn
            logger.debug("[Todo] 读取清单失败: %s", self._storage, exc_info=True)

    def _save(self) -> None:
        if not self._storage:
            return
        try:
            self._storage.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._storage.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._todos, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self._storage)
        except Exception:  # noqa: BLE001 - read-only workspace, locked file…
            logger.debug("[Todo] 写入清单失败: %s", self._storage, exc_info=True)

    def update(self, todos: list[dict]) -> None:
        """Replace the entire todo list (Claude Code style — no partial updates)."""
        self._todos = todos
        self._save()

    def get_all(self) -> list[dict]:
        """Return current todo list."""
        return list(self._todos)

    def get_pending(self) -> list[dict]:
        """Return only non-completed todos."""
        return [t for t in self._todos if t.get("status") != "completed"]

    def get_current(self) -> dict | None:
        """Return the first in_progress task, or the first pending task."""
        for t in self._todos:
            if t.get("status") == "in_progress":
                return t
        for t in self._todos:
            if t.get("status") == "pending":
                return t
        return None

    # Minimum productive tool hits before auto-completing a todo.
    # 1 hit = old behavior (too eager, causes false completions).
    # 2+ hits = requires the model to have done substantial work on this todo.
    def auto_advance(self, tool_name: str, tool_input: dict, success: bool) -> bool:
        """Auto-advance todo state based on tool execution result.

        禁用自动完成：auto_advance 导致频繁伪完成（模型只做了一两步
        操作就被系统标记为"完成"，然后所有 todo 都完成 → 自动退出）。
        现在改为只自动启动下一个 pending todo，不自动标记 completed。
        模型必须通过 TodoWrite 显式标记 completed。

        Returns True if state was changed.
        """
        # 不再自动完成 todo — 模型必须通过 TodoWrite 显式标记
        return False

    def format_for_injection(self) -> str:
        """Format the todo list for injection into the system prompt.

        Returns an empty string if no todos exist.
        """
        if not self._todos:
            return ""

        from gangge.i18n import get_language

        english = get_language() == "en"
        lines = ["## Current task list\n" if english else "## 当前任务列表\n"]
        for t in self._todos:
            status_icon = {
                "completed": "✅",
                "in_progress": "▶️",
                "pending": "⬜",
            }.get(t.get("status", "pending"), "⬜")
            content = t.get("content", "")
            lines.append(f"{status_icon} {content}")

        pending = self.get_pending()
        if pending:
            lines.append(
                f"\n{len(pending)} tasks remaining." if english
                else f"\n剩余 {len(pending)} 个任务未完成。"
            )
        else:
            lines.append("\nAll tasks completed!" if english else "\n所有任务已完成！")

        current = self.get_current()
        if current:
            label = "**Current task**" if english else "**当前任务**"
            lines.append(f"\n{label}: {current['content']}")

        return "\n".join(lines)

    def clear(self) -> None:
        """Clear all todos."""
        self._todos = []
        self._save()

    def mark_all_done(self) -> None:
        """Mark every remaining non-completed todo as completed.

        Used by the loop when a task stalls on self-imposed todos that can't
        progress, but the core deliverable has already been produced.
        """
        for t in self._todos:
            if t.get("status") != "completed":
                t["status"] = "completed"
        self._save()


# Module-level singleton — fallback for callers with no running loop.
_global_state = TodoState()

#: 当前任务正在维护的清单。
#:
#: 界面是按 500ms 轮询读取的：如果它读上面的模块级单例，就会出现"工具写 A、
#: 界面读 B"，右侧任务窗口永远是空的。所以由 loop 在构造时把这份 state
#: 发布出来，界面读"最新发布的那一份"。
_active_state: TodoState | None = None

#: 按工作目录复用的清单。
#:
#: 宿主（desktop）每发一条消息都会新建一个 loop。以前 list 的生命周期绑在
#: loop 上，于是用户说"继续"时新 loop 拿到的是空清单：界面被清空，注入给
#: 模型的也是空字符串 —— 模型完全看不见自己上一轮规划过什么，只能从头
#: 重新摸索。这里改成"同一工作目录共用一份"，并落盘到 .gangge/todos.json。
_states_by_workspace: dict[str, TodoState] = {}


def _workspace_key(workspace: str | Path | None) -> str | None:
    if not workspace:
        return None
    try:
        return str(Path(workspace).resolve())
    except Exception:  # noqa: BLE001
        return str(workspace)


def get_state_for(workspace: str | Path | None) -> TodoState:
    """同工作目录共用一份清单（跨消息、跨"继续"、跨重启）。

    没有 workspace 时退回模块级单例，保持原有行为。
    """
    key = _workspace_key(workspace)
    if key is None:
        return _global_state
    state = _states_by_workspace.get(key)
    if state is None:
        state = TodoState(storage_path=Path(key) / ".gangge" / "todos.json")
        _states_by_workspace[key] = state
    return state


def get_todo_state() -> TodoState:
    """Get the module-level todo state instance (fallback only)."""
    return _global_state


def publish_active_state(state: TodoState) -> None:
    """登记当前任务的清单，供界面镜像。后发布的覆盖先发布的。"""
    global _active_state
    _active_state = state


def get_active_state() -> TodoState:
    """界面读取用：优先正在跑的任务清单，没有就退回模块级单例。"""
    return _active_state or _global_state


class TodoWriteTool(BaseTool):
    """Create or update the task list.

    Call this tool to plan out your work. The system will automatically
    show you the current task list every round so you never lose track.

    <good-example>
    User: "Create a FastAPI project"
    → TodoWrite with todos: [
        {"id": "1", "content": "Create project structure", "status": "pending"},
        {"id": "2", "content": "Write main.py with FastAPI app", "status": "pending"},
        {"id": "3", "content": "Add API routes", "status": "pending"},
        {"id": "4", "content": "Run and verify", "status": "pending"}
      ]
    Then execute each step, updating status as you go.
    </good-example>

    <bad-example>
    Don't call TodoWrite for trivial single-step tasks like "create hello.txt".
    Just call write_file directly.
    </bad-example>
    """

    def __init__(self, state: TodoState | None = None):
        self._state = state or _global_state

    @property
    def name(self) -> str:
        return "TodoWrite"

    @property
    def description(self) -> str:
        return (
            "创建或更新任务列表。用于多步骤任务的规划和跟踪。"
            "调用后系统会在每轮自动显示当前任务进度，确保不会遗漏步骤。"
            "每次调用需提供完整的任务列表（不支持部分更新）。"
            "简单任务（如创建单个文件）不需要调用此工具。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "description": "完整的任务列表。每次调用提供全部任务，不支持部分更新。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "description": "任务唯一标识，如 '1', '2', '3'",
                            },
                            "content": {
                                "type": "string",
                                "description": "任务描述，如 '创建 main.py 入口文件'",
                            },
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "completed"],
                                "description": "任务状态：pending=待做, in_progress=进行中, completed=已完成",
                            },
                        },
                        "required": ["id", "content", "status"],
                    },
                },
            },
            "required": ["todos"],
        }

    async def execute(self, **kwargs: Any) -> ToolResult:
        todos = kwargs.get("todos")
        if not todos or not isinstance(todos, list):
            return ToolResult(
                output="❌ TodoWrite 需要 todos 参数（任务列表数组）",
                is_error=True,
            )

        # Validate each todo
        for i, todo in enumerate(todos):
            if not isinstance(todo, dict):
                return ToolResult(
                    output=f"❌ 第 {i+1} 个任务格式错误，必须是对象",
                    is_error=True,
                )
            if "id" not in todo or "content" not in todo or "status" not in todo:
                return ToolResult(
                    output=f"❌ 第 {i+1} 个任务缺少必要字段 (id/content/status)",
                    is_error=True,
                )
            if todo["status"] not in ("pending", "in_progress", "completed"):
                return ToolResult(
                    output=f"❌ 第 {i+1} 个任务状态无效: {todo['status']}，必须是 pending/in_progress/completed",
                    is_error=True,
                )

        # Update state
        self._state.update(todos)

        # Format confirmation
        total = len(todos)
        completed = sum(1 for t in todos if t["status"] == "completed")
        in_progress = sum(1 for t in todos if t["status"] == "in_progress")
        pending = sum(1 for t in todos if t["status"] == "pending")

        summary = f"任务列表已更新：共 {total} 个任务"
        if completed:
            summary += f"，✅ {completed} 已完成"
        if in_progress:
            summary += f"，▶️ {in_progress} 进行中"
        if pending:
            summary += f"，⬜ {pending} 待做"

        # Show current task
        current = self._state.get_current()
        if current:
            summary += f"\n\n当前任务: {current['content']}"

        return ToolResult(output=summary)
