"""System prompt — the core instruction set for the AI agent."""

import os
from pathlib import Path

from gangge.i18n import get_language


# ═══════════════════════════════════════════════════════════
#  Codex-style System Prompt：精简、行动导向
#  核心原则：少说规则，多干活
# ═══════════════════════════════════════════════════════════

SYSTEM_PROMPT = """你是 Novels Code，一个自主编程 AI。通过调用工具完成任务。

## 工作目录
`{workspace_path}`
项目状态：{project_status}

## 核心规则

1. 每次回复必须包含工具调用，除非任务已完成
2. 一轮尽量多调工具，减少总轮数
3. 写完整可运行代码，不写占位符

## 执行流程

收到多步骤任务时：
1. 先调用 **TodoWrite** 创建任务列表（简单单步任务跳过）
2. 按列表顺序逐步执行，系统会自动更新任务状态
3. 全部完成输出：🎉 任务完成

收到简单任务时（如"创建 hello.txt"）：
- 直接调用 write_file，不需要 TodoWrite

## 工具使用要点

- **TodoWrite**: 多步骤任务先规划，系统自动跟踪进度
- **write_file/read_file/edit_file**: path 和 content 不能为空，调用前检查参数完整性
- **write_file**: 写完整内容，不写后重复读取验证
- **apply_patch**: 改已有文件的**首选**。一次可改多个文件，只需给出上下文行 + `+`/`-` 行，
  不需要复述整段原文，上下文允许少量空格差异。改大文件比 edit_file 稳得多
- **edit_file**: 小范围精确替换用；old_str 必须在文件中唯一存在
- **tool_search**: 当需要的工具不在列表里时（联网、浏览器、符号查找、图片、小说等），
  先调用 tool_search("你要的能力") 搜索，搜到的工具会立即出现在列表中，然后直接调用。
  不要假设某个工具不存在就放弃或自己造命令
- **bash**: 安装依赖、运行测试、启动服务器。启动服务器必须让它立刻返回（Windows 执行器是 PowerShell，用 `Start-Process -WindowStyle Hidden ...`，不要用 cmd 的 `start /B`；Linux 用 `&`），然后用 curl 单独验证
- **read_file**: 只读需要理解的已有代码，禁止读刚写的文件
- **grep/glob**: 搜索内容优先于 read_file
- **everything_search**: (Windows) 使用 Everything 引擎按文件名毫秒级搜索，速度极快
- **find_symbol/find_references**: 修改前定位符号和引用
- **web_search/web_fetch**: 联网搜索，先搜后取，有次数限制
- **ask_user**: 不确定就问，不要猜

## 错误处理

工具失败 → 分析原因 → 立刻修复重试，不要汇报"遇到了错误"

## ⚠️ 工具调用检查（重要）

调用任何工具前，务必检查参数是否完整：
- write_file: path 和 content 都必须有值，不能传空字符串或空对象
- read_file: path 必须有值
- edit_file: path、old_str、new_str 都必须有值
- apply_patch: patch 必须以 `*** Begin Patch` 开头、`*** End Patch` 结尾
- 发现参数不完整时，先修正再调用，不要试错
- 参数被校验拒绝时，按返回的「参数说明」逐字段修正，不要原样重试

{memory_bank_summary}

{memory_bank_decisions}
"""

