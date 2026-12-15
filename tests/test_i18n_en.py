"""English path: prompts, tool descriptions, intent, guard messages.

中文是默认语言，任何英文改动都不能让中文路径变样。这里同时断言两侧。
"""

from __future__ import annotations

import pytest

from gangge.i18n import set_language, tr_ui, tool_desc
from gangge.layer3_agent.prompts.system import (
    build_qa_system_prompt,
    build_system_prompt,
)
from gangge.layer3_agent.tools.file_ops import ReadFileTool
from gangge.runtime.intent import classify
from gangge.runtime.plugins.schema_guard import SchemaGuard
from gangge.runtime.plugins.stop_guard import StopGuard


@pytest.fixture
def english():
    set_language("en")
    yield
    set_language("zh")


@pytest.fixture(autouse=True)
def _restore_zh():
    yield
    set_language("zh")


class TestPrompts:
    def test_chinese_prompt_is_unchanged(self):
        set_language("zh")
        prompt = build_system_prompt(workspace_dir="", project_context="")
        assert "你是 Novels Code" in prompt
        assert "空目录，从零开始构建" in prompt

    def test_english_prompt_speaks_english(self, english):
        prompt = build_system_prompt(workspace_dir="", project_context="")
        assert "You are Novels Code" in prompt
        assert "Empty directory" in prompt
        assert "same language the user writes in" in prompt
        assert "你是" not in prompt

    def test_english_qa_prompt(self, english):
        prompt = build_qa_system_prompt(workspace_dir="")
        assert "answering the user's questions" in prompt
        assert "same language the user writes in" in prompt


class TestToolDescriptions:
    def test_english_description(self, english):
        description = ReadFileTool().to_definition().description
        assert description.startswith("Read a file's contents")
        assert "读取文件内容" not in description

    def test_chinese_description_kept(self):
        set_language("zh")
        description = ReadFileTool().to_definition().description
        assert "读取文件内容" in description

    def test_unknown_tool_falls_back(self, english):
        assert tool_desc("no_such_tool", "中文兜底") == "中文兜底"


class TestIntentEnglish:
    @pytest.mark.parametrize(
        "text",
        [
            "Can you fix this file?",
            "Could you create a README?",
            "Please update the config.",
            "change the title",
            "add a new page",
        ],
    )
    def test_polite_requests_are_commands(self, text):
        assert classify(text) == "change"

    @pytest.mark.parametrize(
        "text",
        [
            "Why did you fix this?",
            "How does this work?",
            "What is the difference between these two?",
            "explain this function",
        ],
    )
    def test_questions_are_not_commands(self, text):
        assert classify(text) == "answer"

    def test_negation_is_not_a_command(self):
        assert classify("do not change anything") != "change"


class TestGuardEnglish:
    def _state(self, kind: str, note: str = "") -> dict:
        return {
            "round": 2,
            "user_task": "fix this file",
            "has_modified_files": True,
            "verified_after_write": False,
            "verification_kind": kind,
            "verification_note": note,
            "files_touched": ["notes.txt"],
            "tool_history": [{"name": "write_file", "is_error": False}],
        }

    def test_document_guard_message_is_english(self, english):
        directive = StopGuard({"max_nudges": 2}).decide(self._state("document", "空文件"))
        assert directive is not None
        message = directive.message
        assert "document validation failed" in message
        assert "pytest" not in message

    def test_code_guard_message_is_english(self, english):
        directive = StopGuard({"max_nudges": 2}).decide(self._state("code"))
        assert directive is not None
        assert "have not verified" in directive.message

    def test_chinese_guard_message_kept(self):
        set_language("zh")
        directive = StopGuard({"max_nudges": 2}).decide(self._state("document", "空文件"))
        assert directive is not None
        assert "文档校验没有通过" in directive.message


class TestSchemaGuardEnglish:
    def test_missing_field_message_is_english(self, english):
        problems = SchemaGuard._validate(
            {},
            {"properties": {"path": {"type": "string"}}},
            ["path"],
        )
        assert problems
        assert "Missing required field" in problems[0]

    def test_chinese_message_kept(self):
        set_language("zh")
        problems = SchemaGuard._validate(
            {},
            {"properties": {"path": {"type": "string"}}},
            ["path"],
        )
        assert "缺少必填字段" in problems[0]


class TestTrUi:
    def test_chinese_returns_input(self):
        set_language("zh")
        assert tr_ui("刷新") == "刷新"

    def test_english_translates(self, english):
        assert tr_ui("修改过的文件") == "the files you modified"

    def test_unknown_text_falls_back_to_chinese(self, english):
        assert tr_ui("这句没有英文翻译") == "这句没有英文翻译"
