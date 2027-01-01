#!/usr/bin/env python3
"""The narrow cards a README offers to phones: readable text, nothing cut or overlapping."""
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.test_popularity import popularity
from tests.test_svg_accessibility import impact, render, responsiveness, stars

C = render.THEMES["tokyonight"]
NOW = datetime(2026, 10, 13, tzinfo=timezone.utc)
LONG = "some-organisation/with-a-rather-long-repository-name"


def narrow_cards():
    user = {"name": "W" * 60, "login": "o" * 39, "followers": {"totalCount": 12_345}}
    rows = [impact.ImpactRow(score=1.0, base=1.0, share=45.24, ours=12_345, total=987_654, repo=LONG)] * 5
    scored = [responsiveness.Scored(score=10.0, n=12_345, hours=hours, repo=LONG) for hours in (.01, .98, 12.34, 4321.0)]
    history = {"total": 41_234, "starred_at": ["2026-09-04T00:00:00Z"] * 3, "nameWithOwner": LONG}
    yield "stats", render.render_stats(C, user, 12_345, 12_345, 12_345, 123_456, narrow=True)
    yield "streak", render.render_streak(C, 12_345, 12_345, 123_456, narrow=True)
    yield "external", render.render_external(C, *[12_345] * 6, narrow=True)
    yield "external, empty", render.render_external(C, *[0] * 6, narrow=True)
    yield "languages", render.render_languages(C, [("Jupyter Notebook", 1, 20.0, "#3572A5")] * 5, narrow=True)
    yield "languages, empty", render.render_languages(C, [], narrow=True)
    yield "impact", impact.render_impact(C, rows, rows, [], narrow=True)
    yield "responsiveness", responsiveness.render_responsiveness(C, scored, narrow=True)
    yield "popularity", popularity.render_popularity(C, {"login": "o"}, [(LONG, 9, 12_345, 12_345, 12_345, 123_456)], narrow=True)
    with mock.patch.object(stars, "MAX_STARS", 3):
        yield "stars", stars.render_stars(C, LONG, history, NOW, narrow=True)
    yield "stars, unlisted", stars.render_stars(C, LONG, {"total": 5, "starred_at": []}, NOW, narrow=True)


def text_boxes(svg):
    """(baseline, left, right, size) of each text, at the 0.6 em advance of the card's monospace font."""
    for parent in ET.fromstring(svg).iter():
        for text in parent.findall("{*}text"):
            size = float(text.get("font-size") or parent.get("font-size") or 0)
            x, width = float(text.get("x", 0)), len(" ".join((text.text or "").split())) * size * .6
            left = x - width * {"end": 1, "middle": .5}.get(text.get("text-anchor", ""), 0)
            yield float(text.get("y", 0)), left, left + width, size


class NarrowCards(unittest.TestCase):
    def test_text_is_large_enough_and_neither_cut_nor_overlapping(self):
        for name, svg in narrow_cards():
            stamped = render.stamp_cache_notice(C, svg, "2026-12-31T22:17:04+00:00")
            with self.subTest(card=name):
                self.assertEqual(ET.fromstring(stamped).get("width"), "340")
                boxes = sorted(text_boxes(stamped))
                self.assertGreaterEqual(min(size for *_, size in boxes), 12)
                self.assertGreaterEqual(min(left for _, left, _, _ in boxes), 7)
                self.assertLessEqual(max(right for _, _, right, _ in boxes), 333)
                for (y, _, right, _), (next_y, left, _, size) in zip(boxes, boxes[1:]):
                    if y == next_y:
                        self.assertGreater(left, right)
                    else:
                        self.assertGreaterEqual(next_y - y, min(size, 14))

    def test_each_card_is_written_in_both_widths(self):
        with tempfile.TemporaryDirectory() as directory:
            svgs = render.common.both_widths("streak", lambda narrow: render.render_streak(C, 1, 2, 3, narrow=narrow))
            render.common.write_cards(C, directory, svgs, "then")
            for name, width in (("streak.svg", "420"), ("streak-narrow.svg", "340")):
                svg = (Path(directory) / name).read_text(encoding="utf-8")
                self.assertEqual(ET.fromstring(svg).get("width"), width)
                self.assertIn("cached data from then", svg)

    def test_a_repository_named_like_a_narrow_card_is_refused(self):
        argv = ["render-stars.py", "--repos", "o/r,o/r-narrow", "--token", "t"]
        with mock.patch("sys.argv", argv), mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            stars.parse_args()


if __name__ == "__main__":
    unittest.main()
