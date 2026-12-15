"""思考开关到请求参数的映射。

自建 Qwen（vLLM / SGLang / llama.cpp）只有 ``enable_thinking`` 布尔开关，
没有 low/high 档位；这里锁住"非 off 一律 true、off 一律 false"的行为，
避免以后又退化成"什么都不发"。
"""

from __future__ import annotations

import pytest

from gangge.layer5_llm.thinking import plan_thinking


class TestCustomQwen:
    def test_off_turns_thinking_off(self):
        plan = plan_thinking("custom", "qwen4-35b-a3b", "off", 4096)
        assert plan.supported
        assert plan.extra_body == {
            "chat_template_kwargs": {"enable_thinking": False}
        }

    @pytest.mark.parametrize("level", ["low", "medium", "high"])
    def test_any_enabled_level_is_true(self, level):
        plan = plan_thinking("custom", "Qwen/Qwen3-32B", level, 4096)
        assert plan.supported
        assert plan.extra_body == {
            "chat_template_kwargs": {"enable_thinking": True}
        }

    def test_default_sends_nothing(self):
        plan = plan_thinking("custom", "qwen4-35b-a3b", "default", 4096)
        assert plan.supported
        assert plan.extra_body == {}

    def test_non_qwen_is_unsupported(self):
        plan = plan_thinking("custom", "llama-3.3-70b-instruct", "off", 4096)
        assert not plan.supported
        assert plan.extra_body == {}


class TestLocalEngines:
    def test_ollama_qwen4_uses_think(self):
        plan = plan_thinking("ollama", "qwen4:35b", "off", 4096)
        assert plan.supported
        assert plan.extra_body == {"think": False}

    def test_llamacpp_qwen_uses_template_kwargs(self):
        plan = plan_thinking("llamacpp", "qwen3-14b", "off", 4096)
        assert plan.supported
        assert plan.extra_body == {
            "chat_template_kwargs": {"enable_thinking": False}
        }

    def test_lmstudio_qwen_uses_template_kwargs(self):
        plan = plan_thinking("lmstudio", "qwen4-35b-a3b", "high", 4096)
        assert plan.supported
        assert plan.extra_body == {
            "chat_template_kwargs": {"enable_thinking": True}
        }
