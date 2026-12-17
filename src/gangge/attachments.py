"""附件的类型判定，以及"该怎么交给模型"。

判定只写一份。桌面端 ``_add_attachment``、Web 端上传接口、消息拼装都要用，
各写一遍必然出现"一端加了 .docx、另一端忘了"，然后用户以为挂上了，
模型其实什么都没收到。

关键点：Office 文件**不能**走 base64 塞给多模态模型，也不能让模型用
``read_file`` 去读（拿到的是 zip 二进制）。必须引导它用 ``office_read``。

zip 压缩包不直接交给模型：上传时安全解压，只保留能处理的成员，逐个作为
普通附件列出（图片→vision，Office/PDF→office_read，文本→read_file）。
"""

from __future__ import annotations

import re
import shutil
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a"}

#: 能直接解开并转成附件的压缩格式
ARCHIVE_EXTS = {".zip"}
#: 常见但当前解不开的压缩格式：给明确提示，别让用户以为是未知格式
UNSUPPORTED_ARCHIVE_EXTS = {".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz"}

#: 能被 office_read 直接解析的格式 → 中文名
OFFICE_EXTS = {
    ".docx": "Word 文档",
    ".docm": "Word 文档（含宏）",
    ".xlsx": "Excel 表格",
    ".xlsm": "Excel 表格（含宏）",
    ".pptx": "PPT 演示",
    ".pptm": "PPT 演示（含宏）",
}

PDF_EXTS = {".pdf"}

TEXT_EXTS = {
    ".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml", ".xml", ".html",
}

#: 97-2003 的二进制格式，没有解析库，只能劝用户另存
LEGACY_EXTS = {
    ".doc": "Word 97-2003",
    ".xls": "Excel 97-2003",
    ".ppt": "PPT 97-2003",
}

ICON = {
    "image": "🖼️",
    "video": "🎬",
    "audio": "🎵",
    "office": "📄",
    "pdf": "📕",
    "text": "📃",
    "legacy": "⚠️",
    "archive": "📦",
}

#: 各类附件的读取方式。写在这里是为了两端给模型的提示一字不差。
_READ_HINT = {
    "image": "用 vision 工具识别（传 image_name=文件名 或 image_path=绝对路径）",
    "video": "视频无法直接理解，需要先抽帧再用 vision",
    "audio": "音频无法直接理解，需要先转写",
    "office": "用 office_read(path=...) 读，不要用 read_file（会得到二进制乱码）",
    "pdf": "用 office_read(path=..., pages=\"1-10\") 读文字；若是扫描件（没有文字层），"
           "再用 office_render 渲染成 PNG 交给 vision",
    "text": "用 read_file 直接读",
    "legacy": "旧版二进制格式读不了，请让用户先另存为 .docx / .xlsx / .pptx",
    "archive": "压缩包会在上传时自动解压，里面能处理的文件会逐个作为附件列出",
}

#: 能作为附件读取的类型（压缩包解压后只保留这些）
_HANDLED_KINDS = frozenset({"image", "video", "audio", "office", "pdf", "text"})
_MEDIA_KINDS = frozenset({"image", "video", "audio"})
_MEDIA_MAX_BYTES = 20 * 1024 * 1024
_DOC_MAX_BYTES = 100 * 1024 * 1024
#: 解压防护：条目数 / 总展开体积
MAX_ARCHIVE_ENTRIES = 300
MAX_ARCHIVE_TOTAL_BYTES = 300 * 1024 * 1024

#: 路径里不允许出现在 zip 成员名中的模式（最前面是盘符/绝对路径）
_WINDOWS_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def kind_of(path: str | Path) -> str | None:
    """→ image / video / audio / office / pdf / text / legacy / archive ...；不认识返回 None。"""
    ext = Path(str(path)).suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in OFFICE_EXTS:
        return "office"
    if ext in PDF_EXTS:
        return "pdf"
    if ext in TEXT_EXTS:
        return "text"
    if ext in LEGACY_EXTS:
        return "legacy"
    if ext in ARCHIVE_EXTS:
        return "archive"
    if ext in UNSUPPORTED_ARCHIVE_EXTS:
        return "archive_unsupported"
    return None


