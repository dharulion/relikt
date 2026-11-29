#!/usr/bin/env python3
"""Extract the articles stored in DRAGON #4's DRAGON#4.EXE.

Issue #4 predates the DIET/EOS container used by DRAGON #5.  It is a plain
Linear Executable (LE) with a custom resource directory.  Article metadata is
split across several clusters and points at plaintext headers elsewhere in
the file:

    filename\0, page, line_count, title\0..., author\0...

The line-count field is a little-endian 16-bit value.  It describes the
*preceding* article in the magazine's own table, so it is useful as a cross
check but cannot be used as the body length of the article named in the same
record.  Bodies are cut at the next real plaintext header, with a NUL/long
line stop for embedded binary resources.  Text is Mazovia encoded; after
decoding it is written as UTF-8.  Prose that the magazine justified into
fixed 37/77-column blocks is reflowed into single lines; layout-sensitive
art, tables, code and poetry are kept verbatim.

The metadata records are anchored on the original ``.ART`` filename: the
title and author are stored *before* that filename, while the page and line
count are stored after it.  Pairing a filename with the following text fields
shifts every title by one article, so the parser deliberately reads backwards
from each filename anchor.

Metadata offsets also identify the magazine's seven reading categories.  They
are emitted as separate section directories.  English Corner is a subsection
of Scena (not a top-level category), and Twórczość is restored as its own
section.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import Counter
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

CRLF = b"\r\n"
# Article metadata records are spread over four small clusters.  The much
# larger .ART directory near 0x4DDDxx stores resource offsets and sizes, not
# article titles, so it is deliberately excluded here.
META_RANGES = (
    (0x039900, 0x0399A0),
    (0x03F100, 0x040000),
    (0x072200, 0x072E00),
    (0x122000, 0x128700),
)
ART_NAME_RE = re.compile(rb"[A-Z0-9_!&'-]+\.ART\x00")

MAZOVIA_OVERRIDES = {
    0x86: "ą", 0x8D: "ć", 0x8F: "Ą", 0x90: "Ę", 0x91: "ę",
    0x92: "ł", 0x95: "Ć", 0x98: "Ś", 0x9C: "Ł", 0x9E: "ś",
    0xA0: "Ź", 0xA1: "Ż", 0xA2: "ó", 0xA3: "Ó", 0xA4: "ń",
    0xA5: "Ń", 0xA6: "ź", 0xA7: "ż",
}
_MAZ_TABLE = [bytes([i]).decode("cp437") for i in range(256)]
for _code, _char in MAZOVIA_OVERRIDES.items():
    _MAZ_TABLE[_code] = _char
_MAZ_REVERSE = {char: code for code, char in MAZOVIA_OVERRIDES.items()}


@dataclass
class Article:
    number: int
    title: str
    author: str
    source_name: str
    page: int
    line_count: int
    offset: int
    body: str
    metadata_offset: int = 0
    subsection: str = ""
    output_rel: str = ""


@dataclass
class Section:
    key: str
    name: str
    articles: list[Article]


# The magazine's menu is stored as seven (title, .LST) pairs near 0x38FD2:
# Scena, Kącik kodera, Kącik grafika, Hard & Soft, W magicznym kregu,
# Różności and Twórczość.  Article metadata is grouped in the same order, so
# the metadata offset is the reliable category key.  English Corner and
# Polish Corner are subsections of Scena, and Charts follows the Polish part.
CATEGORIES: tuple[tuple[str, str, tuple[tuple[int, int], ...]], ...] = (
    ("scena", "Scena", ((0x039000, 0x03A000), (0x1247A2, 0x128226))),
    ("code", "Kącik kodera", ((0x03F100, 0x03FC93),)),
    ("gfx", "Kącik grafika", ((0x03FC93, 0x040000),)),
    ("hardsoft", "Hard & Soft", ((0x072200, 0x072E00),)),
    ("rpg", "W magicznym kregu", ((0x122D1E, 0x123680),)),
    ("rozne", "Różności", ((0x122000, 0x122D1E),)),
    ("tworczosc", "Twórczość", ((0x128226, 0x128700),)),
)

# Metadata offsets of the subsection marker records inside Scena.
ENGLISH_START = 0x1247A2
POLISH_START = 0x125462
CHARTS_START = 0x127AA2
TWORCZOSC_START = 0x128226

# These records are section/subsection markers, not articles with bodies.
SECTION_LABELS = frozenset({
    "ENGLISH CORNER",
    "POLISH CORNER",
    "CHARTS",
})

# A long run of this punctuation is used as separator noise before some
# plaintext headers.  It must not make an interior match look like a header.
HEADER_FILLER = b"\x00\x09\x20#$%&*+-=~"
RESOURCE_SUFFIXES = (".SPR", ".F08", ".ART", ".LST", ".XM", ".EXE")

RPG_SUBSECTIONS: tuple[tuple[str, str], ...] = (
    ("Opowiadanie", "Opowiadania"),
    ("Opowiadani", "Opowiadania"),
    ("System", "Systemy"),
    ("Almanach", "Almanach"),
    ("Scenariusz", "Scenariusze"),
    ("Polemika", "Polemika"),
    ("Lexykon", "Lexykon"),
    ("Recenzja", "Recenzja"),
)


def decode_mazovia(data: bytes) -> str:
    return "".join(_MAZ_TABLE[byte] for byte in data)


def encode_mazovia(text: str) -> bytes:
    out = bytearray()
    for char in text:
        if char in _MAZ_REVERSE:
            out.append(_MAZ_REVERSE[char])
        else:
            out.extend(char.encode("cp437"))
    return bytes(out)


def first_printable_run(raw: bytes) -> tuple[str, int]:
    """Return the first NUL/control-terminated printable run and its end."""
    start = -1
    for index, byte in enumerate(raw):
        if byte < 0x20:
            if start >= 0:
                return decode_mazovia(raw[start:index]).strip(), index
            continue
        if start < 0:
            start = index
    if start >= 0:
        return decode_mazovia(raw[start:]).strip(), len(raw)
    return "", 0


def _printable_runs(data: bytes, start: int, end: int) -> list[str]:
    """Return NUL/control-terminated printable runs in ``data[start:end]``."""
    runs: list[str] = []
    pos = start
    while pos < end:
        if data[pos] < 0x20:
            pos += 1
            continue
        stop = pos
        while stop < end and data[stop] >= 0x20:
            stop += 1
        text = decode_mazovia(data[pos:stop]).strip()
        if text:
            runs.append(text)
        pos = stop
    return runs


def _plausible_title(text: str) -> bool:
    # Titles can be punctuation-only ("-?-"); plaintext header matching is
    # the final arbiter, so this check only rejects obvious resource names.
    return 2 <= len(text) <= 80 and not text.upper().endswith(RESOURCE_SUFFIXES)


def _plausible_author(text: str) -> bool:
    # Placeholder authors such as "???" and "!!!" are genuine in this issue.
    return 1 <= len(text) <= 60


def _preceding_title_author(data: bytes, start: int, end: int) -> tuple[str, str]:
    """Read the title/author stored immediately before a filename anchor.

    Most records use ``title, author``.  Tables and chart entries often omit
    the author, leaving only a title (sometimes after a section label).  Try
    both readings and keep the one that matches a real plaintext header.
    """
    runs = _printable_runs(data, start, end)
    candidates: list[tuple[str, str]] = []
    if len(runs) >= 2 and _plausible_title(runs[-2]) and _plausible_author(runs[-1]):
        candidates.append((runs[-2], runs[-1]))
    if runs and _plausible_title(runs[-1]):
        candidates.append((runs[-1], ""))
    for title, author in candidates:
        if header_candidates(data, title, author):
            return title, author
    return "", ""


def _following_title_author(data: bytes, offset: int, end: int) -> tuple[str, str]:
    """Fallback for resource clusters whose preceding fields are not an article."""
    raw = data[offset:offset + 0x60]
    title, run_end = first_printable_run(raw[0x19:0x3B])
    inline = raw[0x19 + run_end:0x19 + run_end + 2] == CRLF
    author = ""
    if inline:
        author_start = offset + 0x19 + run_end + 2
        author_end = data.find(CRLF, author_start, end)
        if author_end < 0:
            author_end = end
        author = decode_mazovia(data[author_start:author_end]).strip()
    else:
        pos = offset + 0x19 + run_end + 1
        while pos < end:
            chunk = data[pos:min(pos + 48, end)]
            if chunk and chunk[0] >= 0x20:
                stop = chunk.find(b"\x00")
                if stop < 0:
                    stop = len(chunk)
                candidate = decode_mazovia(chunk[:stop]).strip()
                if len(candidate) >= 2:
                    author = candidate
                pos += max(stop, 1)
            else:
                pos += 1
    return title, author


def metadata_records(data: bytes) -> list[dict]:
    """Parse the article metadata records in the LE image.

    Every ``.ART`` filename anchor belongs to the title/author fields that
    precede it.  Reading the fields after the filename would shift every
    title by one record and lose the first/last article of each cluster.
    """
    records: list[dict] = []
    for meta_lo, meta_hi in META_RANGES:
        hits = [meta_lo + match.start()
                for match in ART_NAME_RE.finditer(data[meta_lo:meta_hi])]
        for index, offset in enumerate(hits):
            end = min(hits[index + 1] if index + 1 < len(hits) else meta_hi,
                      offset + 0x60)
            raw = data[offset:offset + 0x60]
            name = raw[:16].split(b"\x00", 1)[0].decode("ascii", "replace")
            start = hits[index - 1] + 0x19 if index else meta_lo
            title, author = _preceding_title_author(data, start, offset)
            if not title:
                # The first cluster stores sprite names before QP_REAL1.ART,
                # so its article fields really do follow the filename.
                title, author = _following_title_author(data, offset, end)
            records.append({
                "name": name,
                "page": raw[0x11],
                "line_count": int.from_bytes(raw[0x15:0x17], "little"),
                "title": title,
                "author": author,
                "offset": offset,
            })
    return records


def at_plaintext_line_start(data: bytes, pos: int) -> bool:
    """Return True when pos starts a text line, allowing filler bytes."""
    if pos == 0:
        return True
    # Some headers are preceded by a long line of punctuation noise instead
    # of a CRLF (for example "A ja lubie Windows95" in Hard & Soft).
    index = pos - 1
    noise = 0
    while index >= 0 and data[index] in HEADER_FILLER:
        noise += 1
        index -= 1
    if noise >= 12:
        return True
    index = pos - 1
    while index >= 0 and data[index] in (0x09, 0x20):
        index -= 1
    filler = 0
    while index >= 0 and data[index] in (0x00, 0xA6):
        filler += 1
        index -= 1
    if filler >= 3 or index < 0:
        return True
    return index >= 1 and data[index - 1:index + 1] == CRLF


def header_candidates(data: bytes, title: str, author: str) -> list[int]:
    """Find every plausible plaintext header matching a metadata record.

    Several titles occur twice (English and Polish versions, or two parts of
    one article), so returning only the first hit silently drops articles and
    misassigns their metadata.  The line-start check also rejects substrings
    such as ``CHARTS`` inside ``CHARTSMAGOM``.
    """
    if not title:
        return []
    prefix = encode_mazovia(title)
    author_prefix = encode_mazovia(author) if author else b""
    hits: list[int] = []
    pos = 0
    while True:
        hit = data.find(prefix, pos)
        if hit < 0:
            return hits
        pos = hit + 1
        if not at_plaintext_line_start(data, hit):
            continue
        title_end = data.find(CRLF, hit)
        if title_end < 0 or title_end - hit > 160:
            continue
        if author_prefix:
            author_end = data.find(CRLF, title_end + 2)
            if author_end < 0:
                continue
            line = data[title_end + 2:author_end].strip()
            if not (line == author_prefix or line.startswith(author_prefix)):
                continue
        hits.append(hit)


def locate_header(data: bytes, title: str, author: str) -> int | None:
    """Return the first plaintext header matching a metadata record."""
    hits = header_candidates(data, title, author)
    return hits[0] if hits else None


def parse_plaintext_header(data: bytes, offset: int) -> tuple[str, str, int]:
    """Decode the title/author lines and return the body start offset."""
    title_end = data.find(CRLF, offset)
    if title_end < 0 or title_end - offset > 200:
        raise ValueError("bad plaintext title line at 0x%08X" % offset)
    author_end = data.find(CRLF, title_end + 2)
    if author_end < 0 or author_end - title_end > 200:
        raise ValueError("bad plaintext author line at 0x%08X" % offset)
    title = decode_mazovia(data[offset:title_end]).strip()
    author = decode_mazovia(data[title_end + 2:author_end]).strip()
    return title, author, author_end + 2


def scan_text_end(data: bytes, start: int, limit: int) -> int:
    """Scan CRLF lines until the next header or binary padding."""
    cur = start
    while cur < limit:
        end = data.find(CRLF, cur, limit)
        if end < 0:
            return cur
        line = data[cur:end]
        if len(line) > 240 or b"\x00" in line:
            return cur
        cur = end + 2
    return cur


def clean_body(raw: bytes) -> str:
    text = decode_mazovia(raw)
    text = "".join(
        char if char in "\n\t" or ord(char) >= 0x20 else ""
        for char in text
    )
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return reflow_body("\n".join(lines))


# The magazine typeset prose in fixed columns: about 37 characters in the
# two-column articles and about 77 characters in the full-width ones.  Lines
# ending at those widths are soft wraps, not intentional line breaks.
WRAP_BANDS: tuple[tuple[str, int, int], ...] = (
    ("narrow", 34, 38),
    ("wide", 72, 78),
)
# Activation uses the exact column widths: an isolated long line is usually
# poetry or a caption, so an article must contain several true full-width
# lines before those wider bands are treated as soft wraps.
ACTIVE_BANDS: tuple[tuple[str, int, int], ...] = (
    ("narrow", 35, 38),
    ("wide", 75, 78),
)
MIN_WRAP_LINES = 5

BOX_DRAWING = frozenset(
    "─┌┐└┘├┤┬┴┼═╔╗╚╝╠╣╦╩╬║│░▒▓■≡"
)
SEPARATOR_RE = re.compile(r"([=_\-~*#+.≡■░▒▓])\1{3,}")
LIST_RE = re.compile(r"^\s*(?:\d{1,3}[.)]|[*+-])\s")
CODE_RE = re.compile(
    r"^\s*(?:;|@\w+:|(?:mov|xor|out|in|inc|dec|cmp|test|add|sub|and|or|"
    r"loop|call|ret|push|pop|db|dw|dd|equ|proc|endp|jmp|j\w{1,3}|int)\b"
    r".*(?:\b(?:ax|bx|cx|dx|si|di|bp|sp|al|ah|bl|bh|cl|ch|dl|dh)\b|;"
    r"|\b[0-9a-f]{1,4}h\b))",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"^\s*[\w.+-]+@[\w.-]+\.\w+")
URL_RE = re.compile(r"^\s*(?:https?://|www\.)", re.IGNORECASE)


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_layout_line(line: str) -> bool:
    """Return True for art, tables, code, headings and other fixed lines."""
    stripped = line.strip()
    if not stripped:
        return True
    if _leading_spaces(line) >= 8:
        return True
    if any(char in stripped for char in BOX_DRAWING):
        return True
    if SEPARATOR_RE.search(stripped):
        return True
    if (LIST_RE.match(line) or CODE_RE.match(line)
            or EMAIL_RE.match(line) or URL_RE.match(line)):
        return True
    letters = sum(char.isalpha() for char in stripped)
    if letters < 3 or letters * 3 < len(stripped):
        return True
    if stripped.isupper() and len(stripped) <= 60:
        return True
    return False


def _width_class(line: str) -> str | None:
    """Return the magazine column width this line appears to be cut at."""
    if _is_layout_line(line) or _leading_spaces(line) >= 8:
        return None
    for name, low, high in WRAP_BANDS:
        if low <= len(line) <= high:
            return name
    return None


def _reflow_run(lines: list[str], active: dict[str, bool]) -> list[str]:
    """Join one run of prose lines when it contains real soft wraps."""
    classes = [_width_class(line) for line in lines]
    wrapped = [
        index for index, name in enumerate(classes)
        if name is not None and active.get(name, False)
    ]
    if not wrapped:
        return lines
    if len(wrapped) < 2:
        # A single column-width line followed by short prose is still a
        # paragraph when it is indented or visibly justified.  Articles with
        # only isolated long lines (poems, captions) never get here because
        # their column mode is not active.
        index = wrapped[0]
        indented = 1 <= _leading_spaces(lines[index]) <= 7
        justified = bool(re.search(r" {2,}", lines[index].strip()))
        if len(lines) < 2 or not (indented or justified):
            return lines

    start = wrapped[0]
    if start > 0 and 1 <= _leading_spaces(lines[start - 1]) <= 7:
        start -= 1
    end = wrapped[-1] + 1
    column = classes[wrapped[0]]
    while end < len(lines):
        if classes[end] is not None and classes[end] != column:
            break
        end += 1

    text = re.sub(
        r"\s+", " ",
        " ".join(line.strip() for line in lines[start:end] if line.strip()),
    ).strip()
    if not text:
        return lines
    return lines[:start] + [text] + lines[end:]


def _reflow_segment(lines: list[str], active: dict[str, bool]) -> list[str]:
    """Reflow prose around layout lines inside one blank-line paragraph."""
    result: list[str] = []
    run: list[str] = []
    for line in lines:
        if _is_layout_line(line):
            if run:
                result.extend(_reflow_run(run, active))
                run = []
            result.append(line)
        else:
            run.append(line)
    if run:
        result.extend(_reflow_run(run, active))
    return result


def _has_display_indent(line: str) -> bool:
    """Return True for the magazine's two-space prose paragraph indent."""
    if not line.startswith("  ") or line.startswith("   "):
        return False
    stripped = line.strip()
    if not stripped:
        return False
    if any(char in stripped for char in BOX_DRAWING):
        return False
    if SEPARATOR_RE.search(stripped):
        return False
    if LIST_RE.match(line) or CODE_RE.match(line):
        return False
    if EMAIL_RE.match(line) or URL_RE.match(line):
        return False
    if stripped.isupper() and len(stripped) <= 60:
        return False
    letters = sum(char.isalpha() for char in stripped)
    return letters > 0 and letters * 3 >= len(stripped)


