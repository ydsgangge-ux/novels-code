"""按文件类型做轻量校验。

代码文件仍然交给 ``run_tests`` / ``lint_check``；这里只负责“文档、结构化数据、
Office 文件”的结构校验，避免 stop_guard 对一个 .txt 也要求跑 pytest。

所有第三方库都是懒加载：缺库、文件过大、解析异常都只记为“未校验”，
不阻塞任务。校验结果只返回一行摘要，不把文件内容塞回模型上下文。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Iterable

from gangge.i18n import tr_ui

#: 纯文本：存在且非空即可。
TEXT_EXTS = frozenset({
    ".txt", ".text", ".md", ".markdown", ".rst", ".log", ".html", ".htm",
})

#: 结构化数据：能解析成功才算通过。
STRUCTURED_EXTS = frozenset({
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".csv", ".tsv", ".xml",
})

#: Office / PDF：能打开、结构非空才算通过。
OFFICE_EXTS = frozenset({
    ".docx", ".xlsx", ".pptx", ".pdf",
    ".doc", ".xls", ".ppt", ".odt", ".ods", ".odp",
})

#: 超过这个大小只做存在性检查，避免把几百 MB 的文件读进内存。
_MAX_BYTES = 50 * 1024 * 1024


def _suffix(path: str) -> str:
    return Path(path).suffix.lower()


def verification_kind(paths: Iterable[str]) -> str:
    """给一组文件归类：``code`` / ``document`` / ``structured`` / ``office``。

    混合类型按最严格的一类处理：只要有一个代码/未知文件，就回退到代码验证。
    """
    kinds: set[str] = set()
    for raw in paths:
        if not raw:
            continue
        suffix = _suffix(raw)
        if suffix in OFFICE_EXTS:
            kinds.add("office")
        elif suffix in STRUCTURED_EXTS:
            kinds.add("structured")
        elif suffix in TEXT_EXTS:
            kinds.add("document")
        else:
            kinds.add("code")
    if "code" in kinds:
        return "code"
    if "office" in kinds:
        return "office"
    if "structured" in kinds:
        return "structured"
    return "document"


def verify_files(paths: Iterable[str], workspace: str = "") -> tuple[bool, str, str]:
    """校验一批刚写过的文件。

    返回 ``(ok, kind, note)``。``kind == "code"`` 时 ``ok`` 恒为 False，
    调用方应继续走原来的测试/lint 判定，不要把它当成“验证失败”。
    """
    cleaned = [p for p in paths if p]
    kind = verification_kind(cleaned)
    if kind == "code" or not cleaned:
        return False, kind, ""

    notes: list[str] = []
    ok = True
    for raw in cleaned:
        path = Path(raw)
        if not path.is_absolute() and workspace:
            path = Path(workspace) / raw
        try:
            if not path.is_file():
                ok = False
                notes.append(tr_ui("{path}: 文件不存在", path=raw))
                continue
            size = path.stat().st_size
            if size <= 0:
                ok = False
                notes.append(tr_ui("{path}: 空文件", path=raw))
                continue
            if size > _MAX_BYTES:
                notes.append(tr_ui("{path}: 超过 50MB，跳过结构校验", path=raw))
                continue
            error = _verify_one(path, kind)
            if error:
                ok = False
                notes.append(f"{raw}: {error}")
        except Exception as exc:  # noqa: BLE001 - 校验失败只报告，不抛给任务
            ok = False
            notes.append(f"{raw}: {type(exc).__name__}: {exc}")
    return ok, kind, "；".join(notes)


def _verify_one(path: Path, kind: str) -> str:
    """返回错误摘要；空串表示通过。"""
    suffix = path.suffix.lower()
    if kind == "document":
        return ""

    if kind == "structured":
        if suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
            return ""
        if suffix == ".jsonl":
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    json.loads(line)
            return ""
        if suffix == ".toml":
            import tomllib

            tomllib.loads(path.read_text(encoding="utf-8"))
            return ""
        if suffix in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError:
                return ""
            yaml.safe_load(path.read_text(encoding="utf-8"))
            return ""
        if suffix in (".csv", ".tsv"):
            delimiter = "\t" if suffix == ".tsv" else ","
            with path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle, delimiter=delimiter))
            if not rows:
                return tr_ui("没有数据行")
            return ""
        if suffix == ".xml":
            import xml.etree.ElementTree as ET

            ET.parse(str(path))
            return ""
        return ""

    if kind == "office":
        if suffix == ".docx":
            try:
                from docx import Document
            except ImportError:
                return ""
            document = Document(str(path))
            if not document.paragraphs and not document.tables and not document.inline_shapes:
                return tr_ui("文档没有段落、表格或图片")
            return ""
        if suffix == ".xlsx":
            try:
                from openpyxl import load_workbook
            except ImportError:
                return ""
            workbook = load_workbook(str(path), read_only=True, data_only=True)
            try:
                if not workbook.sheetnames:
                    return tr_ui("没有工作表")
            finally:
                workbook.close()
            return ""
        if suffix == ".pptx":
            try:
                from pptx import Presentation
            except ImportError:
                return ""
            presentation = Presentation(str(path))
            if len(presentation.slides) == 0:
                return tr_ui("没有幻灯片")
            return ""
        if suffix == ".pdf":
            try:
                import fitz  # PyMuPDF

                document = fitz.open(str(path))
                try:
                    if document.page_count == 0:
                        return tr_ui("PDF 没有页面")
                finally:
                    document.close()
                return ""
            except ImportError:
                pass
            try:
                from pypdf import PdfReader

                if len(PdfReader(str(path)).pages) == 0:
                    return tr_ui("PDF 没有页面")
            except ImportError:
                return ""
            return ""
        # 旧版 .doc/.xls/.ppt 与 ODF：没有可靠的纯 Python 解析器，按大小判断。
        return ""
    return ""