def icon_of(path: str | Path) -> str:
    return ICON.get(kind_of(path) or "", "📎")


def label_of(path: str | Path) -> str:
    """给界面看的中文类型名。"""
    ext = Path(str(path)).suffix.lower()
    if ext in OFFICE_EXTS:
        return OFFICE_EXTS[ext]
    if ext in LEGACY_EXTS:
        return LEGACY_EXTS[ext]
    return {
        "image": "图片",
        "video": "视频",
        "audio": "音频",
        "pdf": "PDF",
        "text": "文本",
        "archive": "压缩包",
        "archive_unsupported": "压缩包（暂不支持）",
    }.get(kind_of(path) or "", "文件")


def media_type_of(path: str | Path) -> str:
    """图片/视频/音频的 MIME，供多模态接口使用。"""
    ext = Path(str(path)).suffix.lower()
    special = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".svg": "image/svg+xml",
    }
    if ext in special:
        return special[ext]
    kind = kind_of(path)
    family = {"image": "image", "video": "video", "audio": "audio"}.get(kind or "")
    return f"{family}/{ext.lstrip('.')}" if family else "application/octet-stream"


def read_hint(kind: str | None) -> str:
    return _READ_HINT.get(kind or "", "")


# ── zip 压缩包：解压出能处理的文件，逐个当附件 ─────────────────────


class ArchiveError(ValueError):
    """压缩包无法处理；消息是给用户看的中文提示。"""


@dataclass
class ExtractedFile:
    path: Path          # 落盘后的绝对/实际路径
    arcname: str        # 压缩包内的相对路径，用于界面显示
    kind: str           # image / video / audio / office / pdf / text


@dataclass
class ArchiveExtraction:
    directory: Path
    files: list[ExtractedFile] = field(default_factory=list)
    #: 能处理但被跳过的成员及原因（超大 / 加密 / 嵌套压缩包等）
    skipped: list[str] = field(default_factory=list)
    #: 不支持的类型、系统元数据等被忽略的文件数
    ignored: int = 0


def _decoded_name(info: zipfile.ZipInfo) -> str:
    """修正 Windows 下 GBK 文件名的 zip 成员名。

    Windows 资源管理器打的 zip 常不带 UTF-8 标志，Python 按 cp437 解码会得到
    乱码。这里还原成原始字节再按 utf-8 / gb18030 试解。
    """
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def _safe_relpath(name: str) -> Path | None:
    """把 zip 成员名转成安全相对路径；绝对路径 / ``..`` / 盘符等一律拒绝。"""
    text = (name or "").replace("\\", "/").strip()
    if not text:
        return None
    posix = PurePosixPath(text)
    if posix.is_absolute():
        return None
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or ":" in parts[0]:
        return None
    return Path(*parts)


def _member_limit(kind: str) -> int:
    return _MEDIA_MAX_BYTES if kind in _MEDIA_KINDS else _DOC_MAX_BYTES


def _unique_dir(root: Path, stem: str) -> Path:
    safe = _WINDOWS_BAD_CHARS.sub("_", stem).strip(" .") or "archive"
    safe = safe[:60]
    root.mkdir(parents=True, exist_ok=True)
    for idx in range(1000):
        candidate = root / (safe if idx == 0 else f"{safe}_{idx}")
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue
    raise ArchiveError("无法创建解压目录")


