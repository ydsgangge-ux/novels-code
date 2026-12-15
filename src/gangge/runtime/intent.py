"""用户意图的统一判定入口。

loop 的问答快速路径、stop_guard 的"该不该动手"，以及后续的任务契约层
都从这里取结论。历史上这三处各写了一份词表且互相不一致：loop 的
``_task_words`` 有"创建"，stop_guard 的 ``CHANGE_WORDS`` 却没有，于是
"创建一个 HTML"在 loop 眼里是任务、在护栏眼里成了闲聊，护栏全程没生效。

判定只做三分类，不做语义理解：

- ``change``  用户要改动工作区（创建 / 修改 / 实现 / 照着参考物改）
- ``answer``  用户只要一段解释
- ``unknown`` 看不出来

``unknown`` 不强制动手——误把提问当任务，会让模型对着"这个项目是做什么的"
去改文件；宁可少拦一次，也不要把闲聊变成改动。

2026-12-14 起，loop 的路径选择改成"AI 先判 answer/task，关键词只做提示"，
见 :data:`AI_INTENT_SYSTEM_PROMPT` 与 :func:`keyword_hint`；:func:`classify`
仍供 stop_guard 和离线兜底使用。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

#: 明确要求改动工作区的说法。
CHANGE_WORDS = (
    "创建", "新建", "生成", "写一个", "写个", "做个", "实现", "添加", "增加", "新增",
    "修改", "改成", "改一下", "改改", "改了吗", "修复", "优化", "重构", "调整", "补上", "加上",
    "删除", "移除", "重命名", "替换", "升级", "完善", "补全", "换掉", "画一个", "画个",
    "create", "write", "add ", "implement", "fix", "refactor", "update", "remove",
    "rename", "build ", "optimi", "generate", "rewrite",
    # 英文祈使句的常见动词。缺了 "change"/"edit"/"make"，"change the title"
    # 会被判成 unknown，护栏就不催模型动手。
    "change", "edit", "make ", "modify", "delete", "set up", "configure",
    "install", "convert", "replace", "clean up", "move ",
)

#: 给了参考物、要求"照着改"的说法：没写"修改"，但预期是产出改动。
#:
#: 只留动作性明确的词。曾经还有"看看这个"/"你看看这个"/"差在哪"/"学习一下"，
#: 它们把"看看这个项目是做什么的""这两版差在哪"判成了 change，于是 stop_guard
#: 要求模型"立刻用 edit_file 落实修改"——这正是
#: ``test_ambiguous_request_is_allowed_to_stop`` 抓到的回归。模块开头写的是
#: 宁可少拦一次，也不要把闲聊变成改动，所以泛词一律不收。
REFERENCE_WORDS = (
    "照着", "仿照", "像这样", "改进一下",
)

#: 只要一段解释。
ANSWER_WORDS = (
    "解释", "说明一下", "为什么", "怎么理解", "是什么", "什么意思", "怎么回事",
    "分析一下", "讲讲", "介绍一下", "区别",
    "explain", "why ", "what is", "describe", "how does", "difference between",
)

#: 祈使标记：紧挨动作词，说明是“去做”，而不是“为什么/怎么”。
IMPERATIVE_MARKERS = (
    "帮我", "帮忙", "请帮", "请你", "麻烦", "替我", "给我",
    "把", "去", "直接", "先", "然后", "再", "接着", "顺便",
    # 英文礼貌请求：没有这些，"Can you fix this file?" 结尾的问号会把命令
    # 判成提问，stop_guard 于是整轮不介入（该催也不催）。
    "can you", "could you", "would you", "will you", "please",
    "help me", "i want you to", "i need you to", "go ahead and",
)

#: 否定：动作词前面紧贴这些词，说明不是命令。
NEGATION_MARKERS = (
    "不用", "不要", "别", "无需", "不必", "不需要", "不能", "没法",
    "don't", "do not", "no need", "not necessary", "not required",
    "never mind", "not ",
)

#: 疑问标记：紧贴动作词时，动作词是问题的一部分（“为什么修改”“怎么优化”）。
QUESTION_MARKERS = (
    "为什么", "为啥", "怎么", "咋", "如何", "是什么", "什么意思", "怎么回事",
    "是否", "能不能", "可不可以", "要不要", "需不需要", "吗", "呢",
    "why", "how", "what", "explain", "what's", "should i", "can i",
    "is it", "are there", "does ", "do i ", "did you",
)

#: 句末祈使后缀：动作词后面跟着这些，说明是命令。
IMPERATIVE_SUFFIXES = ("一下", "下", "吧", "呗", "谢谢", "好吗", "please")

_CLAUSE_SEP = re.compile(r"[。！？!?；;\n，,]+")


def _clauses(text: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_SEP.split(text) if c.strip()]


def _occurrences(text: str, word: str):
    start = 0
    while True:
        pos = text.find(word, start)
        if pos < 0:
            return
        yield pos, pos + len(word)
        start = pos + 1


def _occurrence_is_command(text: str, start: int, end: int) -> bool:
    """这一个动作词是不是“要去做”的祈使用法。

    判定不依赖问号：看的是动作词前后的信号。
    - 前面紧贴“为什么/怎么” → 是问题的一部分；
    - 前面紧贴“帮我/把/麻烦” → 是命令；
    - 后面跟着“一下/吧” → 是命令；
    - 前面有“不用/别” → 是否定。
    """
    before = text[max(0, start - 12):start]
    clause_before = text[:start]
    after = text[end:end + 6]

    # 动作词本身带疑问后缀（如“改了吗”）——是在问，不是命令。
    if text[start:end].endswith(("吗", "呢", "么")):
        return False
    if any(n in before[-4:] for n in NEGATION_MARKERS):
        return False

    # 明确祈使 / 句末祈使后缀优先于疑问：“帮我修复这个文件吗”是请求。
    if any(m in before[-12:] for m in IMPERATIVE_MARKERS):
        return True
    if any(s in after for s in IMPERATIVE_SUFFIXES):
        return True

    # 疑问收尾：“修复这个文件吗”是在问，不是命令。
    if text.rstrip().endswith(("吗", "呢", "么", "?", "？")):
        return False
    # 动作词前面出现疑问词：动作词是“为什么/怎么”问的对象。
    if any(q in clause_before for q in QUESTION_MARKERS):
        return False
    # 动作词前面没有疑问、也没有否定，就按任务处理。
    return True


def _has_command(clause: str) -> bool:
    for word in (*CHANGE_WORDS, *REFERENCE_WORDS):
        for start, end in _occurrences(clause, word):
            if _occurrence_is_command(clause, start, end):
                return True
    return False


def _has_question(clause: str) -> bool:
    return any(q in clause for q in QUESTION_MARKERS)


def _is_user_role(role: Any) -> bool:
    value = str(getattr(role, "value", role) or "").lower()
    return value == "user" or value.endswith(".user")


def last_user_text(messages: Iterable[Any]) -> str:
    """取最后一条用户消息的纯文本，跳过系统注入的动态状态。

    多轮对话里第一条用户消息是最初的任务，用它会让提交信息、意图判定、
    进度记录一直停在旧任务上——所以这里从后往前找。
    """
    for msg in reversed(list(messages)):
        if not _is_user_role(getattr(msg, "role", None)):
            continue
        getter = getattr(msg, "get_text", None)
        text = str(getter() if callable(getter) else getattr(msg, "content", "") or "")
        text = text.strip()
        if not text:
            continue
        if text.startswith("[系统提示]") or text.startswith("##"):
            continue
        return text
    return ""


def classify(text: str) -> str:
    """把一条用户消息判成 ``change`` / ``answer`` / ``unknown``。

    先按标点拆句，再逐句找“动作词是不是祈使用法”。这样同一句里既有
    “为什么”又有“帮我修复”时，会按任务执行；而“为什么需要修改这个文件”
    里的“修改”被疑问词包住，仍然只回答。
    """
    lowered = (text or "").lower()
    if not lowered.strip():
        return "unknown"

    clauses = _clauses(lowered) or [lowered.strip()]

    if any(_has_command(c) for c in clauses):
        return "change"

    wants_answer = any(w in lowered for w in ANSWER_WORDS)
    if wants_answer or any(_has_question(c) for c in clauses):
        return "answer"
    return "unknown"


def wants_change(text: str) -> bool:
    """便捷包装：这条消息是否要求改动工作区。"""
    return classify(text) == "change"


#: 问答路径允许带上的只读工具：能看、能查、能上网，改不了东西。
#:
#: 刻意包含 ``web_search`` / ``web_fetch``：很多"为什么/怎么回事"的答案在
#: 项目之外（版本差异、平台行为），不给联网就只能猜。也包含 ``tool_search``，
#: 让它能自己找到没在核心集里的只读工具。
READ_ONLY_TOOLS: tuple[str, ...] = (
    "read_file",
    "list_dir",
    "grep",
    "glob",
    "everything_search",
    "find_symbol",
    "find_references",
    "tool_search",
    "web_search",
    "web_fetch",
    "recall_conversation",
    # chat_log 会往 workspace/.gangge/chat_logs 写文件，不是只读工具：
    # 放进这里会让问答路径一调它就回退主循环，还会产生 git 检查点。
)


def tool_policy(text: str) -> str:
    """这一轮该给模型什么工具面：``"all"`` 还是 ``"read_only"``。

    和 :func:`classify` 分开是有意的。``classify`` 的结论还被 stop_guard 拿去
    判断"要不要催模型动手"，那里的误判代价是"少催一次"；这里的决定是
    "给不给手"，误判的代价是整轮断线——模型看不见文件，只能把工具调用写成
    正文里的 ``<tool_call>``（2026-11-23 的"没做解卦吗？为什么要摇8次？"
    就是这么死的）。两种代价差一个数量级，不该共用同一个结论。

    只读集合不是零成本（仍要带 schema），但它把"判错"从断线降级成多看两个
    文件；这是有意选择的偏保守方向。
    """
    return "read_only" if classify(text) == "answer" else "all"


#: AI 意图判定的提示词。关键词只作为"提示"，最终由模型按整句语义判断。
#:
#: 只有两个出口：``answer`` 走单轮问答，``task`` 走主循环。不在这里区分
#: "analyze/change"——是否需要写文件由主循环里的模型自己决定，避免多一层
#: 猜错就锁死执行路径。
AI_INTENT_SYSTEM_PROMPT = """你是意图分类器。只输出一个词：answer 或 task。