def _strip_display_indent(body: str) -> str:
    """Drop the magazine's two-space paragraph indent from prose lines."""
    lines = []
    for line in body.split("\n"):
        lines.append(line[2:] if _has_display_indent(line) else line)
    return "\n".join(lines)


def reflow_body(body: str) -> str:
    """Remove the magazine's display-only line wrapping from a body.

    Only prose that was obviously justified into a fixed column is joined.
    Blank lines, artwork, tables, code listings and poetry keep their original
    line breaks so the export remains readable and layout-sensitive content is
    not destroyed.
    """
    body = _strip_display_indent(body)
    lines = body.split("\n")
    widths: Counter[str] = Counter()
    for line in lines:
        if _is_layout_line(line) or _leading_spaces(line) >= 8:
            continue
        for name, low, high in ACTIVE_BANDS:
            if low <= len(line) <= high:
                widths[name] += 1
                break
    active = {
        name: widths[name] >= MIN_WRAP_LINES
        for name, _low, _high in ACTIVE_BANDS
    }
    if not any(active.values()):
        return body

    result: list[str] = []
    index = 0
    while index < len(lines):
        if not lines[index].strip():
            result.append("")
            index += 1
            continue
        end = index
        while end < len(lines) and lines[end].strip():
            end += 1
        result.extend(_reflow_segment(lines[index:end], active))
        index = end
    return "\n".join(result)


