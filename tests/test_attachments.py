"""附件类型判定与给模型的说明文案。

这些判定以前散在桌面端的 if/elif 里，Office 文件落到 else 就被静默丢弃，
现在收敛到 gangge.attachments，两端共用。
"""

from __future__ import annotations

import zipfile

import pytest

import gangge.attachments as att


def _make_zip(tmp_path, entries: dict[str, bytes | str], name: str = "参考材料.zip"):
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        for arc, data in entries.items():
            zf.writestr(arc, data)
    return p


def test_office_formats_are_recognised():
    for name in ("报告.docx", "报表.xlsx", "答辩.pptx", "macro.docm", "book.xlsm"):
        assert att.kind_of(name) == "office", name


def test_daily_formats():
    assert att.kind_of("a.PNG") == "image"
    assert att.kind_of("b.mp4") == "video"
    assert att.kind_of("c.mp3") == "audio"
    assert att.kind_of("d.pdf") == "pdf"
    assert att.kind_of("e.md") == "text"
    assert att.kind_of("f.unknown") is None


def test_legacy_office_is_flagged_not_silently_dropped():
    """97-2003 的二进制格式要明确告诉用户另存，而不是当成不认识。"""
    assert att.kind_of("old.doc") == "legacy"
    assert att.kind_of("old.xls") == "legacy"
    assert att.kind_of("old.ppt") == "legacy"
    assert "另存" in att.read_hint("legacy")


def test_office_hint_points_at_office_read():
    """Office 文件必须引导到 office_read —— 用 read_file 只会读到 zip 二进制。"""
    hint = att.read_hint("office")
    assert "office_read" in hint
    assert "read_file" in hint


def test_label_of_uses_full_name():
    """以前 label_of 把 .png 当路径去取后缀，Path('.png').suffix 是空串，
    结果图片被标成"文件"。"""
    assert att.label_of("截图.png") == "图片"
    assert att.label_of("报告.docx") == "Word 文档"
    assert att.label_of("旧.doc") == "Word 97-2003"


def test_media_type():
    assert att.media_type_of("x.jpg") == "image/jpeg"
    assert att.media_type_of("x.png") == "image/png"
    assert att.media_type_of("x.mp3") == "audio/mpeg"
    assert att.media_type_of("x.docx") == "application/octet-stream"


def test_describe_carries_path_and_method():
    text = att.describe([
        {"name": "报告.docx", "path": r"C:\ws\报告.docx", "kind": "office"},
        {"name": "截图.png", "path": r"C:\ws\截图.png", "kind": "image"},
    ])
    assert "[附件]" in text
    assert r"C:\ws\报告.docx" in text
    assert "office_read" in text
    assert "vision" in text
    assert "Word 文档" in text


def test_describe_empty():
    assert att.describe([]) == ""


def test_describe_without_path_still_lists_name():
    text = att.describe([{"name": "a.xlsx", "kind": "office"}])
    assert "a.xlsx" in text
    assert "office_read" in text


def test_archive_kind_and_label():
    assert att.kind_of("参考.zip") == "archive"
    assert att.kind_of("参考.ZIP") == "archive"
    assert att.label_of("参考.zip") == "压缩包"
    assert "解压" in att.read_hint("archive")
    # 识别但明确不支持，给用户可操作的提示而不是当成未知格式
    assert att.kind_of("老稿.rar") == "archive_unsupported"
    assert att.kind_of("老稿.7z") == "archive_unsupported"


def test_extract_archive_keeps_only_supported_files(tmp_path):
    z = _make_zip(tmp_path, {
        "小说/第一章.txt": "第一章正文",
        "小说/大纲.md": "# 大纲",
        "__MACOSX/._junk.txt": "meta",
        "封面.exe": b"MZ",
        "嵌套.zip": b"PK",
        "旧稿.doc": b"old",
        "手稿/第二章.txt": "第二章正文",
    })
    result = att.extract_archive(z, tmp_path / "out")

    assert {f.arcname for f in result.files} == {
        "小说/第一章.txt", "小说/大纲.md", "手稿/第二章.txt",
    }
    assert all(f.kind == "text" for f in result.files)
    by_name = {f.arcname: f.path for f in result.files}
    assert by_name["小说/第一章.txt"].read_text(encoding="utf-8") == "第一章正文"
    assert result.ignored == 2  # __MACOSX 元数据 + .exe
    assert len(result.skipped) == 2  # 嵌套压缩包 + 旧版 Office
    assert any("嵌套压缩包" in s for s in result.skipped)
    assert any("旧版 Office" in s for s in result.skipped)


def test_extract_archive_blocks_path_traversal(tmp_path):
    z = _make_zip(tmp_path, {
        "../evil.txt": "x",
        "/abs.txt": "y",
        "good.txt": "ok",
    })
    result = att.extract_archive(z, tmp_path / "out")
    assert [f.arcname for f in result.files] == ["good.txt"]
    assert (result.directory / "good.txt").read_text(encoding="utf-8") == "ok"
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "out" / "abs.txt").exists()
    assert len(result.skipped) == 2
    assert all("路径非法" in s for s in result.skipped)


def test_extract_archive_without_supported_files_raises(tmp_path):
    z = _make_zip(tmp_path, {"a.exe": b"x", "b.bin": b"y"})
    with pytest.raises(att.ArchiveError, match="没有可处理的文件"):
        att.extract_archive(z, tmp_path / "out")
    # 失败时不留下空目录
    assert not list((tmp_path / "out").glob("*")) if (tmp_path / "out").exists() else True


def test_extract_archive_rejects_bad_zip(tmp_path):
    p = tmp_path / "坏.zip"
    p.write_bytes(b"not a zip")
    with pytest.raises(att.ArchiveError, match="不是有效的 zip"):
        att.extract_archive(p, tmp_path / "out")


def test_extract_archive_skips_oversized_member(tmp_path, monkeypatch):
    monkeypatch.setattr(att, "_DOC_MAX_BYTES", 10)
    z = _make_zip(tmp_path, {"big.txt": "x" * 50, "ok.txt": "hi"})
    result = att.extract_archive(z, tmp_path / "out")
    assert [f.arcname for f in result.files] == ["ok.txt"]
    assert any("超过" in s for s in result.skipped)