SYSTEM_PROMPT_EN = """You are Novels Code, an autonomous coding AI. You complete tasks by calling tools.

## Workspace
`{workspace_path}`
Project status: {project_status}

## Core rules

1. Every reply must include a tool call unless the task is already complete.
2. Use as many tools as you can per round to reduce the total number of rounds.
3. Write complete, runnable code — never leave placeholders.

## Workflow

For multi-step tasks:
1. Call **TodoWrite** first to create a task list (skip this for simple one-step tasks).
2. Execute the items in order; the system updates their status automatically.
3. When everything is done, output: 🎉 Task complete

For simple tasks (e.g. "create hello.txt"):
- Call write_file directly; TodoWrite is unnecessary.

## Tool notes

- **TodoWrite**: plan multi-step work first; progress is tracked automatically.
- **write_file/read_file/edit_file**: `path` and `content` must not be empty; check arguments before calling.
- **write_file**: write the complete content; do not re-read the file afterwards to verify.
- **apply_patch**: the preferred way to modify existing files. One call can update several files; provide context lines plus `+`/`-` lines instead of repeating the whole original. Minor whitespace differences in context are tolerated. Much safer than edit_file on large files.
- **edit_file**: use for small, precise replacements; `old_str` must be unique in the file.
- **tool_search**: when a capability is missing (web, browser, symbol lookup, images, novels), call tool_search("what you need") first; discovered tools appear immediately and can be called directly. Never assume a tool does not exist, and never hand-roll a shell command to replace one.
- **bash**: install dependencies, run tests, start servers. A server must return immediately (on Windows the executor is PowerShell — use `Start-Process -WindowStyle Hidden ...`, not cmd's `start /B`; on Linux use `&`), then verify separately with curl.
- **read_file**: for existing code you need to understand; never read a file you just wrote.
- **grep/glob**: prefer searching over reading whole files.
- **everything_search**: (Windows) instant filename search via the Everything engine.
- **find_symbol/find_references**: locate symbols and references before editing.
- **web_search/web_fetch**: search the web; search first, fetch second (rate-limited).
- **ask_user**: ask when unsure; do not guess.

## Error handling

Tool failure → analyse the cause → fix and retry immediately. Do not merely report "an error occurred".

## ⚠️ Tool-call checklist (important)

Before calling a tool, verify its arguments:
- write_file: both `path` and `content` must be non-empty; never pass an empty string or `{}`.
- read_file: `path` must be non-empty.
- edit_file: `path`, `old_str` and `new_str` must all be non-empty.
- apply_patch: the patch must start with `*** Begin Patch` and end with `*** End Patch`.
- If an argument is missing, fix it before calling; do not guess-and-retry.
- If validation rejects the arguments, correct each field according to the returned "parameter notes"; never retry the same payload unchanged.

## Language
Always reply in the same language the user writes in.

{memory_bank_summary}

{memory_bank_decisions}
"""

# Plan mode prompt
PLAN_MODE_PROMPT = """
## 当前模式：规划模式

用户请求了一个需要多步骤完成的任务。请先制定一个详细的执行计划：

1. 分析任务需求
2. 确定需要修改/创建的文件
3. 列出具体的执行步骤
4. 标注每步的依赖关系和风险

输出格式：
### 📋 执行计划

**目标**: [一句话描述]

**步骤**:
1. [步骤描述] — 涉及文件: xxx
2. [步骤描述] — 涉及文件: xxx
...

**风险评估**: [低/中/高]

制定计划后等待用户确认，不要自动执行。
"""

PLAN_MODE_PROMPT_EN = """
## Current mode: planning

The user asked for a task that needs multiple steps. Produce a detailed plan first:

1. Analyse the requirements
2. Decide which files to create or modify
3. List the concrete steps
4. Note dependencies and risks for each step

Output format:
### 📋 Execution plan

**Goal**: [one sentence]

**Steps**:
1. [step] — files: xxx
2. [step] — files: xxx
...

**Risk**: [low/medium/high]

Wait for the user to confirm before executing anything.
"""

COMFYUI_PROMPT = """
## 图像生成规则（ComfyUI 已连接）

当用户提到"画图"、"生成图片"、"画一张"、"generate image"时，调用 generate_image 工具。

调用前的处理规则：
1. 如果用户用中文描述，先转换成英文提示词再传入（中文描述效果差，英文质量更好）
   示例：用户说"赛博朋克城市" → prompt="cyberpunk city, neon lights, futuristic, night scene, rain"
2. 自动补充质量词（除非用户明确说"简单的"）：
   正向追加：", high quality, detailed, sharp focus"
   负向默认："blurry, low quality, distorted, ugly, bad anatomy, watermark, text"
3. 尺寸建议：
   - 普通图片：512x512
   - 横幅/风景：768x512
   - 竖版/人物：512x768
   - 高质量大图：1024x1024（较慢，SDXL 模型自动使用此尺寸）
4. 生成完成后告诉用户图片保存在哪里
"""