def build_articles(data: bytes) -> list[Article]:
    """Locate and decode every recoverable article.

    Metadata records are assigned to distinct plaintext headers in file order.
    A body ends where the next real header starts, or earlier at binary
    padding.  This avoids both truncation and accidentally appending the next
    article when a metadata line count belongs to a neighbouring record.
    """
    records = metadata_records(data)
    candidates = [
        header_candidates(data, record["title"], record["author"])
        for record in records
    ]
    all_headers = sorted({offset for hits in candidates for offset in hits})

    used: set[int] = set()
    items: list[tuple[int, dict, str, str, int]] = []
    for record, hits in zip(records, candidates):
        if record["title"].strip().upper() in SECTION_LABELS:
            continue
        offset = next((hit for hit in hits if hit not in used), None)
        if offset is None:
            continue
        used.add(offset)
        try:
            title, author, body_start = parse_plaintext_header(data, offset)
        except ValueError:
            continue
        items.append((offset, record, title, author, body_start))

    items.sort(key=lambda item: item[0])
    articles: list[Article] = []
    for offset, record, title, author, body_start in items:
        limit = next((hit for hit in all_headers if hit > offset), len(data))
        end = scan_text_end(data, body_start, limit)
        if end <= body_start:
            continue
        articles.append(Article(
            number=len(articles) + 1,
            title=title,
            author=author,
            source_name=record["name"],
            page=record["page"],
            line_count=record["line_count"],
            offset=offset,
            body=clean_body(data[body_start:end]),
            metadata_offset=record["offset"],
        ))
    return articles


