"""Internationalization support for Novels Code.

Usage:
    from gangge.i18n import t

    label.setText(t("btn_send"))       # "发送" or "Send"
    label.setText(t("status_ready"))   # "就绪" or "Ready"

Language is auto-detected from:
    1. GANGGE_LANG environment variable
    2. System locale (LANG / LC_ALL on Unix, system default on Windows)
    3. Falls back to "zh" (Chinese)

To add a new language:
    1. Create a JSON file in gangge/i18n/ (e.g. ja.json)
    2. Add all keys from zh.json with translated values
    3. Register it in _LANG_FILES below
"""

from __future__ import annotations

import json
import locale
import os
from pathlib import Path
from typing import Any

_LANG_FILES = {
    "zh": "zh.json",
    "en": "en.json",
}

_data: dict[str, dict[str, str]] = {}
_current_lang: str = "zh"
_ui_en: dict[str, str] | None = None


def _detect_language() -> str:
    env_lang = os.environ.get("GANGGE_LANG", "").strip().lower()
    if env_lang:
        prefix = env_lang[:2]
        if prefix in _LANG_FILES:
            return prefix

    try:
        sys_loc = locale.getlocale()[0] or ""
    except Exception:
        try:
            sys_loc = locale.getdefaultlocale()[0] or ""
        except Exception:
            sys_loc = ""
    if sys_loc.lower().startswith("zh"):
        return "zh"
    if sys_loc.lower().startswith("en"):
        return "en"

    for env_var in ("LANG", "LC_ALL", "LC_MESSAGES"):
        val = os.environ.get(env_var, "").lower()
        if val.startswith("zh"):
            return "zh"
        if val.startswith("en"):
            return "en"

    return "zh"


def _load_lang(lang: str) -> dict[str, str]:
    if lang in _data:
        return _data[lang]

    json_path = Path(__file__).parent / _LANG_FILES.get(lang, "zh.json")
    try:
        with open(json_path, encoding="utf-8") as f:
            _data[lang] = json.load(f)
    except Exception:
        _data[lang] = {}
    return _data[lang]


def set_language(lang: str) -> None:
    global _current_lang
    if lang in _LANG_FILES:
        _current_lang = lang
        _load_lang(lang)


def get_language() -> str:
    return _current_lang


def t(key: str, **kwargs: Any) -> str:
    """Translate a key to the current language.

    Supports format placeholders: t("msg_rounds", n=3) → "第 3 轮" / "Round 3"
    """
    lang_data = _load_lang(_current_lang)
    text = lang_data.get(key)
    if text is None:
        fallback = _load_lang("zh")
        text = fallback.get(key, key)
    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, IndexError):
            pass
    return text


def _load_table(filename: str) -> dict[str, str]:
    json_path = Path(__file__).parent / filename
    try:
        with open(json_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _load_ui_en() -> dict[str, str]:
    """载入"中文原文 → 英文"的界面文案映射。"""
    global _ui_en
    if _ui_en is None:
        _ui_en = _load_table("ui_en.json")
    return _ui_en


_runtime_en: dict[str, str] | None = None


def _load_runtime_en() -> dict[str, str]:
    """载入守卫/运行时提示的英文映射（与界面文案分开，避免互相覆盖）。"""
    global _runtime_en
    if _runtime_en is None:
        _runtime_en = _load_table("runtime_en.json")
    return _runtime_en


_tool_desc_en: dict[str, str] | None = None


def tool_desc(name: str, fallback: str) -> str:
    """工具描述的语言切换：英文模式下按工具名取英文，缺失则保留原文。"""
    global _tool_desc_en
    if _current_lang != "en":
        return fallback
    if _tool_desc_en is None:
        json_path = Path(__file__).parent / "tool_desc_en.json"
        try:
            with open(json_path, encoding="utf-8") as f:
                _tool_desc_en = json.load(f)
        except Exception:
            _tool_desc_en = {}
    return _tool_desc_en.get(name, fallback)


def tr_ui(text: str, **kwargs: Any) -> str:
    """按当前语言翻译一段中文原文。

    和 :func:`t` 不同，这里用**中文原文本身**当键：调用点保留可读的中文，
    英文缺失时原样返回，所以中文行为与改动前逐字一致。适用于散布在界面、
    守卫提示、运行时通知里的大量字面量。

    支持命名占位符：``tr_ui("节点: {n}", n=3)``。格式失败时返回未格式化的文本，
    不会因为某个占位符拼错而抛异常。
    """
    if _current_lang == "en":
        text = _load_runtime_en().get(text) or _load_ui_en().get(text, text)
    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            pass
    return text


_current_lang = _detect_language()
_load_lang(_current_lang)
