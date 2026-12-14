# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for scripts/screenshot_drift.py: noise-only screenshot changes are restored."""

from __future__ import annotations

import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from scripts.docs_gen.common import REPO_ROOT
from scripts.screenshot_drift import (
    SCREENSHOT_DIR,
    UnsupportedPngError,
    decode_png,
    differing_pixels,
    drop_noise,
)


def _chunk(kind: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(kind + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)


def _predict(kind: int, line: bytes, prev: bytes, i: int) -> int:
    """PNG filter predictor for byte ``i``, written out from the spec (3 bytes per pixel)."""
    a = line[i - 3] if i >= 3 else 0
    b = prev[i]
    c = prev[i - 3] if i >= 3 else 0
    if kind == 1:
        return a
    if kind == 2:
        return b
    if kind == 3:
        return (a + b) // 2
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _png(
    pixels: list[list[tuple[int, int, int]]], *, filter_type: int = 0, depth: int = 8
) -> bytes:
    """Encode RGB rows, every row with ``filter_type`` (0 None, 1 Sub, 2 Up, 3 Average, 4 Paeth)."""
    height, width = len(pixels), len(pixels[0])
    raw = bytearray()
    prev = bytes(width * 3)
    for row in pixels:
        line = bytes(c for px in row for c in px)
        filtered = line
        if filter_type:
            filtered = bytes(
                (line[i] - _predict(filter_type, line, prev, i)) & 0xFF for i in range(len(line))
            )
        raw += bytes([filter_type]) + filtered
        prev = line
    header = struct.pack(">IIBBBBB", width, height, depth, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _chunk(b"IEND", b"")
    )


def _canvas(width: int = 40, height: int = 30) -> list[list[tuple[int, int, int]]]:
    return [
        [(x * 5 % 256, y * 7 % 256, (x + y) % 256) for x in range(width)] for y in range(height)
    ]


def _with_changed(
    pixels: list[list[tuple[int, int, int]]], count: int
) -> list[list[tuple[int, int, int]]]:
    out = [list(row) for row in pixels]
    width = len(out[0])
    for n in range(count):
        r, g, b = out[n // width][n % width]
        out[n // width][n % width] = ((r + 1) % 256, g, b)
    return out


@pytest.mark.parametrize("filter_type", [1, 2, 3, 4], ids=["sub", "up", "average", "paeth"])
def test_decode_reverses_filter(filter_type: int) -> None:
    pixels = _canvas()
    assert decode_png(_png(pixels, filter_type=filter_type)) == decode_png(_png(pixels))


def test_counts_differing_pixels() -> None:
    base = _canvas()
    assert differing_pixels(decode_png(_png(base)), decode_png(_png(_with_changed(base, 37)))) == 37


def test_size_change_is_not_comparable() -> None:
    assert differing_pixels(decode_png(_png(_canvas(40))), decode_png(_png(_canvas(41)))) is None


def test_rejects_malformed_header() -> None:
    data = bytearray(_png(_canvas()))
    data[8:12] = struct.pack(">I", 12)  # IHDR claims 12 bytes instead of 13
    with pytest.raises(UnsupportedPngError):
        decode_png(bytes(data))


def test_rejects_unsupported_png() -> None:
    with pytest.raises(UnsupportedPngError):
        decode_png(_png([[(0, 0, 0)]], depth=16))


def test_committed_screenshots_decode() -> None:
    """Chromium's real output (adaptive filters) must stay readable, or every change is kept."""
    for path in sorted((REPO_ROOT / SCREENSHOT_DIR).glob("*.png")):
        image = decode_png(path.read_bytes())
        assert differing_pixels(image, image) == 0, path.name


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    shots = tmp_path / SCREENSHOT_DIR
    shots.mkdir(parents=True)
    base = _canvas()
    for name in ("noise", "real", "resized"):
        (shots / f"{name}.png").write_bytes(_png(base))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base")
    (shots / "noise.png").write_bytes(_png(_with_changed(base, 9)))
    (shots / "real.png").write_bytes(_png(_with_changed(base, 300)))
    (shots / "resized.png").write_bytes(_png(_canvas(41)))
    (shots / "new.png").write_bytes(_png(base))
    return tmp_path


def test_restores_only_noise(repo: Path) -> None:
    restored = drop_noise(repo, min_pixels=10)

    assert restored == [f"{SCREENSHOT_DIR}/noise.png"]
    status = _git(repo, "status", "--porcelain", "--", SCREENSHOT_DIR).splitlines()
    assert sorted(status) == [
        f" M {SCREENSHOT_DIR}/real.png",
        f" M {SCREENSHOT_DIR}/resized.png",
        f"?? {SCREENSHOT_DIR}/new.png",
    ]
