#!/usr/bin/env python3
"""Extract music and graphics from DRAGON #4's DRAGON#4.EXE.

Issue #4 does not use DIET/EOS blocks.  Its resources are described by a
contiguous directory at 0x4DD62E (372 records, 33 bytes each).  Directory
payload offsets are relative to 0x3ED60.  Five complete FastTracker II XM
modules are embedded directly in the LE image.

Sprites use a simple raw VGA layout: little-endian 16-bit width and height,
a 768-byte 6-bit palette, then ``width * height`` palette indices.  Fonts are
256 8-pixel-wide monochrome glyphs (16 rows for ``.F16``, 8 for ``.F08``).
Both are converted to 24-bit truecolor PNG files (palette indices are
expanded to RGB); fonts are rendered as 16x16 glyph atlases with a fixed
black/white palette.
"""

from __future__ import annotations

import argparse
import re
import struct
import sys
import zlib
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

SCRIPT = Path(__file__).resolve()
TOOLS_DIR = SCRIPT.parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from magazines import (  # noqa: E402 - path bootstrap must run first
    add_edition_args,
    relative_to_root,
    resolve_edition,
    resolve_out_dir,
    resolve_source,
)

XM_MAGIC = b"Extended Module: "
DIR_START = 0x4DD62E
DIR_STRIDE = 33
DIR_COUNT = 372
DIR_KIND = 0x2710

# Resource payload offsets in the directory are relative to this point in the
# LE image.  It is also the start of the first resource (BALL.SPR).
RESOURCE_BASE = 0x3ED60
PALETTE_SIZE = 768
SPR_HEADER_SIZE = 4 + PALETTE_SIZE
FONT_GLYPHS = 256
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@dataclass
class Resource:
    name: str
    kind: int
    size: int
    offset: int


@dataclass
class XMInfo:
    name: str
    filename: str
    offset: int
    size: int
    channels: int
    patterns: int
    instruments: int
    tempo: int
    bpm: int
    data: bytes


@dataclass
class ImageAsset:
    filename: str
    width: int
    height: int
    pixels: bytes
    palette: bytes
    source_name: str
    source_offset: int
    note: str


@dataclass
class FontAtlas:
    width: int
    height: int
    pixels: bytes


@dataclass
class SpriteInfo:
    width: int
    height: int
    pixels: bytes
    palette: bytes


def resource_records(data: bytes) -> list[Resource]:
    """Parse the custom resource directory."""
    records: list[Resource] = []
    for index in range(DIR_COUNT):
        offset = DIR_START + index * DIR_STRIDE
        if offset + DIR_STRIDE > len(data):
            break
        name = data[offset:offset + 13].split(b"\x00", 1)[0].decode(
            "ascii", "replace")
        _crc, kind, size, payload, _zero = struct.unpack_from(
            "<IIIII", data, offset + 13)
        records.append(Resource(name, kind, size, payload))
    return records


def resource_payload(data: bytes, record: Resource) -> bytes:
    """Return a directory record's payload using the magazine's load base."""
    start = record.offset + RESOURCE_BASE
    end = start + record.size
    if start < RESOURCE_BASE or end > len(data):
        raise ValueError(
            "%s payload 0x%08X+%d is outside the executable"
            % (record.name, start, record.size)
        )
    return data[start:end]


def scale_vga(value: int) -> int:
    """Scale a 6-bit VGA DAC value (0..63) to 8-bit."""
    value &= 0x3F
    return (value << 2) | (value >> 4)


def png_chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def expand_palette(pixels: bytes, palette: bytes) -> bytes:
    """Expand palette indices to 8-bit RGB triples."""
    rgb = bytearray(len(pixels) * 3)
    for index, value in enumerate(pixels):
        entry = value * 3
        rgb[index * 3:index * 3 + 3] = bytes(
            scale_vga(channel) for channel in palette[entry:entry + 3]
        )
    return bytes(rgb)


