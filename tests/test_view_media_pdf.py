"""view_media PDF pages (tools.view_media.pdf) — the 2026-12 Talos review:
`view_media` rejected PDFs, so the model scraped PDF internals with regex and
zlib through run_command to read a contract."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from ark import pdf_pages, tools
from ark.config import AgentConfig
from ark.provider import to_anthropic_messages, to_google_contents, to_openai_messages
from ark.tools import ToolContext
from ark.types import ToolCall, ToolResult


def make_pdf(path: Path, pages: int = 8, *, color_page: int | None = None) -> Path:
    c = canvas.Canvas(str(path), pagesize=letter)
    for i in range(1, pages + 1):
        if i == color_page:
            c.setFillColorRGB(0.9, 0.2, 0.1)
            c.rect(72, 400, 300, 200, fill=1)
        c.setFillColorRGB(0, 0, 0)
        c.setFont("Helvetica", 11)
        for line in range(30):
            c.drawString(72, 740 - line * 13, f"Page {i} line {line}: Lessor grants the leasehold.")
        c.showPage()
    c.save()
    return path


def make_ctx(tmp_path, *, pdf_on=True):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = MagicMock()
    cfg.tools = {"view_media": {"pdf": True}} if pdf_on else {}
    return ToolContext(
        conn=MagicMock(), config=cfg,
        agent=AgentConfig(name="t", provider="a", model="m", workspace=ws),
        session_id="s", cwd=ws, loaded_skills=set(),
    )


def run(ctx, **args):
    ctx.pending_attachments = []
    return asyncio.run(tools.execute("view_media", args, ctx=ctx))


@pytest.fixture
def pdf_ctx(ark_home, tmp_path):
    ctx = make_ctx(tmp_path)
    make_pdf(ctx.cwd / "contract.pdf")
    return ctx


def test_default_is_the_first_three_pages_as_images(pdf_ctx):
    out, err = run(pdf_ctx, path="contract.pdf")
    assert err is False, out
    assert out.startswith("attached pages 1-3 of 8 of 'contract.pdf' as images")
    assert 'More: view_media(path, pages="4-8")' in out
    atts = pdf_ctx.pending_attachments
    assert [a["type"] for a in atts] == ["image"] * 3
    assert all(a["mime"] == "image/png" for a in atts)
    for a in atts:
        p = Path(a["path"])
        assert p.is_file() and str(p).startswith(str(pdf_pages.cache_root()))
        with Image.open(p) as im:
            assert max(im.size) == pdf_pages.MAX_EDGE_PX
            assert im.mode == "L"  # a text page is saved as grayscale


def test_page_list_and_open_range(pdf_ctx):
    out, err = run(pdf_ctx, path="contract.pdf", pages="2, 5-6")
    assert err is False and out.startswith("attached pages 2, 5-6 of 8")
    assert [Path(a["path"]).name for a in pdf_ctx.pending_attachments] == [
        "p2-1568.png", "p5-1568.png", "p6-1568.png",
    ]
    out, err = run(pdf_ctx, path="contract.pdf", pages="7-")
    assert err is False and out.startswith("attached pages 7-8 of 8")
    assert "More:" not in out  # nothing left


def test_single_page_and_integer_argument(pdf_ctx):
    out, err = run(pdf_ctx, path="contract.pdf", pages=4)
    assert err is False and out.startswith("attached page 4 of 8")
    assert len(pdf_ctx.pending_attachments) == 1


def test_at_most_five_pages_per_call(pdf_ctx):
    out, err = run(pdf_ctx, path="contract.pdf", pages="1-8")
    assert err is False
    assert len(pdf_ctx.pending_attachments) == 5
    assert "Pages 6-8 were not attached (at most 5 per call)" in out


@pytest.mark.parametrize(
    "pages, message",
    [
        ("9", "9 is past the end — this PDF has 8 pages"),
        ("abc", "is not a page number or a range"),
        ("0", "pages start at 1"),
        ("5-2", "pages start at 1"),
    ],
)
def test_bad_pages_are_explained(pdf_ctx, pages, message):
    out, err = run(pdf_ctx, path="contract.pdf", pages=pages)
    assert err is True and message in out
    assert not pdf_ctx.pending_attachments


def test_pages_on_an_image_is_refused(ark_home, tmp_path):
    ctx = make_ctx(tmp_path)
    Image.new("RGB", (4, 4)).save(ctx.cwd / "x.png")
    out, err = run(ctx, path="x.png", pages="1")
    assert err is True and "PDFs only" in out


def test_off_by_default(ark_home, tmp_path):
    ctx = make_ctx(tmp_path, pdf_on=False)
    make_pdf(ctx.cwd / "contract.pdf", pages=1)
    out, err = run(ctx, path="contract.pdf")
    assert err is True
    assert "unsupported media type 'application/pdf'" in out
    assert "tools.view_media.pdf" in out and "pypdf" in out
    assert not ctx.pending_attachments


def test_misnamed_pdf_is_detected_by_magic_bytes(ark_home, tmp_path):
    ctx = make_ctx(tmp_path)
    make_pdf(ctx.cwd / "scan.bin", pages=2)
    out, err = run(ctx, path="scan.bin")
    assert err is False and out.startswith("attached pages 1-2 of 2 of 'scan.bin'")


def test_damaged_pdf_is_explained(ark_home, tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.cwd / "broken.pdf").write_bytes(b"%PDF-1.7\nthis is not really a pdf")
    out, err = run(ctx, path="broken.pdf")
    assert err is True
    assert "could not open 'broken.pdf' as a PDF" in out


def test_missing_renderer_is_explained(pdf_ctx, monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdfium2", None)  # import → ImportError
    out, err = run(pdf_ctx, path="contract.pdf")
    assert err is True and "pypdfium2" in out
    assert pdf_pages.is_available() is False


def test_colour_page_stays_rgb(ark_home, tmp_path):
    ctx = make_ctx(tmp_path)
    make_pdf(ctx.cwd / "plat.pdf", pages=2, color_page=2)
    out, err = run(ctx, path="plat.pdf", pages="1-2")
    assert err is False
    modes = []
    for a in ctx.pending_attachments:
        with Image.open(a["path"]) as im:
            modes.append(im.mode)
    assert modes == ["L", "RGB"]


def test_rendered_pages_are_cached(pdf_ctx):
    run(pdf_ctx, path="contract.pdf", pages="1")
    first = Path(pdf_ctx.pending_attachments[0]["path"])
    stamp = first.stat().st_mtime_ns
    run(pdf_ctx, path="contract.pdf", pages="1")
    again = Path(pdf_ctx.pending_attachments[0]["path"])
    assert again == first and again.stat().st_mtime_ns == stamp
    # Another file (different bytes) gets its own folder.
    make_pdf(pdf_ctx.cwd / "other.pdf", pages=3)
    run(pdf_ctx, path="other.pdf", pages="1")
    assert Path(pdf_ctx.pending_attachments[0]["path"]).parent != first.parent


def test_old_cache_folders_are_pruned(pdf_ctx):
    root = pdf_pages.cache_root()
    stale = root / "stale"
    young = root / "young"
    for d in (stale, young):
        d.mkdir(parents=True)
        (d / "p1-1568.png").write_bytes(b"x")
    old = time.time() - (pdf_pages.CACHE_MAX_AGE_DAYS + 1) * 86400
    os.utime(stale, (old, old))
    run(pdf_ctx, path="contract.pdf", pages="1")
    assert not stale.exists() and young.exists()


def test_format_pages():
    assert pdf_pages.format_pages([1, 2, 3, 5, 7, 8]) == "1-3, 5, 7-8"
    assert pdf_pages.format_pages([4]) == "4"


def test_readiness():
    assert tools.view_media_readiness({}) == {"pdf": False, "pdf_enabled": False}
    assert tools.view_media_readiness({"view_media": {"pdf": True}}) == {"pdf": True, "pdf_enabled": True}


# --- Several page images reach every provider ---------------------------------


@pytest.fixture
def three_pages(pdf_ctx):
    out, err = run(pdf_ctx, path="contract.pdf")
    assert err is False
    return [
        ToolCall(id="t1", name="view_media", input={"path": "contract.pdf"}),
        ToolResult(
            call_id="t1", output=out, is_error=False, name="view_media",
            attachments=list(pdf_ctx.pending_attachments),
        ),
    ]


def test_openai_openrouter_gets_every_page(three_pages):
    """Production path (OpenRouter): one follow-up user message, one
    image_url block per page."""
    out = to_openai_messages("sys", three_pages)
    tool_idx = next(i for i, m in enumerate(out) if m.get("role") == "tool")
    follow = out[tool_idx + 1]
    assert follow["role"] == "user"
    images = [p for p in follow["content"] if p["type"] == "image_url"]
    assert len(images) == 3
    assert all(p["image_url"]["url"].startswith("data:image/png;base64,") for p in images)


def test_anthropic_gets_every_page(three_pages):
    out = to_anthropic_messages(three_pages)
    msg = next(m for m in out if m["role"] == "user" and isinstance(m["content"], list))
    block = msg["content"][0]
    assert block["type"] == "tool_result"
    assert [p["type"] for p in block["content"]] == ["text", "image", "image", "image"]


def test_google_gets_every_page(three_pages):
    last = to_google_contents(three_pages)[-1]
    assert last.role == "user"
    assert sum(1 for p in last.parts if p.inline_data is not None) == 3