def subsection_for(key: str, article: Article) -> str:
    """Return the magazine's own subsection label, where one is known."""
    if key == "scena":
        if ENGLISH_START <= article.metadata_offset < POLISH_START:
            return "English Corner"
        if POLISH_START <= article.metadata_offset < CHARTS_START:
            return "Polish Corner"
        if article.metadata_offset >= CHARTS_START:
            return "Charts"
        return ""
    if key == "rpg":
        # A few titles in this cluster lost their prefix in the plaintext
        # pool; the original article filename identifies their subsection.
        if article.source_name == "OPO_BIOP.ART":
            return "Opowiadania"
        if article.source_name == "SYS_BATZ.ART":
            return "Systemy"
        for prefix, label in RPG_SUBSECTIONS:
            if article.title.startswith(prefix):
                return label
        return "Wstępniak" if article.title == "Wstępniak" else "Różne"
    if key == "tworczosc":
        return "Twórczość"
    return ""


def build_sections(data: bytes) -> list[Section]:
    """Group recovered articles into the magazine's seven reading categories."""
    articles = build_articles(data)
    buckets: dict[str, list[Article]] = {key: [] for key, _name, _ranges in CATEGORIES}
    for article in articles:
        for key, _name, ranges in CATEGORIES:
            if any(lo <= article.metadata_offset < hi for lo, hi in ranges):
                article.subsection = subsection_for(key, article)
                buckets[key].append(article)
                break
        else:
            # Keep an unexpected record recoverable instead of silently losing
            # it; the broad Różności category is the magazine's catch-all.
            article.subsection = "Uncategorized"
            buckets["rozne"].append(article)
    return [
        Section(key=key, name=name, articles=buckets[key])
        for key, name, _ranges in CATEGORIES
    ]