def write_rgb_png(path: Path, width: int, height: int,
                  pixels: bytes, palette: bytes) -> None:
    """Write a 24-bit truecolor PNG using the standard library only.

    Truecolor (PNG color type 2) is used instead of indexed color because
    some Windows Photos builds reject palette PNGs that browsers and WIC
    decode without problems.
    """
    if len(pixels) != width * height:
        raise ValueError(
            "%s: pixel count %d != %d" % (path.name, len(pixels), width * height)
        )
    if len(palette) != PALETTE_SIZE:
        raise ValueError("%s: palette must be %d bytes"
                         % (path.name, PALETTE_SIZE))

    rgb = expand_palette(pixels, palette)
    stride = width * 3
    scanlines = bytearray()
    for y in range(height):
        scanlines.append(0)  # PNG filter: None
        scanlines += rgb[y * stride:(y + 1) * stride]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        PNG_MAGIC
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(bytes(scanlines), 9))
        + png_chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def parse_sprite(payload: bytes) -> SpriteInfo:
    """Decode the magazine's raw VGA sprite layout."""
    if len(payload) < SPR_HEADER_SIZE:
        raise ValueError("sprite is shorter than its %d-byte header"
                         % SPR_HEADER_SIZE)
    width, height = struct.unpack_from("<HH", payload)
    if not (0 < width <= 640 and 0 < height <= 480):
        raise ValueError("implausible sprite size %dx%d" % (width, height))
    expected = SPR_HEADER_SIZE + width * height
    if len(payload) != expected:
        raise ValueError(
            "sprite %dx%d needs %d bytes, got %d"
            % (width, height, expected, len(payload))
        )
    palette = payload[4:SPR_HEADER_SIZE]
    if any(value > 0x3F for value in palette):
        raise ValueError("sprite palette contains a value above 0x3F")
    return SpriteInfo(
        width=width,
        height=height,
        pixels=payload[SPR_HEADER_SIZE:],
        palette=palette,
    )


def font_glyph_height(extension: str) -> int:
    """Return the row count stored for each glyph of a font resource."""
    heights = {".F16": 16, ".F08": 8}
    try:
        return heights[extension.upper()]
    except KeyError:
        raise ValueError("unsupported font extension %r" % extension) from None


def font_palette() -> bytes:
    """A two-colour palette: black background, white glyph pixels."""
    palette = bytearray(PALETTE_SIZE)
    palette[3:6] = b"\x3f\x3f\x3f"
    return bytes(palette)


def render_font_atlas(font: bytes, glyph_height: int) -> FontAtlas:
    """Render 256 monochrome glyphs into a 16x16 grid."""
    expected = FONT_GLYPHS * glyph_height
    if len(font) != expected:
        raise ValueError(
            "%d glyphs of %d rows need %d bytes, got %d"
            % (FONT_GLYPHS, glyph_height, expected, len(font))
        )
    atlas_width = 16 * 8
    atlas_height = 16 * glyph_height
    pixels = bytearray(atlas_width * atlas_height)
    for glyph in range(FONT_GLYPHS):
        column, row = glyph % 16, glyph // 16
        for y in range(glyph_height):
            bits = font[glyph * glyph_height + y]
            target = (row * glyph_height + y) * atlas_width + column * 8
            for x in range(8):
                if bits & (0x80 >> x):
                    pixels[target + x] = 1
    return FontAtlas(width=atlas_width, height=atlas_height,
                     pixels=bytes(pixels))


def image_assets(data: bytes) -> list[ImageAsset]:
    """Decode every sprite and font listed in the resource directory."""
    assets: list[ImageAsset] = []
    for record in resource_records(data):
        extension = Path(record.name).suffix.upper()
        if extension == ".SPR":
            sprite = parse_sprite(resource_payload(data, record))
            assets.append(ImageAsset(
                filename=Path(record.name).stem + ".png",
                width=sprite.width,
                height=sprite.height,
                pixels=sprite.pixels,
                palette=sprite.palette,
                source_name=record.name,
                source_offset=record.offset + RESOURCE_BASE,
                note="raw 8-bit palette indices",
            ))
        elif extension in {".F16", ".F08"}:
            payload = resource_payload(data, record)
            glyph_height = font_glyph_height(extension)
            atlas = render_font_atlas(payload, glyph_height)
            suffix = extension.lstrip(".")
            assets.append(ImageAsset(
                filename="%s_%s.png" % (Path(record.name).stem, suffix),
                width=atlas.width,
                height=atlas.height,
                pixels=atlas.pixels,
                palette=font_palette(),
                source_name=record.name,
                source_offset=record.offset + RESOURCE_BASE,
                note="256 glyphs, %dx%d pixels each, 16x16 atlas"
                     % (8, glyph_height),
            ))
    return assets


