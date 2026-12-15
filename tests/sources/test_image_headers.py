from __future__ import annotations

import base64
from pathlib import Path

import pymupdf

from paperloom.sources.image_headers import image_size

# A 1×1 lossless WebP, as a browser would paste it.
WEBP = base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA==")


def _image(path: Path, width: int, height: int) -> Path:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
    pix.clear_with(200)
    if path.suffix == ".jpg":
        path.write_bytes(pix.tobytes("jpeg"))
    else:
        pix.save(path)
    return path


def _webp(chunk: bytes, data: bytes) -> bytes:
    body = b"WEBP" + chunk + len(data).to_bytes(4, "little") + data
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def test_png_and_jpeg_sizes_come_from_their_headers(tmp_path: Path) -> None:
    png, jpeg = _image(tmp_path / "a.png", 430, 225), _image(tmp_path / "b.jpg", 1356, 725)
    assert image_size(png) == (430, 225) and image_size(jpeg) == (1356, 725)
    assert image_size(png.read_bytes()) == (430, 225) and image_size(jpeg.read_bytes()) == (1356, 725)


def test_webp_sizes_cover_lossy_lossless_and_extended_files() -> None:
    assert image_size(WEBP) == (1, 1)
    lossy = b"\x00\x00\x00" + b"\x9d\x01\x2a" + (640).to_bytes(2, "little") + (480).to_bytes(2, "little")
    assert image_size(_webp(b"VP8 ", lossy)) == (640, 480)
    lossless = b"\x2f" + ((3000 - 1) | (2000 - 1) << 14).to_bytes(4, "little")
    assert image_size(_webp(b"VP8L", lossless)) == (3000, 2000)
    extended = b"\x10\x00\x00\x00" + (9999).to_bytes(3, "little") + (4999).to_bytes(3, "little")
    assert image_size(_webp(b"VP8X", extended)) == (10000, 5000)


def test_other_or_damaged_data_has_no_size(tmp_path: Path) -> None:
    (tmp_path / "c.gif").write_bytes(b"GIF89a")
    assert image_size(tmp_path / "c.gif") is None
    assert image_size(tmp_path / "missing.png") is None
    assert image_size(b"hello") is None
    assert image_size(b"\xff\xd8\xff\xe0\x00") is None  # A JPEG cut off before its frame header.
    assert image_size(_webp(b"VP8 ", b"\x00" * 10)) is None