def safe_name(text: str, fallback: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", text)
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    if not text:
        text = fallback
    if len(text) > 100:
        text = text[:100].rstrip(" .")
    return text


def write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def md_escape(text: str) -> str:
    return text.replace("|", "\\|")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract DRAGON #4 articles into out/<edition>/."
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
    sections = build_sections(data)
    articles = [article for section in sections for article in section.articles]
    if not articles:
        print("no plaintext articles found", file=sys.stderr)
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    source_label = edition.source_label or source.name
    for stale in sorted(out_dir.iterdir()):
        if stale.is_dir() and re.match(r"^\d\d - ", stale.name):
            for child in stale.glob("*.txt"):
                child.unlink()
            stale.rmdir()

    rows: list[list[str]] = []
    index_lines = [
        "# %s - extracted articles" % edition.title,
        "",
        "- Edition: `%s`" % edition.key,
        "- Source: `%s`" % relative_to_root(source),
        "- Sections: %d" % len(sections),
        "- Articles: %d" % len(articles),
        "- Text encoding: UTF-8 (source text decoded from Mazovia)",
        "- Extractor: `%s`" % relative_to_root(SCRIPT),
        "",
        "Issue #4 has no EOS text blocks. Article metadata records from all "
        "four clusters point to plaintext headers elsewhere in the "
        "executable. Bodies end at the next real header (or at binary "
        "padding); the 16-bit line count in the metadata is kept for reference "
        "because it describes a neighbouring record.",
        "",
        "Categories follow the magazine's own section list. English Corner "
        "is a subsection of Scena, alongside the Polish part and Charts. "
        "Opowiadania is a subsection of W magicznym kregu.",
        "",
        "A machine-readable list is available in [`manifest.tsv`](manifest.tsv).",
        "",
    ]

    for section_number, section in enumerate(sections, 1):
        section_dir = out_dir / ("%02d - %s" % (
            section_number, safe_name(section.name, section.key)))
        section_dir.mkdir(parents=True, exist_ok=True)
        index_lines.extend([
            "## %02d - %s (%d articles)" % (
                section_number, section.name, len(section.articles)),
            "",
            "| # | Title | Author | Subsection | Original file | "
            "Plaintext offset |",
            "|---:|---|---|---|---|---:|",
        ])
        for article in section.articles:
            stem = "%03d - %s" % (
                article.number,
                safe_name(article.title, article.source_name.rsplit(".", 1)[0]),
            )
            out_path = section_dir / (stem + ".txt")
            header = [
                "Title: %s" % article.title,
                "Author: %s" % (article.author or "(unknown)"),
                "Section: %s" % section.name,
            ]
            if article.subsection:
                header.append("Subsection: %s" % article.subsection)
            header.extend([
                "Source: %s, plaintext header at 0x%08X, original file %s, "
                "metadata page %d, metadata line count %d"
                % (source_label, article.offset, article.source_name,
                   article.page, article.line_count),
                "=" * 79,
                "",
            ])
            write_utf8(out_path, "\n".join(header) + article.body + "\n")
            article.output_rel = out_path.relative_to(out_dir).as_posix()
            rows.append([
                section.name,
                article.subsection,
                str(article.number),
                article.title,
                article.author,
                article.source_name,
                str(article.page),
                str(article.line_count),
                "0x%08X" % article.offset,
                article.output_rel,
            ])
            index_lines.append(
                "| %d | %s | %s | %s | %s | 0x%08X |"
                % (article.number, md_escape(article.title),
                   md_escape(article.author), md_escape(article.subsection),
                   article.source_name, article.offset)
            )
        index_lines.append("")

    with (out_dir / "manifest.tsv").open(
        "w", encoding="utf-8", newline="\n"
    ) as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow([
            "section", "subsection", "number", "title", "author",
            "source_file", "page", "line_count", "plaintext_offset", "output",
        ])
        writer.writerows(rows)

    write_utf8(out_dir / "index.md", "\n".join(index_lines).rstrip() + "\n")

    # This issue has no separate built-in help screen.  Keep a file with that
    # name so output layouts stay consistent across editions.
    help_text = (
        "DRAGON #4 has no extracted built-in help screen.\n"
        "Article metadata and plaintext offsets are listed in manifest.tsv.\n"
    )
    write_utf8(out_dir / "help.txt", help_text)

    print("extracted %d articles in %d categories into %s"
          % (len(articles), len(sections), out_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
