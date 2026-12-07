"""OpenAI-compatible adapter.

Supports OpenAI, DeepSeek, Ollama — any provider that implements
the OpenAI Chat Completions API.

Includes automatic retry with exponential backoff for rate limits (429)
and transient server errors (5xx).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, AsyncIterator

from openai import AsyncOpenAI

from gangge.layer5_llm.base import (
    BaseLLM,
    ContentBlock,
    ContentType,
    LLMResponse,
    Message,
    Role,
    ToolDefinition,
)
from gangge.layer5_llm.thinking import deep_merge, infer_provider, plan_thinking

logger = logging.getLogger(__name__)

#: 本地推理服务：冷启动/排队会让首包远慢于云端；断开后也要显式关闭连接，
#: 服务端才会停止生成、释放显存（只丢客户端对象它们会继续跑）。
_LOCAL_PROVIDERS = {"ollama", "llamacpp", "lmstudio", "vllm"}


def _tail_is_repetitive(text: str, window: int = 6000) -> bool:
    """最近一段推理是不是在复读：同一句反复出现，几乎没有新内容。

    只看尾部（常数级开销）。真正的深度思考即使很长，尾段也在推进；
    复读的尾段是同一组句子循环。用它配合"总长门槛"才掐断，避免误伤
    正常的长推理（实测有 13 万字符的有效思考）。
    """
    tail = (text or "")[-window:]
    parts = [
        p.strip()
        for p in re.split(r"[。！？!?\n]+", tail)
        if len(p.strip()) >= 12
    ]
    if len(parts) < 8:
        return False
    counts: dict[str, int] = {}
    for part in parts:
        key = part[:60]
        counts[key] = counts.get(key, 0) + 1
    return max(counts.values()) >= 4 and len(counts) / len(parts) <= 0.5

# ── Retry configuration ──
MAX_RETRIES = 3
RETRY_BASE_DELAY = 2.0  # seconds
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _parse_extra_body(raw: str) -> dict[str, Any]:
    """解析 LLM_EXTRA_BODY（JSON）。写错时只警告，不影响启动。"""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("[LLM] LLM_EXTRA_BODY 不是合法 JSON，已忽略（%s）：%s", exc, text[:120])
        return {}
    if not isinstance(data, dict):
        logger.warning("[LLM] LLM_EXTRA_BODY 必须是 JSON 对象，已忽略：%s", text[:120])
        return {}
    return data


class OpenAICompatLLM(BaseLLM):
    """OpenAI-compatible LLM adapter (OpenAI / DeepSeek / Ollama)."""

    # Name fragments of models known to accept image blocks on OpenAI-compatible
    # endpoints. Everything else is treated as text-only, so the vision tool can
    # say "configure VISION_MODEL" rather than surface a provider 400.
    _VISION_HINTS = (
        "gpt-4o", "gpt-4.1", "gpt-4-turbo", "gpt-5", "chatgpt-4o",
        "claude", "gemini", "llava", "pixtral", "internvl", "minicpm-v",
        "-vl", "vl-", "vision", "glm-4v", "glm-4.5v", "omni", "qvq",
        "step-1v", "yi-vision",
    )

    def __init__(
        self,
        base_url: str,
        api_key: str = "not-needed",
        supports_vision: bool | None = None,
        provider: str = "",
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key)
        if supports_vision is None:
            supports_vision = self._guess_vision(self.model)
        self.supports_vision = supports_vision
        # 厂商标识：显式传入（registry / 桌面端）优先，否则从 base_url 猜。
        # 猜不出来就是 custom——这时不发任何厂商私有字段。
        # 先定厂商，再定看门狗：本地模型冷启动可能要几分钟，不能套用云端的 180s。
        self.provider = (provider or infer_provider(base_url) or "custom").lower()

        # 流式看门狗：首个 chunk / 相邻 chunk 之间允许的最长静默（秒），0 = 关闭。
        # 思考型模型只要还在吐 reasoning 增量就不会被判定为卡死——旧实现用的是
        # loop 层的 600s 总时长，思考久的请求会被整轮误杀。
        default_first_byte = "600" if self.provider in _LOCAL_PROVIDERS else "180"
        self._first_byte_timeout = float(
            os.environ.get("LLM_FIRST_BYTE_TIMEOUT", default_first_byte) or 0
        )
        self._idle_timeout = float(
            os.environ.get("LLM_IDLE_TIMEOUT", os.environ.get("LLM_TIMEOUT", "600")) or 0
        )
        self.thinking_plan = plan_thinking(
            self.provider, self.model, self.thinking_level, self.max_tokens
        )
        if self.thinking_plan.note:
            logger.debug(
                "[llm] thinking %s/%s level=%s supported=%s: %s",
                self.provider,
                self.model,
                self.thinking_level,
                self.thinking_plan.supported,
                self.thinking_plan.note,
            )
        # 用户手写的厂商扩展参数，优先级高于自动映射。
        # 例：LLM_EXTRA_BODY={"thinking":{"type":"disabled"}}
        self._extra_body = _parse_extra_body(os.environ.get("LLM_EXTRA_BODY", ""))

    def _apply_provider_options(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        body = deep_merge(self.thinking_plan.extra_body, self._extra_body)
        if body:
            kwargs["extra_body"] = body
        return kwargs

    @classmethod
    def _guess_vision(cls, model: str) -> bool:
        lowered = (model or "").lower()
        return any(hint in lowered for hint in cls._VISION_HINTS)

    def _convert_messages(
        self, messages: list[Message]
    ) -> list[dict[str, Any]]:
        """Convert Gangge internal messages to OpenAI API format.

        OpenAI requires every assistant tool_calls to be immediately followed
        by tool messages with matching tool_call_ids.  This method also
        patches orphaned tool_calls with placeholder results so the API
        never rejects the request due to missing tool responses.
        """
        result: list[dict[str, Any]] = []

        for msg in messages:
            if msg.role == Role.SYSTEM:
                continue

            if msg.role == Role.TOOL:
                for block in msg.content:
                    cid = block.tool_call_id
                    if not cid:
                        continue
                    result.append({
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": block.text or "",
                    })
                continue

            if msg.role == Role.USER:
                content_parts: list[dict[str, Any]] = []
                for block in msg.content:
                    if block.type == ContentType.TEXT and block.text:
                        content_parts.append({"type": "text", "text": block.text})
                    elif block.type == ContentType.IMAGE and block.media_data:
                        content_parts.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{block.media_type};base64,{block.media_data}",
                                "detail": "auto",
                            },
                        })
                if not content_parts:
                    content_parts = [{"type": "text", "text": ""}]
                result.append({"role": "user", "content": content_parts})
                continue

            if msg.role == Role.ASSISTANT:
                texts: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                for block in msg.content:
                    # 只回传正文，reasoning 不进 content：
                    # 1) 协议上不该回传（DeepSeek 明确禁止 reasoning_content 回传）；
                    # 2) 实测同一段 9 万字符的思考在后续请求里被重发了 13 次，
                    #    既浪费输入 token，又让模型以为"自己已经答过了"而不动手。
                    if block.type == ContentType.TEXT:
                        if block.text:
                            texts.append(block.text)
                    elif block.type == ContentType.TOOL_USE and block.tool_call_id:
                        tool_calls.append({
                            "id": block.tool_call_id,
                            "type": "function",
                            "function": {
                                "name": block.tool_name,
                                "arguments": json.dumps(block.tool_input, ensure_ascii=False),
                            },
                        })
                oa_msg: dict[str, Any] = {"role": "assistant"}
                if tool_calls:
                    oa_msg["tool_calls"] = tool_calls
                elif texts:
                    oa_msg["content"] = "".join(texts)
                else:
                    oa_msg["content"] = ""
                result.append(oa_msg)
                continue

        # ── Patch orphaned tool_calls ──────────────────────────────
        # Walk the converted list; whenever an assistant message has
        # tool_calls, verify that the very next messages are tool
        # results covering *every* call_id.  If any are missing, inject
        # a placeholder so the API never rejects the request.
        patched: list[dict[str, Any]] = []
        i = 0
        while i < len(result):
            patched.append(result[i])
            msg = result[i]

            if msg.get("role") == "assistant" and "tool_calls" in msg:
                expected_ids = {tc["id"] for tc in msg["tool_calls"]}
                answered_ids: set[str] = set()

                # Collect all immediately-following tool messages
                j = i + 1
                while j < len(result) and result[j].get("role") == "tool":
                    patched.append(result[j])
                    tid = result[j].get("tool_call_id", "")
                    if tid:
                        answered_ids.add(tid)
                    j += 1

                # Inject placeholders for any missing tool_call_ids
                missing = expected_ids - answered_ids
                for mid in missing:
                    patched.append({
                        "role": "tool",
                        "tool_call_id": mid,
                        "content": "[工具结果因历史截断而丢失]",
                    })
                    logger.warning(
                        "Patched orphaned tool_call %s with placeholder", mid
                    )

                i = j
            else:
                i += 1

        return patched

    def _convert_tools(
        self, tools: list[ToolDefinition]
    ) -> list[dict[str, Any]]:
        return [t.to_openai_schema() for t in tools]

    def _parse_response(self, raw: Any) -> LLMResponse:
        choice = raw.choices[0]
        blocks = []
        message = choice.message

        # ── Reasoning/thinking content (DeepSeek-R1, OpenAI o1, etc.) ──
        reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None)
        if reasoning:
            blocks.append(ContentBlock(type=ContentType.THINKING, text=reasoning))

        if message.content:
            blocks.append(ContentBlock(type=ContentType.TEXT, text=message.content))

        if hasattr(message, "tool_calls") and message.tool_calls:
            for tc in message.tool_calls:
                try:
                    args = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, TypeError):
                    args = {}
                blocks.append(
                    ContentBlock(
                        type=ContentType.TOOL_USE,
                        tool_call_id=tc.id,
                        tool_name=tc.function.name,
                        tool_input=args,
                    )
                )

        stop_reason = choice.finish_reason or "stop"
        stop_map = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}
        stop_reason = stop_map.get(stop_reason, "end_turn")

        usage = {}
        if raw.usage:
            usage = {
                "input_tokens": raw.usage.prompt_tokens or 0,
                "output_tokens": raw.usage.completion_tokens or 0,
            }
            # 缓存命中量。OpenAI / DeepSeek 都放在 prompt_tokens_details.cached_tokens，
            # 且它是 prompt_tokens 的**一部分**（不是额外量）。
            # 不带出去的话只能整段按正价算 —— 而缓存价便宜 10~50 倍，成本会被高估一个量级。
            details = getattr(raw.usage, "prompt_tokens_details", None)
            cached = getattr(details, "cached_tokens", 0) if details else 0
            if cached:
                usage["cached_input_tokens"] = int(cached)

        return LLMResponse(
            content=blocks,
            stop_reason=stop_reason,
            usage=usage,
            model=raw.model or self.model,
        )

    async def chat(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        system: str = "",
    ) -> LLMResponse:
        converted = self._convert_messages(messages)
        if system:
            converted.insert(0, {"role": "system", "content": system})

        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": converted,
        }
        if tools:
            kwargs["tools"] = self._convert_tools(tools)
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        self._apply_provider_options(kwargs)

        # ── Retry with exponential backoff for 429/5xx ──
        last_error = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                raw = await self.client.chat.completions.create(**kwargs)
                return self._parse_response(raw)
            except Exception as e:
                last_error = e

                # Check if this is a retryable error
                status_code = getattr(e, "status_code", None)
                if status_code is None and hasattr(e, "response"):
                    status_code = getattr(e.response, "status_code", None)

                is_retryable = status_code in RETRYABLE_STATUS_CODES

                if not is_retryable or attempt == MAX_RETRIES:
                    # Non-retryable error or max retries exhausted
                    if is_retryable:
                        logger.error(
                            f"[LLM] Rate limit/server error after {MAX_RETRIES} retries: {status_code}"
                        )
                    raise

                # Exponential backoff with jitter
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                # Add jitter: random 0-1s
                jitter = (hash(str(time.time())) % 1000) / 1000.0
                total_delay = delay + jitter

                logger.warning(
                    f"[LLM] Retryable error (status={status_code}), "
                    f"retry {attempt + 1}/{MAX_RETRIES} in {total_delay:.1f}s"
                )
                await asyncio.sleep(total_delay)

        # Should not reach here, but just in case
        raise last_error

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        system: str = "",
    ) -> AsyncIterator[ContentBlock]:
        converted = self._convert_messages(messages)
        if system:
            converted.insert(0, {"role": "system", "content": system})

        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": converted,
        }
        if tools:
            kwargs["tools"] = self._convert_tools(tools)
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        self._apply_provider_options(kwargs)

        # Tool calls arrive as deltas keyed by index — a model may emit several
        # in parallel, interleaved. A single accumulator (the old code) merged
        # them into one malformed call.
        pending: dict[int, dict[str, str]] = {}

        def _flush() -> list[ContentBlock]:
            blocks: list[ContentBlock] = []
            for index in sorted(pending):
                slot = pending[index]
                if not slot.get("name"):
                    continue
                raw = slot.get("args") or ""
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    # Keep the raw payload: the schema guard can often repair it,
                    # and an empty dict loses the model's intent entirely.
                    parsed = {"__raw_arguments": raw}
                blocks.append(
                    ContentBlock(
                        type=ContentType.TOOL_USE,
                        tool_call_id=slot.get("id") or f"call_{index}",
                        tool_name=slot["name"],
                        tool_input=parsed,
                    )
                )
            pending.clear()
            return blocks

        stream = await self._open_stream(kwargs)
        iterator = stream.__aiter__()
        got_first = False
        #: 单轮思考字符数，以及这一轮有没有产出正文/工具调用。
        #: 只思考、不动手，又写到几万字符，基本就是复读（见下方 reasoning_loop）。
        reasoning_chars = 0
        saw_action = False
        reasoning_parts: list[str] = []
        try:
            # 复读检查的最低总长；0 = 关闭流式掐断（只留轮末检测）。
            reasoning_loop_min = int(
                os.environ.get("LLM_REASONING_LOOP_MIN_CHARS", "30000") or 30000
            )
        except (TypeError, ValueError):
            reasoning_loop_min = 30000
        next_loop_check = reasoning_loop_min
        while True:
            # 用户点了停止 / 浏览器断开：不再等下一轮，直接把上游流关掉。
            checker = getattr(self, "cancel_check", None)
            if checker is not None and checker():
                await self._close_stream(stream)
                yield ContentBlock(type=ContentType.TEXT, text="", stop_reason="cancelled")
                return

            # 按 chunk 间隔计时，而不是给整次调用设总时长：只要服务端还在发
            # （包括 reasoning 增量），就不算卡死。
            budget = self._first_byte_timeout if not got_first else self._idle_timeout
            try:
                if budget and budget > 0:
                    async with asyncio.timeout(budget):
                        chunk = await iterator.__anext__()
                else:
                    chunk = await iterator.__anext__()
            except StopAsyncIteration:
                break
            except TimeoutError as exc:
                # "200 + SSE 头都回来了、body 一个字节没有"是真实故障：
                # 同一条请求原样复刻后 2.2s 就有首包，那次却静默了整整 600s。
                # 必须先关闭上游连接：本地服务端要等断开才停止生成，否则会继续
                # 占着显存跑——用户看到的就是"我们报错了，它还在使劲跑"。
                await self._close_stream(stream)
                hint = (
                    "。本地服务可能仍在生成；连接已断开，如仍占用显存请在服务端停止或重启。"
                    if self.provider in _LOCAL_PROVIDERS
                    else ""
                )
                raise TimeoutError(
                    f"模型 {budget:.0f}s 没有任何输出（"
                    f"{'首包未到' if not got_first else '输出中断'}），已中止{hint}"
                ) from exc
            got_first = True

            usage = getattr(chunk, "usage", None)
            if usage:
                yield ContentBlock(
                    type=ContentType.TEXT,
                    text="",
                    usage={
                        "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                        "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
                    },
                )
            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            delta = choice.delta
            if delta is None:
                continue
            if delta.content:
                saw_action = True
                yield ContentBlock(type=ContentType.TEXT, text=delta.content)
            reasoning = getattr(delta, "reasoning_content", None) or getattr(
                delta, "reasoning", None
            )
            if reasoning:
                reasoning_chars += len(reasoning)
                reasoning_parts.append(reasoning)
                yield ContentBlock(type=ContentType.THINKING, text=reasoning)

            for tc in getattr(delta, "tool_calls", None) or []:
                saw_action = True
                index = getattr(tc, "index", 0) or 0
                slot = pending.setdefault(index, {"id": "", "name": "", "args": ""})
                if tc.id:
                    slot["id"] = tc.id
                function = getattr(tc, "function", None)
                if function is not None:
                    if function.name:
                        slot["name"] += function.name
                    if function.arguments:
                        slot["args"] += function.arguments

            # 只思考、没动作、尾段又在复读：在流式阶段掐断。
            # 不设"多少字符就掐"的硬上限：max_tokens 本来就是总闸，
            # 纯按长度会误伤有效的长推理（实测有 13 万字符的正常思考）。
            if (
                not saw_action
                and reasoning_loop_min > 0
                and reasoning_chars >= next_loop_check
            ):
                next_loop_check = reasoning_chars + 20000
                if _tail_is_repetitive("".join(reasoning_parts)):
                    await self._close_stream(stream)
                    yield ContentBlock(
                        type=ContentType.TEXT, text="", stop_reason="reasoning_loop"
                    )
                    return

            if choice.finish_reason in ("tool_calls", "stop") and pending:
                for block in _flush():
                    yield block

            if choice.finish_reason:
                # 把末帧的结束原因带出去。截断（length）和正常结束在流式里
                # 长得一模一样，不显式传递的话调用方会把"想到一半被截断"
                # 当成"模型说完了"，然后从头再想一遍。
                mapped = {
                    "stop": "end_turn",
                    "tool_calls": "tool_use",
                    "length": "max_tokens",
                }.get(choice.finish_reason, choice.finish_reason)
                yield ContentBlock(type=ContentType.TEXT, text="", stop_reason=mapped)

        # Some servers end the stream without a finish_reason on the tool frame.
        for block in _flush():
            yield block

        # 正常结束也显式关闭：不关闭的话，部分本地服务会保持连接、
        # 继续占着推理槽位，下一个请求只能排队。
        await self._close_stream(stream)

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        """尽力关闭上游 SSE 流，让本地服务停止生成。"""
        try:
            closer = getattr(stream, "close", None) or getattr(stream, "aclose", None)
            if closer is None:
                return
            result = closer()
            if hasattr(result, "__await__"):
                await result
        except Exception:  # noqa: BLE001 - 关闭失败不能盖住真正的原因
            logger.debug("[LLM] 关闭流失败", exc_info=True)

    async def _open_stream(self, kwargs: dict[str, Any]) -> Any:
        """Open the SSE stream, asking for usage when the server supports it.

        ``stream_options`` is a newer OpenAI field; Ollama and some proxies
        reject unknown keys outright. Losing token counts is acceptable, losing
        the call is not — so the option is dropped on the first failure.
        """
        try:
            return await self.client.chat.completions.create(
                **kwargs, stream=True, stream_options={"include_usage": True}
            )
        except Exception as exc:
            if "stream_options" not in str(exc).lower():
                raise
            logger.debug("[LLM] stream_options unsupported, retrying without it")
            return await self.client.chat.completions.create(**kwargs, stream=True)

    async def close(self) -> None:
        await self.client.close()