def parse_xm(data: bytes, offset: int, filename: str) -> XMInfo:
    """Validate an XM module and return its header details."""
    if not data.startswith(XM_MAGIC):
        raise ValueError("no XM magic at 0x%08X" % offset)
    if len(data) < 80 or data[37] != 0x1A:
        raise ValueError("bad XM header at 0x%08X" % offset)

    name = data[17:37].split(b"\x00")[0].decode("latin-1").strip()
    version, header_size = struct.unpack_from("<HI", data, 58)
    if version != 0x0104:
        raise ValueError("unsupported XM version %04X" % version)
    (
        _song, _restart, channels, patterns, instruments, _flags, tempo, bpm
    ) = struct.unpack_from("<8H", data, 64)

    pos = 60 + header_size
    if pos > len(data):
        raise ValueError("XM header overruns module at 0x%08X" % offset)
    for _ in range(patterns):
        if pos + 9 > len(data):
            raise ValueError("truncated XM pattern at 0x%08X" % offset)
        header_len, _packing, _rows, data_len = struct.unpack_from(
            "<IBHH", data, pos)
        pos += header_len + data_len
        if pos > len(data):
            raise ValueError("truncated XM pattern at 0x%08X" % offset)
    for _ in range(instruments):
        if pos + 29 > len(data):
            raise ValueError("truncated XM instrument at 0x%08X" % offset)
        size = struct.unpack_from("<I", data, pos)[0]
        sample_count = struct.unpack_from("<H", data, pos + 27)[0]
        sample_headers = pos + size
        if sample_headers + sample_count * 40 > len(data):
            raise ValueError("truncated XM samples at 0x%08X" % offset)
        sample_bytes = sum(
            struct.unpack_from("<I", data, sample_headers + i * 40)[0]
            for i in range(sample_count)
        )
        pos = sample_headers + sample_count * 40 + sample_bytes
        if pos > len(data):
            raise ValueError("truncated XM sample data at 0x%08X" % offset)
    if pos != len(data):
        raise ValueError(
            "XM at 0x%08X parsed to %d bytes, expected %d"
            % (offset, pos, len(data))
        )

    return XMInfo(
        name=name,
        filename=filename,
        offset=offset,
        size=len(data),
        channels=channels,
        patterns=patterns,
        instruments=instruments,
        tempo=tempo,
        bpm=bpm,
        data=data,
    )


def find_modules(data: bytes) -> list[XMInfo]:
    """Find every directory-described XM module in the executable."""
    by_size: dict[int, list[str]] = defaultdict(list)
    for record in resource_records(data):
        if record.name.upper().endswith(".XM") and record.kind == DIR_KIND:
            by_size[record.size].append(record.name)

    sizes = sorted(by_size)
    modules: list[XMInfo] = []
    pos = 0
    while True:
        pos = data.find(XM_MAGIC, pos)
        if pos < 0:
            break
        found = False
        for size in sizes:
            if pos + size > len(data) or not by_size[size]:
                continue
            try:
                info = parse_xm(data[pos:pos + size], pos, by_size[size][0])
            except ValueError:
                continue
            by_size[size].pop(0)
            modules.append(info)
            found = True
            break
        if not found:
            # Some article text starts with the same bytes; ignore it.
            pass
        pos += 1
    return modules


def safe_component(text: str, fallback: str) -> str:
    text = text.strip().strip('"').strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text or fallback


