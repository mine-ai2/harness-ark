"""PDF pages as images for `view_media` (opt-in: `tools.view_media.pdf`).

A PDF the model needs to read as a document — scanned pages, tables, stamps,
signatures — is rendered page by page to PNG and attached like any image, so
it reaches every provider through the existing image path. Rendering uses
pypdfium2 (Apache-2.0/BSD; PDFium) and Pillow, imported lazily: without them
the tool says so instead of failing at import.

Rendered pages are cached under `$ARK_HOME/cache/view_media/<sha256>/` — the
attachment is re-read from disk on every provider call, so the file must
outlive the tool call. Cache folders untouched for `CACHE_MAX_AGE_DAYS` are
pruned when a new one is written.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

DEFAULT_PAGES = 3
MAX_PAGES_PER_CALL = 5
MAX_EDGE_PX = 1568  # Anthropic's no-downscale edge; fine for OpenAI-style APIs
MAX_SCALE = 4.0  # 288 dpi — a tiny page is not blown up past this
CACHE_MAX_AGE_DAYS = 30

# PDFium is not thread-safe and view_media runs in a worker thread.
_PDFIUM_LOCK = threading.Lock()


class PdfPagesError(Exception):
    """A message for the agent (the caller turns it into a ToolError)."""


@dataclass
class RenderedPages:
    total: int
    pages: list[int]
    images: list[Path]
    skipped: list[int] = field(default_factory=list)


def is_available() -> bool:
    try:
        import PIL  # noqa: F401
        import pypdfium2  # noqa: F401
    except ImportError:
        return False
    return True


def parse_pages(spec: object, total: int) -> list[int]:
    """1-based page numbers from "1-3", "5", "2,4-6", "7-" (to the end), or
    None for the first DEFAULT_PAGES. Order kept, duplicates dropped."""
    if spec is None or not str(spec).strip():
        return list(range(1, min(total, DEFAULT_PAGES) + 1))
    out: list[int] = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*(-\s*(\d*))?", part)
        if not m:
            raise PdfPagesError(
                f"pages: {part!r} is not a page number or a range like \"2-4\""
            )
        first = int(m.group(1))
        last = first if m.group(2) is None else (int(m.group(3)) if m.group(3) else total)
        if first < 1 or last < first:
            raise PdfPagesError(f"pages: {part!r} is not a valid range (pages start at 1)")
        if first > total:
            raise PdfPagesError(
                f"pages: {first} is past the end — this PDF has {total} page"
                f"{'' if total == 1 else 's'}"
            )
        for n in range(first, min(last, total) + 1):
            if n not in out:
                out.append(n)
    if not out:
        raise PdfPagesError("pages: name at least one page, e.g. \"1-3\"")
    return out


def format_pages(pages: list[int]) -> str:
    """[1,2,3,5] → "1-3, 5"."""
    runs: list[str] = []
    start = prev = None
    for n in pages:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            runs.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    if start is not None:
        runs.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ", ".join(runs)


def cache_root() -> Path:
    return paths.ark_home() / "cache" / "view_media"


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:32]


def _prune(root: Path, keep: Path) -> None:
    cutoff = time.time() - CACHE_MAX_AGE_DAYS * 86400
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry == keep or not entry.is_dir():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


# Channel spread at or below this is anti-aliasing noise, not colour.
_GRAY_TOLERANCE = 12


def _compact(image):
    """A page with no real colour is saved as 8-bit grayscale: a text page is
    ~50 KB instead of ~500 KB as RGB, and attachments are re-sent with every
    provider call. Colour pages (maps, plats, highlights) stay RGB."""
    from PIL import ImageChops

    if image.mode == "L":
        return image
    rgb = image.convert("RGB")
    r, g, b = rgb.split()
    spread = max(
        ImageChops.difference(r, g).getextrema()[1],
        ImageChops.difference(g, b).getextrema()[1],
    )
    return rgb.convert("L") if spread <= _GRAY_TOLERANCE else rgb


def render(path: Path, pages_spec: object = None, *, max_edge: int = MAX_EDGE_PX) -> RenderedPages:
    """Render the requested pages of the PDF at `path` to cached PNGs."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise PdfPagesError(
            "PDF pages need the `pypdfium2` and `Pillow` packages on the harness "
            "host. Extract the text with run_command (pypdf) instead."
        )

    digest = _digest(path)
    folder = cache_root() / digest
    with _PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(path))
        except pdfium.PdfiumError as e:
            raise PdfPagesError(
                f"could not open {path.name!r} as a PDF ({e}) — it may be "
                "damaged or password-protected"
            )
        try:
            total = len(doc)
            if total == 0:
                raise PdfPagesError(f"{path.name!r} has no pages")
            wanted = parse_pages(pages_spec, total)
            selected = wanted[:MAX_PAGES_PER_CALL]
            skipped = wanted[MAX_PAGES_PER_CALL:]
            folder.mkdir(parents=True, exist_ok=True)
            images: list[Path] = []
            for n in selected:
                out = folder / f"p{n}-{max_edge}.png"
                if not out.is_file():
                    page = doc[n - 1]
                    try:
                        width, height = page.get_size()
                        scale = min(max_edge / max(width, height, 1.0), MAX_SCALE)
                        image = page.render(scale=scale).to_pil()
                    finally:
                        page.close()
                    tmp = out.with_name(out.name + ".tmp")
                    _compact(image).save(tmp, format="PNG")
                    os.replace(tmp, out)
                images.append(out)
        finally:
            doc.close()
    os.utime(folder)  # a cache hit keeps the folder young
    _prune(folder.parent, keep=folder)
    return RenderedPages(total=total, pages=selected, images=images, skipped=skipped)