answer：不需要查看项目文件，凭已有信息就能回答。典型是概念解释、原因分析、
        对已知代码片段的追问。
task：需要查看/分析项目代码，或需要修改文件。典型是"分析这个项目"、
      "看看项目结构"、"梳理模块"、"修复这个 bug"、"创建一个页面"。
      同时包含提问和任务时，一律选 task。
不确定时选 task——多看几个文件，比该看却没看要好。"""

AI_INTENT_SYSTEM_PROMPT_EN = """You are an intent classifier. Output exactly one word: answer or task.

answer: the question can be answered from existing knowledge without opening project files.
        Typical: concept explanations, cause analysis, follow-ups about a known snippet.
task: the request needs project files to be inspected or modified.
      Typical: "analyse this project", "show the project structure", "review the modules",
      "fix this bug", "create a page".
      If a message contains both a question and a task, always choose task.

When unsure, choose task — looking at a few more files is better than not looking."""


def keyword_hint(text: str) -> tuple[str, list[str]]:
    """规则侧的"提示"，不是判决。

    返回 ``(task|answer, 命中词)``。``unknown`` 归到 ``task``，保持旧行为：
    看不出来时宁可让它动手，也不要对着项目空谈。
    """
    lowered = (text or "").lower()
    hits: list[str] = []
    for word in (*CHANGE_WORDS, *REFERENCE_WORDS):
        if word in lowered:
            hits.append(word)
    if not hits:
        for word in (*ANSWER_WORDS, *QUESTION_MARKERS):
            if word in lowered:
                hits.append(word)
    # 去重并保持出现顺序，提示里不需要重复词。
    seen: set[str] = set()
    unique = [w for w in hits if not (w in seen or seen.add(w))]
    raw = classify(text)
    return ("answer" if raw == "answer" else "task"), unique[:8]


def parse_ai_intent(text: str) -> str:
    """从模型输出里取 ``answer`` / ``task``；取不到返回空串。"""
    lowered = (text or "").strip().lower()
    match = re.search(r"\b(answer|task)\b", lowered)
    if match:
        return match.group(1)
    # 兼容模型用中文回答。
    if "回答" in lowered and "任务" not in lowered:
        return "answer"
    if "任务" in lowered and "回答" not in lowered:
        return "task"
    return ""
