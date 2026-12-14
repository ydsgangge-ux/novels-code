"""Vision 工具的参数容错。

两类真实故障：

* 量化/小模型面对 ``anyOf`` 会直接回 ``{}``，参数校验层在 ``execute`` 之前就拒；
* Web 上传的附件只落盘、不带 base64，``image_name`` 分支必须能回退到 path。

这里不连模型：假适配器只记录收到的消息，断言图片块确实拼进去了。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gangge.layer3_agent.tools.validation import validate_arguments
from gangge.layer3_agent.tools.vision import VisionTool
from gangge.layer5_llm.base import ContentType

#: 真 PNG 文件头 + 填充。base64 以 iVBOR 开头，_sniff_media_type 会认成 image/png。
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class _FakeVisionLLM:
    supports_vision = True

    def __init__(self):
        self.messages = None

    async def chat(self, messages=None, **kwargs):  # noqa: ARG002 - 签名对齐适配器
        self.messages = messages
        return SimpleNamespace(text="红色")


def _image_attachment(path, name: str | None = None) -> dict:
    return {"name": name or path.name, "path": str(path), "kind": "image"}


def test_schema_accepts_empty_arguments():
    """去掉 anyOf 后，``{}`` 不该在参数校验阶段被拒。"""
    tool = VisionTool(fallback_llm=_FakeVisionLLM())
    assert "anyOf" not in tool.input_schema
    args = validate_arguments("vision", tool.input_schema, {})
    assert args["prompt"]  # 默认提问被补上


async def test_empty_arguments_use_the_only_image(tmp_path):
    img = tmp_path / "photo.png"
    img.write_bytes(PNG)
    fake = _FakeVisionLLM()
    tool = VisionTool(fallback_llm=fake, attachments=[_image_attachment(img)])

    result = await tool.execute()

    assert not result.is_error, result.output
    assert result.output == "红色"
    blocks = fake.messages[0].content
    assert any(b.type == ContentType.IMAGE for b in blocks)


async def test_empty_arguments_do_not_pick_between_two_images(tmp_path):
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    a.write_bytes(PNG)
    b.write_bytes(PNG)
    fake = _FakeVisionLLM()
    tool = VisionTool(
        fallback_llm=fake,
        attachments=[_image_attachment(a), _image_attachment(b)],
    )

    result = await tool.execute()

    assert result.is_error
    assert "没有拿到图片数据" in result.output
    assert fake.messages is None  # 没瞎猜，根本没调模型


async def test_empty_arguments_ignore_non_image_attachment(tmp_path):
    """唯一附件是 PDF/Office 时不能自动当图片用——那会给出误导性的报错。"""
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    fake = _FakeVisionLLM()
    tool = VisionTool(
        fallback_llm=fake,
        attachments=[{"name": pdf.name, "path": str(pdf), "kind": "pdf"}],
    )

    result = await tool.execute()

    assert result.is_error
    assert fake.messages is None


async def test_image_name_with_path_only_reads_from_disk(tmp_path):
    """Web 附件只有 path、没有 data；image_name 必须回退读盘。"""
    img = tmp_path / "web.png"
    img.write_bytes(PNG)
    fake = _FakeVisionLLM()
    tool = VisionTool(
        fallback_llm=fake,
        attachments=[{"name": img.name, "path": str(img), "kind": "image"}],
    )

    result = await tool.execute(image_name=img.name)

    assert not result.is_error, result.output
    assert result.output == "红色"
    assert result.metadata["media_type"] == "image/png"


async def test_unknown_image_name_lists_available(tmp_path):
    img = tmp_path / "known.png"
    img.write_bytes(PNG)
    tool = VisionTool(
        fallback_llm=_FakeVisionLLM(),
        attachments=[_image_attachment(img)],
    )

    result = await tool.execute(image_name="missing.png")

    assert result.is_error
    assert "未找到用户上传的图片" in result.output
    assert "known.png" in result.output


@pytest.mark.parametrize("att", [{"name": "x.png"}, {"name": "x.png", "path": "", "kind": "image"}])
async def test_image_name_without_data_or_path_reports_missing(att, tmp_path):
    tool = VisionTool(fallback_llm=_FakeVisionLLM(), attachments=[att])

    result = await tool.execute(image_name=att["name"])

    assert result.is_error
    assert "没有图片数据" in result.output