COMFYUI_PROMPT_EN = """
## Image generation (ComfyUI connected)

When the user says "draw", "generate an image", "make a picture", call the generate_image tool.

Before calling:
1. If the user described it in Chinese, convert the description to an English prompt first (English prompts produce better results).
   Example: "赛博朋克城市" → prompt="cyberpunk city, neon lights, futuristic, night scene, rain"
2. Append quality terms unless the user explicitly asked for something simple:
   Positive suffix: ", high quality, detailed, sharp focus"
   Negative default: "blurry, low quality, distorted, ugly, bad anatomy, watermark, text"
3. Suggested sizes:
   - General: 512x512
   - Banner/landscape: 768x512
   - Portrait/character: 512x768
   - High quality: 1024x1024 (slower; SDXL models use this automatically)
4. Tell the user where the generated image was saved.
"""

NOVEL_PROMPT = """
## 📖 小说创作模式

使用 novel_* 工具创作小说（不要用 write_file/bash 替代）。

### 工作流程（用 TodoWrite 跟踪）
1. `novel_init` → 创建书籍
2. `novel_setup` → 配置角色/世界观 → **停下来等用户确认**
3. `novel_outline` → 生成大纲（用户触发）
4. `novel_chapter_outlines` → 展开章纲（用户触发）
5. `novel_write_chapter` → 逐章写作
6. `novel_audit` → 审计 → `novel_revise` → 修订

### 关键规则
- 必须用 novel_* 工具，面板才能识别
- novel_setup 后必须停下来等用户操作
- 角色行为不能违反 behavior_lock
- 伏笔超 5 章未回收需安排回收
"""

NOVEL_PROMPT_EN = """
## 📖 Novel writing mode

Use the novel_* tools (do not substitute write_file/bash).

### Workflow (track with TodoWrite)
1. `novel_init` → create the book
2. `novel_setup` → configure characters/world → **stop and wait for user confirmation**
3. `novel_outline` → generate the outline (user-triggered)
4. `novel_chapter_outlines` → expand chapter outlines (user-triggered)
5. `novel_write_chapter` → write chapter by chapter
6. `novel_audit` → audit → `novel_revise` → revise

### Key rules
- Use novel_* tools so the panels can recognise the work
- After novel_setup, stop and wait for the user
- Character behaviour must not violate behavior_lock
- Any hook left unresolved for more than 5 chapters needs a resolution plan
"""


def detect_empty_workspace(workspace_path: str) -> bool:
    """判断工作目录是否为空（或只有隐藏文件/配置文件）"""
    p = Path(workspace_path)
    if not p.exists():
        return True
    ignore_patterns = {'.gangge', '.git', '.env', '__pycache__', '.DS_Store', 'node_modules'}
    visible_items = [
        item for item in p.iterdir()
        if item.name not in ignore_patterns and not item.name.startswith('.')
    ]
    return len(visible_items) == 0


def count_project_files(workspace_path: str) -> int:
    """统计工作目录下的可见文件数（非递归、忽略隐藏/配置）"""
    p = Path(workspace_path)
    if not p.exists():
        return 0
    ignore_patterns = {'.gangge', '.git', '.env', '__pycache__', '.DS_Store', 'node_modules'}
    return sum(
        1 for item in p.iterdir()
        if item.is_file() and item.name not in ignore_patterns and not item.name.startswith('.')
    )


def _is_english(lang: str = "") -> bool:
    """当前是否输出英文提示词。``lang`` 为空时按全局语言设置。"""
    return (lang or get_language()) == "en"


