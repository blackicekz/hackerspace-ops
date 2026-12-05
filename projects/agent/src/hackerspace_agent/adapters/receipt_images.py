import subprocess
from io import BytesIO
from math import ceil, isqrt
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image


def render_pdf_pages(source: Path, directory: Path) -> tuple[Path, ...]:
    subprocess.run(
        ["pdftoppm", "-r", "150", "-png", str(source), str(directory / "page")],
        check=True,
        capture_output=True,
        timeout=30,
    )
    pages = tuple(sorted(directory.glob("page-*.png")))
    if not pages:
        raise ValueError("receipt contains no pages")
    return pages


def receipt_photo(content: bytes, media_type: str) -> bytes:
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        source = directory / "receipt"
        source.write_bytes(content)
        paths = (
            render_pdf_pages(source, directory) if media_type == "application/pdf" else (source,)
        )
        columns = isqrt(len(paths))
        rows = ceil(len(paths) / columns)
        tile_bound = min(1500, 9000 // (columns + rows))
        if tile_bound < 100:
            raise ValueError("receipt has too many pages for one photo")
        pages = []
        for path in paths:
            with Image.open(path) as original:
                page = original.convert("RGB")
                page.thumbnail((tile_bound, tile_bound))
                pages.append(page)
        tile_width = max(page.width for page in pages)
        tile_height = max(page.height for page in pages)
        width, height = tile_width * columns, tile_height * rows
        result = Image.new(
            "RGB", (max(width, ceil(height / 20)), max(height, ceil(width / 20))), "white"
        )
        for index, page in enumerate(pages):
            result.paste(page, (index % columns * tile_width, index // columns * tile_height))
        output = BytesIO()
        result.save(output, format="PNG")
        photo = output.getvalue()
        if len(photo) > 10_000_000:
            raise ValueError("receipt image exceeds Telegram photo limit")
        return photo
