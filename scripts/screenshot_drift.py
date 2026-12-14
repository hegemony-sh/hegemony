# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Drop regenerated docs screenshots that differ from git only by noise.

The weekly ``docs-screenshots`` job in ``ci-heavy.yml`` regenerates
``docs/assets/screenshots/`` and opens a refresh PR when any file changed.
Browser anti-aliasing is not byte-stable, so a run often changes a few dozen
pixels of an otherwise identical page, and the PR proposes nothing a reader
would see. This script compares each modified PNG with its committed version
and restores the committed file when fewer than ``--min-pixels`` pixels
differ. The job's ``git diff --quiet`` check then sees no change and opens no
PR.

A file is always kept, never restored, when the comparison cannot be trusted
to call it noise: new files, a changed image size, or a PNG form the decoder
here does not read (palette, 16-bit or interlaced images).

Deliberately stdlib-only: the job installs Node for Playwright and no Python
dependencies.
"""

from __future__ import annotations

import argparse
import struct
import subprocess
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCREENSHOT_DIR = "docs/assets/screenshots"
DEFAULT_MIN_PIXELS = 500

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Colour type -> channels, for 8-bit images: grey, RGB, grey+alpha, RGBA.
_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}


class UnsupportedPngError(ValueError):
    """The PNG uses a form this decoder does not read."""


@dataclass(frozen=True)
class Image:
    """A decoded 8-bit PNG: raw rows, ``channels`` bytes per pixel."""

    width: int
    height: int
    channels: int
    rows: tuple[bytes, ...]


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter(kind: int, line: bytes, prev: bytes, bpp: int) -> bytes:
    if kind == 0:
        return line
    if kind == 2:
        return bytes((x + b) & 0xFF for x, b in zip(line, prev, strict=True))
    out = bytearray(line)
    n = len(out)
    if kind == 1:
        for i in range(bpp, n):
            out[i] = (out[i] + out[i - bpp]) & 0xFF
    elif kind == 3:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (out[i] + ((left + prev[i]) >> 1)) & 0xFF
    elif kind == 4:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            upleft = prev[i - bpp] if i >= bpp else 0
            out[i] = (out[i] + _paeth(left, prev[i], upleft)) & 0xFF
    else:
        raise UnsupportedPngError(f"unknown filter type {kind}")
    return bytes(out)


def decode_png(data: bytes) -> Image:
    """Decode an 8-bit, non-interlaced grey/RGB/RGBA PNG into raw rows.

    Raises:
        UnsupportedPngError: For any other PNG form, or data that is not a PNG.
    """
    if not data.startswith(_PNG_SIGNATURE):
        raise UnsupportedPngError("not a PNG")
    pos = len(_PNG_SIGNATURE)
    header: tuple[int, ...] | None = None
    idat = bytearray()
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            if len(body) != 13:
                raise UnsupportedPngError("malformed IHDR chunk")
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break
    if header is None:
        raise UnsupportedPngError("no IHDR chunk")
    width, height, depth, colour, _, _, interlace = header
    if depth != 8 or colour not in _CHANNELS or interlace:
        raise UnsupportedPngError(f"bit depth {depth}, colour type {colour}, interlace {interlace}")
    channels = _CHANNELS[colour]
    stride = width * channels
    raw = zlib.decompress(bytes(idat))
    if len(raw) != height * (stride + 1):
        raise UnsupportedPngError("image data does not match the header size")
    rows: list[bytes] = []
    prev = bytes(stride)
    for y in range(height):
        start = y * (stride + 1)
        prev = _unfilter(raw[start], raw[start + 1 : start + 1 + stride], prev, channels)
        rows.append(prev)
    return Image(width, height, channels, tuple(rows))


def differing_pixels(a: Image, b: Image) -> int | None:
    """Count pixels that differ in any channel; ``None`` if the sizes differ."""
    if (a.width, a.height, a.channels) != (b.width, b.height, b.channels):
        return None
    step = a.channels
    count = 0
    for row_a, row_b in zip(a.rows, b.rows, strict=True):
        if row_a == row_b:
            continue
        for i in range(0, len(row_a), step):
            if row_a[i : i + step] != row_b[i : i + step]:
                count += 1
    return count


def _git(*args: str, repo: Path) -> bytes:
    return subprocess.run(  # noqa: S603 - fixed git arguments, no shell
        ["git", *args],  # noqa: S607 - git on PATH, as in every CI job
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout


def modified_screenshots(repo: Path) -> list[str]:
    """Tracked PNGs under the screenshot directory that differ from ``HEAD``.

    New (untracked) files are not listed: there is nothing to compare them with.
    """
    out = _git("diff", "--name-only", "--diff-filter=M", "HEAD", "--", SCREENSHOT_DIR, repo=repo)
    return [p for p in out.decode().splitlines() if p.endswith(".png")]


def noise_pixels(path: str, repo: Path) -> int | None:
    """Differing pixels between the working copy and ``HEAD``; ``None`` if not comparable."""
    try:
        new = decode_png((repo / path).read_bytes())
        old = decode_png(_git("show", f"HEAD:{path}", repo=repo))
    except (UnsupportedPngError, zlib.error, struct.error) as exc:
        print(f"{path}: kept, cannot compare ({exc})")
        return None
    pixels = differing_pixels(new, old)
    if pixels is None:
        print(f"{path}: kept, image size changed")
    return pixels


def drop_noise(repo: Path, min_pixels: int) -> list[str]:
    """Restore each modified screenshot that differs by fewer than ``min_pixels``.

    Returns:
        The restored paths.
    """
    restored: list[str] = []
    for path in modified_screenshots(repo):
        pixels = noise_pixels(path, repo)
        if pixels is None:
            continue
        if pixels < min_pixels:
            _git("checkout", "HEAD", "--", path, repo=repo)
            restored.append(path)
            print(f"{path}: restored, {pixels} pixels differ (< {min_pixels})")
        else:
            print(f"{path}: kept, {pixels} pixels differ")
    return restored


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(
        description="Restore regenerated docs screenshots that differ from HEAD only by noise."
    )
    parser.add_argument(
        "--min-pixels",
        type=int,
        default=DEFAULT_MIN_PIXELS,
        help=f"keep a screenshot only if at least this many pixels differ (default {DEFAULT_MIN_PIXELS})",
    )
    args = parser.parse_args(argv)
    drop_noise(REPO_ROOT, args.min_pixels)
    return 0


if __name__ == "__main__":
    sys.exit(main())