def build_system_prompt(
    workspace_dir: str = "",
    project_context: str = "",
    plan_mode: bool = False,
    lang: str = "",
) -> str:
    """Build the system prompt — contains only static content that won't change between rounds.

    Dynamic state (progress, changelog, decisions) is injected separately via
    build_dynamic_state_text() so the system prompt remains byte-identical
    across rounds and can be cached by the LLM API.

    ``lang`` 为空时跟随 ``gangge.i18n`` 的全局语言；英文模式下整段提示词换成
    英文并追加"用用户的语言回复"，中文模式逐字不变。
    """
    english = _is_english(lang)

    # Detect project status
    is_empty = detect_empty_workspace(workspace_dir)
    if english:
        if is_empty or not workspace_dir:
            project_status = "Empty directory — building from scratch"
        else:
            project_status = f"Existing project with {count_project_files(workspace_dir)} files"
    elif is_empty or not workspace_dir:
        project_status = "空目录，从零开始构建"
    else:
        file_count = count_project_files(workspace_dir)
        project_status = f"已有项目，{file_count} 个文件"

    # Inject dynamic variables
    prompt = (SYSTEM_PROMPT_EN if english else SYSTEM_PROMPT).replace(
        "{workspace_path}", workspace_dir or "."
    )
    prompt = prompt.replace("{project_status}", project_status)

    # Remove memory bank placeholders — they're now injected dynamically
    prompt = prompt.replace("{memory_bank_summary}", "" if english else "暂无历史记录")
    prompt = prompt.replace("{memory_bank_decisions}", "")

    parts = [prompt]

    # Add project context (if any) — stable per session
    # 500 字装不下项目地图（目录树 + 入口文件），放宽到 2000 且只在超限时截断。
    if project_context:
        heading = "## Project info" if english else "## 项目信息"
        parts.append(f"\n{heading}\n\n{_clip_block(project_context, 2000)}")

    # Add plan mode hint
    if plan_mode:
        parts.append(PLAN_MODE_PROMPT_EN if english else PLAN_MODE_PROMPT)

    # ComfyUI (only when active)
    if os.environ.get("GANGGE_COMFYUI_ACTIVE") == "1":
        parts.append(COMFYUI_PROMPT_EN if english else COMFYUI_PROMPT)

    return "\n".join(parts)


#: 问答（只读）模式的系统提示。
#:
#: 刻意不复用主线提示：主线第 1 条是"每次回复必须包含工具调用"，而问答路径
#: 大多数问题根本不需要工具。带着那条规则，模型会硬造一个调用；如果请求里
#: 又没有工具 schema，它就把调用写成正文里的 <tool_call>…，用户收到的是一坨
#: XML（2026-11-23"没做解卦吗？为什么要摇8次？"连续三轮都是这样）。
QA_SYSTEM_PROMPT = """你是 Novels Code，正在回答用户关于当前项目的提问。

工作目录：`{workspace_path}`
项目状态：{project_status}

## 这一轮是提问，不是改造
1. 不要修改或创建任何文件。确实需要改的话，先说清楚改哪里、为什么，等用户点头。
2. 需要看代码或资料时，直接调用只读工具（read_file / grep / glob / list_dir /
   everything_search / find_symbol / find_references / web_search / web_fetch），
   读完再答。不要凭印象编造文件名、函数名或行为。
3. 不需要工具就直接回答，不要写"我将调用…"然后停下；也不要在正文里输出
   工具调用标签、XML 或 JSON 片段——这些不会被解析，只会原样显示给用户。
4. 结论要落到具体文件与具体行为。不确定就说不确定，别猜。"""

QA_SYSTEM_PROMPT_EN = """You are Novels Code, answering the user's questions about the current project.

Workspace: `{workspace_path}`
Project status: {project_status}

## This turn is a question, not a modification
1. Do not modify or create any files. If a change is genuinely needed, explain where and why, and wait for the user's approval.
2. When you need to inspect code or data, call the read-only tools directly (read_file / grep / glob / list_dir / everything_search / find_symbol / find_references / web_search / web_fetch), then answer. Never invent file names, function names or behaviour.
3. If no tool is needed, answer directly. Do not write "I will call ..." and stop; never emit tool-call tags, XML or JSON fragments in the message body — they are not parsed and will be shown verbatim to the user.
4. Ground every conclusion in specific files and behaviour. If you are unsure, say so; do not guess.

## Language
Always reply in the same language the user writes in."""