def xm_filename(index: int, info: XMInfo) -> str:
    title = safe_component(info.name, Path(info.filename).stem)
    return "%02d - %s.xm" % (index, title)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract DRAGON #4 music and graphics into out/<edition>/."
    )
    add_edition_args(parser, include_source=True, include_out_dir=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    edition = resolve_edition(args.edition)
    source = resolve_source(edition, args.source)
    out_dir = resolve_out_dir(edition, args.out_dir)

    if not source.is_file():
        print("source not found: %s" % source, file=sys.stderr)
        return 1

    data = source.read_bytes()
    modules = find_modules(data)
    if not modules:
        print("no XM modules found", file=sys.stderr)
        return 1
    try:
        assets = image_assets(data)
    except ValueError as exc:
        print("cannot decode graphics: %s" % exc, file=sys.stderr)
        return 1

    music_dir = out_dir / "music"
    gfx_dir = out_dir / "graphics"
    music_dir.mkdir(parents=True, exist_ok=True)
    gfx_dir.mkdir(parents=True, exist_ok=True)

    rows: list[tuple[str, XMInfo]] = []
    for index, info in enumerate(modules, 1):
        filename = xm_filename(index, info)
        (music_dir / filename).write_bytes(info.data)
        rows.append((filename, info))
        print("music  %s  (%d bytes)" % (filename, info.size))

    for asset in assets:
        write_rgb_png(
            gfx_dir / asset.filename, asset.width, asset.height,
            asset.pixels, asset.palette,
        )
        print("gfx    %s  (%dx%d)" % (asset.filename, asset.width, asset.height))

    sprite_count = sum(1 for asset in assets
                       if Path(asset.source_name).suffix.upper() == ".SPR")
    font_count = len(assets) - sprite_count

    lines = [
        "# %s - extracted music and graphics" % edition.title,
        "",
        "- Edition: `%s`" % edition.key,
        "- Source: `%s`" % relative_to_root(source),
        "- Extractor: `%s`" % relative_to_root(SCRIPT),
        "- Music: %d complete FastTracker II XM modules" % len(modules),
        "- Graphics: %d sprite PNGs and %d font atlases (%d PNG files)"
        % (sprite_count, font_count, len(assets)),
        "- Music files are byte-for-byte copies of modules embedded in the LE image.",
        "- PNG files are 24-bit truecolor; 6-bit VGA palette values are "
        "expanded to 8-bit with `(v << 2) | (v >> 4)`.",
        "- Existing article text in `out/<edition>/` is unchanged.",
        "",
        "## Music",
        "",
        "| File | Internal name | Directory entry | Channels | Patterns | Instruments | Tempo | BPM | Size | Offset |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for filename, info in rows:
        lines.append(
            "| [%s](music/%s) | %s | %s | %d | %d | %d | %d | %d | %d | 0x%08X |"
            % (
                filename, filename.replace(" ", "%20"),
                info.name.replace("|", "\\|") or "(empty)",
                info.filename, info.channels, info.patterns, info.instruments,
                info.tempo, info.bpm, info.size, info.offset,
            )
        )
    lines += [
        "",
        "## Graphics",
        "",
        "Directory payload offsets are relative to 0x%08X. A sprite is a "
        "little-endian 16-bit width and height, a 768-byte 6-bit VGA palette, "
        "then one palette index per pixel. Indices are expanded to RGB in "
        "the PNGs so viewers that dislike indexed PNGs still work. A font is "
        "256 monochrome glyphs stored as 8 rows (`.F08`) or 16 rows (`.F16`) "
        "of 8 pixels each; the PNGs arrange them in a 16x16 grid with black "
        "background and white glyphs." % RESOURCE_BASE,
        "",
        "| File | Directory entry | Size | Palette | Notes | Offset |",
        "|---|---|---:|---|---|---:|",
    ]
    for asset in assets:
        lines.append(
            "| [%s](graphics/%s) | %s | %dx%d | %s | %s | 0x%08X |"
            % (
                asset.filename, asset.filename.replace(" ", "%20"),
                asset.source_name, asset.width, asset.height,
                "embedded 6-bit VGA" if asset.source_name.upper().endswith(".SPR")
                else "fixed black/white",
                asset.note, asset.source_offset,
            )
        )
    lines.append("")
    (out_dir / "media.md").write_text("\n".join(lines), encoding="utf-8")
    print("wrote %s" % (out_dir / "media.md"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
