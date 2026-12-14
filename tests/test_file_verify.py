"""按扩展名校验写入结果：文档/结构化/Office 不该再要求跑测试。"""

from __future__ import annotations

import json

import pytest

from gangge.runtime.file_verify import verification_kind, verify_files


def test_text_file_only_needs_to_exist_and_be_non_empty(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("hello", encoding="utf-8")

    ok, kind, note = verify_files([str(path)])

    assert ok is True
    assert kind == "document"
    assert note == ""


def test_empty_text_file_fails_with_a_readable_note(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text("", encoding="utf-8")

    ok, kind, note = verify_files([str(path)])

    assert ok is False
    assert kind == "document"
    assert "空文件" in note


def test_valid_json_parses(tmp_path):
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"ok": True}), encoding="utf-8")

    ok, kind, note = verify_files([str(path)])

    assert ok is True
    assert kind == "structured"
    assert note == ""


def test_invalid_json_reports_the_parse_error(tmp_path):
    path = tmp_path / "result.json"
    path.write_text("{not json", encoding="utf-8")

    ok, kind, note = verify_files([str(path)])

    assert ok is False
    assert kind == "structured"
    assert "result.json" in note


def test_csv_needs_at_least_one_row(tmp_path):
    path = tmp_path / "data.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")

    ok, kind, _ = verify_files([str(path)])

    assert ok is True
    assert kind == "structured"


def test_relative_paths_are_resolved_against_workspace(tmp_path):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")

    ok, kind, _ = verify_files(["notes.txt"], str(tmp_path))

    assert ok is True
    assert kind == "document"


def test_missing_file_fails(tmp_path):
    ok, kind, note = verify_files([str(tmp_path / "missing.txt")])

    assert ok is False
    assert kind == "document"
    assert "不存在" in note


def test_code_file_is_left_to_tests_and_lint(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("print('hi')\n", encoding="utf-8")

    ok, kind, note = verify_files([str(path)])

    assert ok is False
    assert kind == "code"
    assert note == ""


def test_mixed_code_and_document_falls_back_to_code(tmp_path):
    text = tmp_path / "notes.txt"
    text.write_text("hello", encoding="utf-8")
    code = tmp_path / "app.py"
    code.write_text("print('hi')\n", encoding="utf-8")

    assert verification_kind([str(text), str(code)]) == "code"
    ok, kind, _ = verify_files([str(text), str(code)])
    assert ok is False
    assert kind == "code"


def test_docx_must_have_content(tmp_path):
    docx = pytest.importorskip("docx")
    path = tmp_path / "report.docx"
    docx.Document().save(str(path))

    ok, kind, note = verify_files([str(path)])

    assert ok is False
    assert kind == "office"
    assert "段落" in note


def test_docx_with_a_paragraph_passes(tmp_path):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("hello")
    path = tmp_path / "report.docx"
    document.save(str(path))

    ok, kind, _ = verify_files([str(path)])

    assert ok is True
    assert kind == "office"


def test_xlsx_with_a_sheet_passes(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "data.xlsx"
    openpyxl.Workbook().save(str(path))

    ok, kind, _ = verify_files([str(path)])

    assert ok is True
    assert kind == "office"


def test_pptx_without_slides_fails(tmp_path):
    pptx = pytest.importorskip("pptx")
    path = tmp_path / "deck.pptx"
    pptx.Presentation().save(str(path))

    ok, kind, note = verify_files([str(path)])

    assert ok is False
    assert kind == "office"
    assert "幻灯片" in note


def test_pptx_with_a_slide_passes(tmp_path):
    pptx = pytest.importorskip("pptx")
    presentation = pptx.Presentation()
    presentation.slides.add_slide(presentation.slide_layouts[0])
    path = tmp_path / "deck.pptx"
    presentation.save(str(path))

    ok, kind, _ = verify_files([str(path)])

    assert ok is True
    assert kind == "office"
