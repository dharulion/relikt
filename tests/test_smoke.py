"""Small stdlib smoke tests for Relikt.

Run with: python -m unittest discover -s tests
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from eos_blocks import MAX_BLOCKS, STUB, find_blocks, parse_header  # noqa: E402


class SmokeTests(unittest.TestCase):
    def test_python_sources_parse(self):
        files = [ROOT / "relikt.py", *sorted((ROOT / "tools").rglob("*.py"))]
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path):
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def test_truncated_block_header_is_safe(self):
        # STUB + magic only: not enough bytes for the 8-byte DIET header.
        short = STUB + b"EOS"
        self.assertIsNone(parse_header(short, 0))
        self.assertEqual(find_blocks(short), [])
        # STUB + magic + 7 of the 8 header bytes.
        self.assertIsNone(parse_header(STUB + b"EOS" + b"\x00" * 7, 0))
        self.assertEqual(find_blocks(STUB + b"EOS" + b"\x00" * 7), [])

    def test_block_limit(self):
        data = (STUB + b"EOS" + b"\x00" * 8) * (MAX_BLOCKS + 1)
        with self.assertRaises(ValueError):
            find_blocks(data)

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROOT / "relikt.py"), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def test_version_and_list(self):
        for args in (("version",), ("list",)):
            with self.subTest(args=args):
                proc = self._run_cli(*args)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_dragon4_mazovia_roundtrip(self):
        from dragon4.extract import decode_mazovia, encode_mazovia

        text = "Zażółć gęślą jaźń"
        self.assertEqual(decode_mazovia(encode_mazovia(text)), text)

    def test_dragon4_reflow_strips_display_indent(self):
        from dragon4.extract import reflow_body

        self.assertEqual(reflow_body("  Hi!"), "Hi!")
        self.assertEqual(
            reflow_body("  1. Hermol / Nitrophusion"),
            "  1. Hermol / Nitrophusion",
        )

    def test_dragon4_reflow_joins_justified_prose(self):
        from dragon4.extract import reflow_body

        raw = "\n".join([
            "  Hia. From the  beginning,  or  even",
            "earlier  (for  me,  coz  I'm  new  in",
            "scene)  on  the   scene   there   are",
            "polemics about  length  of  articles.",
            "One doesn't like short  articles,  he",
            "",
            "-Starless/Fizz",
        ])
        expected = (
            "Hia. From the beginning, or even earlier (for me, coz I'm new "
            "in scene) on the scene there are polemics about length of "
            "articles. One doesn't like short articles, he"
            "\n\n-Starless/Fizz"
        )
        self.assertEqual(reflow_body(raw), expected)

    def test_dragon4_reflow_keeps_layout_and_poetry(self):
        from dragon4.extract import reflow_body

        art = "           !---------------------Ac!D--!"
        poem = "\n".join([
            "Once upon a midnight dreadry, while I pondered, weak and weary,",
            "Over many a quaint and curious volume of forgotten lore,",
            '"Though thy crest be shorn and shaven thou," I said, '
            '"art  sure no craven,',
            "Ghastly, grim, and ancient raven, wandering from the nightly shore.",
        ])
        self.assertEqual(reflow_body(poem), poem)

        raw = "\n".join([
            art,
            "",
            "  Hia. From the  beginning,  or  even",
            "earlier  (for  me,  coz  I'm  new  in",
            "scene)  on  the   scene   there   are",
            "polemics about  length  of  articles.",
            "One doesn't like short  articles,  he",
        ])
        result = reflow_body(raw)
        self.assertTrue(result.startswith(art + "\n\n"))
        self.assertIn("Hia. From the beginning, or even earlier", result)
        self.assertNotIn("\nearlier  (for", result)

    def test_dragon4_sprite_layout(self):
        from dragon4.extract_media import (
            expand_palette,
            parse_sprite,
            scale_vga,
        )

        palette = bytearray(768)
        palette[3:6] = b"\x3f\x3f\x3f"
        payload = bytes([2, 0, 2, 0]) + bytes(palette) + bytes([0, 1, 1, 0])
        info = parse_sprite(payload)
        self.assertEqual((info.width, info.height), (2, 2))
        self.assertEqual(info.pixels, b"\x00\x01\x01\x00")
        self.assertEqual(scale_vga(0), 0)
        self.assertEqual(scale_vga(63), 255)
        self.assertEqual(
            expand_palette(b"\x00\x01", bytes(palette)),
            b"\x00\x00\x00\xff\xff\xff",
        )
        with self.assertRaises(ValueError):
            parse_sprite(payload[:-1])

    def test_dragon4_font_atlas(self):
        from dragon4.extract_media import render_font_atlas

        font = bytearray(256 * 8)
        font[2 * 8:3 * 8] = bytes([
            0x80, 0x40, 0x20, 0x10, 0x08, 0x04, 0x02, 0x01,
        ])
        atlas = render_font_atlas(bytes(font), 8)
        self.assertEqual((atlas.width, atlas.height), (128, 128))
        self.assertEqual(len(atlas.pixels), 128 * 128)
        self.assertEqual(atlas.pixels[0], 0)
        self.assertEqual(atlas.pixels[16], 1)  # glyph 2, row 0, bit 0
        self.assertEqual(atlas.pixels[128 + 17], 1)  # glyph 2, row 1, bit 1

    def test_write_rgb_png(self):
        import struct

        from dragon4.extract_media import font_palette, write_rgb_png

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pixel.png"
            write_rgb_png(path, 1, 1, b"\x01", font_palette())
            raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        ihdr = struct.unpack(">IIBBBBB", raw[16:29])
        self.assertEqual(ihdr, (1, 1, 8, 2, 0, 0, 0))  # 24-bit truecolor
        self.assertIn(b"IDAT", raw)
        self.assertNotIn(b"PLTE", raw)

    @unittest.skipUnless(
        (ROOT / "data" / "dragon5" / "DRAGON.EXE").is_file(),
        "source binary not present",
    )
    def test_verify_and_status(self):
        proc = self._run_cli("verify", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["summary"]["passed"])

        proc = self._run_cli("status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["complete"])

    @unittest.skipUnless(
        (ROOT / "data" / "dragon4" / "DRAGON#4.EXE").is_file(),
        "source binary not present",
    )
    def test_dragon4_article_boundaries(self):
        from dragon4.extract import build_articles

        data = (ROOT / "data/dragon4/DRAGON#4.EXE").read_bytes()
        articles = build_articles(data)
        by_title = {}
        for article in articles:
            by_title.setdefault(article.title, []).append(article.body)

        self.assertTrue(by_title["Contact us..."][0].rstrip().endswith(
            "We are looking for new co-editors..."))
        self.assertNotIn("The disintegration", by_title["Contact us..."][0])

        self.assertTrue(by_title["A look on (Polish) scene."][0].rstrip().endswith(
            "-Katchor/iTv^Aion"))
        self.assertNotIn("Appeal", by_title["A look on (Polish) scene."][0])

        hope = by_title["Hope & Heroin"][0]
        self.assertTrue(hope.rstrip().endswith("Cousman/Platoon"))
        self.assertNotIn("Parties - what makes me mad?", hope)

        bluzgi = by_title["bluzgi i magi xxx..."][0]
        self.assertTrue(bluzgi.rstrip().endswith("szaTin/anakata"))
        self.assertIn("Dragonie#3", bluzgi)

        # These articles live in the smaller metadata clusters.  Missing
        # those clusters made one output contain several whole articles.
        kompleks = by_title["Kompleks Amigi"][0]
        self.assertTrue(kompleks.rstrip().endswith("- mała niespodzianka! :) ]"))
        self.assertNotIn("Kompresja metodą Huffmana.", kompleks)
        self.assertIn("Kompresja metodą Huffmana.", by_title)
        huffman = by_title["Kompresja metodą Huffmana."][0]
        self.assertNotIn("Szybkie kopiowanie danych.", huffman)

        mak3 = by_title["MAK3 - recenzja"][0]
        self.assertNotIn("Mały wzmacniacz", mak3)
        self.assertIn("Mały wzmacniacz", by_title)

        sprostowanie = by_title["Sprostowanie do Skywalkera"][0]
        self.assertNotIn("Stała delta", sprostowanie)
        self.assertIn("Stała delta", by_title)

    @unittest.skipUnless(
        (ROOT / "data" / "dragon4" / "DRAGON#4.EXE").is_file(),
        "source binary not present",
    )
    def test_dragon4_categories(self):
        from dragon4.extract import build_sections

        data = (ROOT / "data/dragon4/DRAGON#4.EXE").read_bytes()
        sections = build_sections(data)
        counts = {section.name: len(section.articles) for section in sections}
        by_name = {section.name: section for section in sections}

        self.assertEqual(len(sections), 7)
        self.assertEqual(sum(counts.values()), 276)
        self.assertEqual(counts, {
            "Scena": 152,
            "Kącik kodera": 30,
            "Kącik grafika": 8,
            "Hard & Soft": 28,
            "W magicznym kregu": 26,
            "Różności": 24,
            "Twórczość": 8,
        })
        self.assertNotIn("English Corner", by_name)

        scena = by_name["Scena"]
        subsections = {
            label: sum(a.subsection == label for a in scena.articles)
            for label in ("English Corner", "Polish Corner", "Charts")
        }
        self.assertEqual(subsections, {
            "English Corner": 32,
            "Polish Corner": 100,
            "Charts": 20,
        })
        self.assertTrue(any(a.title == "THE RAVEN"
                            for a in scena.articles))

        rpg = by_name["W magicznym kregu"]
        rpg_subsections = {
            label: sum(a.subsection == label for a in rpg.articles)
            for label in {
                "Wstępniak", "Almanach", "Lexykon", "Opowiadania",
                "Polemika", "Recenzja", "Scenariusze", "Systemy",
            }
        }
        self.assertEqual(rpg_subsections, {
            "Wstępniak": 1,
            "Almanach": 4,
            "Lexykon": 1,
            "Opowiadania": 9,
            "Polemika": 2,
            "Recenzja": 1,
            "Scenariusze": 3,
            "Systemy": 5,
        })

        all_articles = [a for s in sections for a in s.articles]
        clipping = next(a for a in all_articles
                        if a.title == "3d clipping nieco inaczej")
        self.assertIn(clipping, by_name["Kącik kodera"].articles)
        self.assertEqual(clipping.source_name, "3D_CLIP.ART")

        hardsoft_titles = {a.title for a in by_name["Hard & Soft"].articles}
        self.assertIn("Ankieta", hardsoft_titles)
        self.assertIn("A ja lubie Windows95", hardsoft_titles)

    @unittest.skipUnless(
        (ROOT / "data" / "dragon4" / "DRAGON#4.EXE").is_file(),
        "source binary not present",
    )
    def test_dragon4_graphics_assets(self):
        from dragon4.extract_media import image_assets

        data = (ROOT / "data/dragon4/DRAGON#4.EXE").read_bytes()
        assets = image_assets(data)
        self.assertEqual(len(assets), 59)
        by_name = {asset.filename: asset for asset in assets}
        self.assertEqual(
            (by_name["BALL.png"].width, by_name["BALL.png"].height), (12, 12))
        self.assertEqual(
            (by_name["BACKG.png"].width, by_name["BACKG.png"].height),
            (640, 320),
        )
        self.assertEqual(
            (by_name["GOTHIC_F16.png"].width,
             by_name["GOTHIC_F16.png"].height), (128, 256))
        self.assertEqual(
            (by_name["HIDDEN_F08.png"].width,
             by_name["HIDDEN_F08.png"].height), (128, 128))
        for asset in assets:
            self.assertEqual(len(asset.pixels), asset.width * asset.height)
            self.assertEqual(len(asset.palette), 768)

    @unittest.skipUnless(
        (ROOT / "data" / "dragon4" / "DRAGON#4.EXE").is_file(),
        "source binary not present",
    )
    def test_dragon4_verify(self):
        for args in (
            ("-e", "dragon4", "verify", "--json"),
            ("verify", "-e", "dragon4", "--json"),
        ):
            with self.subTest(args=args):
                proc = self._run_cli(*args)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                report = json.loads(proc.stdout)
                self.assertTrue(report["summary"]["passed"])
                self.assertEqual(report["edition"], "dragon4")
                self.assertEqual(report["summary"]["graphics"], 59)


if __name__ == "__main__":
    unittest.main()