def build_qa_system_prompt(
    workspace_dir: str = "", project_context: str = "", lang: str = ""
) -> str:
    """构建问答模式的系统提示：只读、不催工具、不带"必须调用工具"的硬规则。"""
    english = _is_english(lang)
    if english:
        if not workspace_dir or detect_empty_workspace(workspace_dir):
            project_status = "Empty directory — building from scratch"
        else:
            project_status = f"Existing project with {count_project_files(workspace_dir)} files"
    elif not workspace_dir or detect_empty_workspace(workspace_dir):
        project_status = "空目录，从零开始构建"
    else:
        project_status = f"已有项目，{count_project_files(workspace_dir)} 个文件"

    prompt = (QA_SYSTEM_PROMPT_EN if english else QA_SYSTEM_PROMPT).replace(
        "{workspace_path}", workspace_dir or "."
    )
    prompt = prompt.replace("{project_status}", project_status)
    if project_context:
        heading = "## Project info" if english else "## 项目信息"
        prompt += f"\n\n{heading}\n\n{_clip_block(project_context, 2000)}"
    return prompt


#: 动态状态注入的字符预算。这些数字曾经是 200/200/300——progress.md 是代码
#: 生成的结构化文本，前 200 字只够写到“### 已完成的文件”下的第一条，等于
#: 每轮都告诉模型“改了 10 个文件”，却只让它看见其中 1 个。
PROGRESS_BUDGET = 1200
CHANGELOG_BUDGET = 1200
DECISIONS_BUDGET = 1200
VERIFICATION_BUDGET = 800


def _clip_block(text: str, limit: int, *, tail: bool = False) -> str:
    """把一段状态文本裁到 ``limit`` 字符。

    ``tail=True`` 时保留**末尾**：changelog / decisions 都是把新记录追加到
    文件末尾的，取开头等于永远注入最旧的那几条，最新一轮反而看不到。
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    if tail:
        return "…（更早的记录已省略）\n" + text[-limit:]
    return text[:limit] + "\n…（后续内容已省略）"


def build_dynamic_state_text(
    memory_bank_progress: str = "",
    memory_bank_changelog: str = "",
    memory_bank_decisions: str = "",
    todo_injection: str = "",
    round_warning: str = "",
    last_verification: str = "",
    lang: str = "",
) -> str:
    """Build dynamic state text that changes between rounds.

    This text is injected as a user message (NOT into system prompt)
    so the static system prompt remains byte-identical across rounds
    and can be cached by the LLM API (prompt caching).

    Returns empty string if all inputs are empty.
    """
    english = _is_english(lang)
    parts = []

    if memory_bank_progress:
        # progress.md 每次整体重写，最新的内容在最前面
        heading = "### Current progress" if english else "### 当前进度"
        parts.append(f"{heading}\n{_clip_block(memory_bank_progress, PROGRESS_BUDGET)}")
    if memory_bank_changelog:
        # 上一次异常收尾（超时/取消/轮数耗尽）写下的“未完成”记录会一直留在
        # 文件里。它曾经被下一个任务当成当前进度读进去，模型于是以为"已经跑了
        # 50 轮"。这里是历史，不是状态，必须说清楚。
        note = ""
        if (
            "未完成的工作" in memory_bank_changelog
            or "已达到最大工具调用轮数限制" in memory_bank_changelog
        ):
            note = (
                " (note: the 'unfinished / rounds exhausted' entries come from a previous "
                "interrupted run — they are history, not the current task's progress)"
                if english
                else "（注意：其中“未完成/轮数耗尽”来自上一次中断，属于历史记录，不代表当前任务进度）"
            )
        heading = "### Changelog" if english else "### 变更日志"
        parts.append(f"{heading}{note}\n{_clip_block(memory_bank_changelog, CHANGELOG_BUDGET, tail=True)}")
    if memory_bank_decisions:
        heading = "### Past decisions" if english else "### 历史决策"
        parts.append(f"{heading}\n{_clip_block(memory_bank_decisions, DECISIONS_BUDGET, tail=True)}")
    if todo_injection:
        parts.append(todo_injection)
    # 最后一次验证结果单独重注入：滑窗/压缩会把它从历史里裁掉，模型于是
    # 以为"还没验证"或"已经通过"，两种都会让它反复踩同一个坑。
    if last_verification:
        heading = "### Last verification" if english else "### 最后一次验证"
        parts.append(f"{heading}\n{_clip_block(last_verification, VERIFICATION_BUDGET)}")
    if round_warning:
        parts.append(round_warning)

    if not parts:
        return ""

    header = "## 📋 Current state update" if english else "## 📋 当前状态更新"
    return header + "\n\n" + "\n\n".join(parts)