def extract_archive(archive_path: str | Path, dest_root: str | Path) -> ArchiveExtraction:
    """安全解压 zip，只保留能当附件处理的文件。

    防护：拒绝路径穿越/绝对路径/符号链接，限制条目数与总展开体积，单文件按
    类型卡上限；嵌套压缩包不递归展开。没有任何可处理文件时抛 ArchiveError。
    """
    src = Path(archive_path)
    if not src.is_file():
        raise ArchiveError(f"压缩包不存在：{src}")
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"无法打开压缩包：{src.name} 不是有效的 zip 文件") from exc

    with zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise ArchiveError(
                f"压缩包内文件过多（{len(infos)} 个，上限 {MAX_ARCHIVE_ENTRIES} 个），已拒绝解压"
            )

        out_dir = _unique_dir(Path(dest_root), src.stem)
        files: list[ExtractedFile] = []
        skipped: list[str] = []
        ignored = 0
        total = 0
        try:
            for info in infos:
                arcname = _decoded_name(info)
                rel = _safe_relpath(arcname)
                if rel is None:
                    skipped.append(f"{arcname or info.filename}（路径非法，已跳过）")
                    continue
                if "__MACOSX" in rel.parts or rel.name.startswith("._") or rel.name == ".DS_Store":
                    ignored += 1
                    continue

                kind = kind_of(rel.name)
                if kind in ("archive", "archive_unsupported"):
                    skipped.append(f"{rel.as_posix()}（嵌套压缩包未展开）")
                    continue
                if kind == "legacy":
                    skipped.append(f"{rel.as_posix()}（旧版 Office 格式，读不了）")
                    continue
                if kind not in _HANDLED_KINDS:
                    ignored += 1
                    continue
                if info.flag_bits & 0x1:
                    skipped.append(f"{rel.as_posix()}（有密码保护，未解压）")
                    continue
                mode = (info.external_attr >> 16) & 0xFFFF
                if mode and stat.S_ISLNK(mode):
                    skipped.append(f"{rel.as_posix()}（符号链接，已跳过）")
                    continue

                limit = _member_limit(kind)
                if info.file_size > limit:
                    skipped.append(f"{rel.as_posix()}（超过 {limit // (1024 * 1024)}MB 上限）")
                    continue
                if total + info.file_size > MAX_ARCHIVE_TOTAL_BYTES:
                    raise ArchiveError(
                        f"压缩包解压后超过 {MAX_ARCHIVE_TOTAL_BYTES // (1024 * 1024)}MB 上限，已拒绝解压"
                    )
                total += info.file_size

                target = out_dir / rel
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as fin, target.open("wb") as fout:
                        written = 0
                        while chunk := fin.read(1024 * 1024):
                            written += len(chunk)
                            if written > limit or total - info.file_size + written > MAX_ARCHIVE_TOTAL_BYTES:
                                raise ArchiveError("压缩包实际内容超过大小上限，已拒绝解压")
                            fout.write(chunk)
                except ArchiveError:
                    raise
                except OSError as exc:
                    target.unlink(missing_ok=True)
                    skipped.append(f"{rel.as_posix()}（写入失败：{exc}）")
                    continue
                files.append(ExtractedFile(path=target, arcname=rel.as_posix(), kind=kind))
        except Exception:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise

    if not files:
        shutil.rmtree(out_dir, ignore_errors=True)
        if skipped:
            detail = "；".join(skipped[:3])
            more = f" 等 {len(skipped)} 项" if len(skipped) > 3 else ""
            raise ArchiveError(f"压缩包里没有可处理的文件（{detail}{more}）")
        raise ArchiveError(
            "压缩包里没有可处理的文件（支持：图片、视频、音频、Word / Excel / PPT、PDF、纯文本）"
        )

    return ArchiveExtraction(directory=out_dir, files=files, skipped=skipped, ignored=ignored)


def describe(attachments: list[dict]) -> str:
    """把附件拼成消息末尾的一段说明，告诉模型"这些文件在哪、怎么读"。

    ``attachments`` 每项至少要有 ``name``；有 ``path`` 才算能读。
    """
    if not attachments:
        return ""
    lines = ["", "[附件]"]
    for att in attachments:
        name = str(att.get("name") or "")
        path = str(att.get("path") or "")
        kind = att.get("kind") or kind_of(path or name)
        label = label_of(path or name)
        hint = read_hint(kind)
        if path:
            lines.append(f"- {name}（{label}）：{path}")
        else:
            lines.append(f"- {name}（{label}）")
        if hint:
            lines.append(f"  → {hint}")
    return "\n".join(lines)
