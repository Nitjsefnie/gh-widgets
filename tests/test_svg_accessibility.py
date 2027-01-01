#!/usr/bin/env python3
"""Accessibility metadata and summaries for all rendered SVG cards."""
import importlib.util
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path


def load_renderer(module_name, filename):
    path = Path(__file__).resolve().parents[1] / "src" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: cannot load {filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = load_renderer("accessible_render", "render.py")
impact = load_renderer("accessible_impact", "render-impact.py")
responsiveness = load_renderer(
    "accessible_responsiveness", "render-responsiveness.py")
stars = load_renderer("accessible_stars", "render-stars.py")


class CardAccessibility(unittest.TestCase):
    SVG_NS = "http://www.w3.org/2000/svg"

    def test_stars_card_has_accessible_summary(self):
        svg = stars.render_stars(stars.THEMES["tokyonight"], "owner/repo", {
            "total": 2, "starred_at": ["2026-09-04T00:00:00Z"] * 2,
        }, datetime(2026, 10, 13, tzinfo=timezone.utc))
        self.assert_accessible_card(
            svg, "stars", "Star history for owner/repo",
            "owner/repo: 2 current stars. Cumulative stars from "
            "2026-09-04 to 2026-10-13; current stargazers only. "
            "Users who un-starred are absent.")

    def test_empty_stars_card_describes_zero_stars(self):
        svg = stars.render_stars(stars.THEMES["tokyonight"], "owner/repo", {
            "total": 0, "starred_at": [],
        }, datetime(2026, 10, 13, tzinfo=timezone.utc))
        self.assert_accessible_card(
            svg, "stars", "Star history for owner/repo",
            "owner/repo: 0 current stars. Cumulative stars from "
            "2026-10-13 to 2026-10-13; current stargazers only. "
            "Users who un-starred are absent.")

    def assert_accessible_card(self, svg, card, title, desc):
        root = ET.fromstring(svg)
        children = list(root)

        self.assertEqual([child.tag for child in children[:3]], [
            f"{{{self.SVG_NS}}}title",
            f"{{{self.SVG_NS}}}desc",
            f"{{{self.SVG_NS}}}defs",
        ])
        self.assertEqual(root.attrib.get("role"), "img")
        self.assertEqual(root.attrib.get("aria-labelledby"),
                         f"{card}-title {card}-desc")
        self.assertEqual(children[0].attrib.get("id"), f"{card}-title")
        self.assertEqual(children[0].text, title)
        self.assertEqual(children[1].attrib.get("id"), f"{card}-desc")
        self.assertEqual(children[1].text, desc)

    def test_profile_cards_have_accessible_headlines(self):
        colors = render.THEMES["tokyonight"]
        user = {"name": "Octo", "login": "octo", "followers": {"totalCount": 12}, "repositories": {"totalCount": 4}}
        self.assert_accessible_card(
            render.render_stats(colors, user, 4, 5, 6, 1234),
            "stats", "GitHub stats",
            "Followers: 12; public repositories: 4; stars received: 5; "
            "forks received: 6; contributions in the last year: 1,234.")
        self.assert_accessible_card(
            render.render_streak(colors, 12, 31, 1234),
            "streak", "Contribution streak",
            "Current streak: 12 days; longest streak: 31 days; "
            "total contributions: 1,234.")
        self.assert_accessible_card(
            render.render_languages(colors, [
                ("Python", 700, 61.2, "#3572A5"),
                ("Rust", 300, 28.8, "#dea584"),
            ]),
            "languages", "Top languages",
            "Top language: Python (61.2% of code bytes).")
        self.assert_accessible_card(
            render.render_external(colors, 10, 3, 4, 4, 1, 2),
            "external", "External contributions",
            "Pull requests: 10 opened, 3 merged, 4 repos (30.0% merged); "
            "issues: 4 opened, 1 maintainer-accepted, 2 repos "
            "(25.0% maintainer-accepted).")

    def test_profile_cards_draw_three_significant_digits(self):
        c, user = render.THEMES["tokyonight"], {"login": "o", "followers": {"totalCount": 1151}}
        svg = (render.render_stats(c, user, 4, 5, 6, 69_926) + render.render_external(c, 1234, 717, 4, 4, 1, 2)
               + render.render_languages(c, [("C", 1, 5.812, "#555555")]))
        self.assertEqual([t for t in (">1.15k<", ">69.9k<", ">1.23k<", ">58.1% merged  ·  25.0% maintainer-accepted<", ">5.81%<") if t not in svg], [])

    def test_empty_languages_card_describes_empty_state(self):
        self.assert_accessible_card(
            render.render_languages(render.THEMES["tokyonight"], []),
            "languages", "Top languages", "No language data available.")

    def test_languages_card_is_as_high_as_its_rows(self):
        for rows, height in ((0, "108"), (1, "158"), (2, "176"), (5, "230"), (6, "230")):
            with self.subTest(rows=rows):
                svg = render.render_languages(
                    render.THEMES["tokyonight"], [(f"L{i}", 1, 10.0, "#3572A5") for i in range(rows)])
                self.assertEqual(ET.fromstring(svg).get("height"), height)
                self.assertEqual("no language data yet" in svg, rows == 0)

    def test_cache_notice_stands_clear_of_the_text_above(self):
        c, user = render.THEMES["tokyonight"], {"login": "o", "followers": {"totalCount": 1}}
        for svg in (render.render_stats(c, user, 1, 1, 1, 1), render.render_external(c, 3, 2, 1, 3, 2, 1),
                    render.render_languages(c, []), render.render_streak(c, 1, 1, 1)):
            *above, notice = [float(text.get("y", 0)) for text in
                              ET.fromstring(render.stamp_cache_notice(c, svg, "now")).iter(f"{{{self.SVG_NS}}}text")]
            self.assertGreaterEqual(notice - max(above), 16)

    def test_long_display_name_is_shortened_and_kept_in_the_description(self):
        for name, shown in (("x" * 39, None), ("x" * 40, "x" * 38 + "…"), ("字" * 19 + "x", None), ("字" * 20, "字" * 19 + "…"),
                            ("x" * 37 + " yz", "x" * 37 + "…")):
            with self.subTest(name=name):
                root = ET.fromstring(render.render_stats(
                    render.THEMES["tokyonight"], {"name": name, "login": "o", "followers": {"totalCount": 1}}, 1, 1, 1, 1))
                self.assertEqual(root.findtext("{*}text"), shown or name)
                self.assertEqual((root.findtext("{*}desc") or "").startswith(name), shown is not None)

    def test_impact_card_has_accessible_headline_figures(self):
        row = impact.ImpactRow(
            score=1.0, base=1.0, share=50.0, ours=250, total=500,
            repo="outside/sample")
        svg = impact.render_impact(
            impact.THEMES["tokyonight"], [row], [row], [row], top_n=1)

        self.assert_accessible_card(
            svg, "impact", "External impact",
            "Shown external repos: 1. Top live-code repo outside/sample: "
            "250 of 500 lines (50.0%).")

    def test_empty_impact_card_describes_empty_state(self):
        svg = impact.render_impact(impact.THEMES["tokyonight"], [], [], [])

        self.assert_accessible_card(
            svg, "impact", "External impact",
            "No external contributions to show.")

    def test_impact_without_loc_counts_only_displayed_unique_repos(self):
        def impact_row(repo):
            return impact.ImpactRow(
                score=1.0, base=1.0, share=50.0, ours=250, total=500,
                repo=repo)

        svg = impact.render_impact(
            impact.THEMES["tokyonight"],
            [impact_row("outside/shared"), impact_row("outside/pr-visible"),
             impact_row("outside/pr-hidden")],
            [impact_row("outside/shared"), impact_row("outside/issue-visible")],
            [], top_n=2)

        self.assert_accessible_card(
            svg, "impact", "External impact",
            "Shown external repos: 3. No live-code rows.")

    def test_responsiveness_card_summarizes_prs_and_wait(self):
        svg = responsiveness.render_responsiveness(
            responsiveness.THEMES["tokyonight"], [
                responsiveness.Scored(
                    score=10.0, n=3, hours=2.0, repo="someone/one"),
                responsiveness.Scored(
                    score=8.0, n=6, hours=4.0, repo="someone/two"),
            ])

        self.assert_accessible_card(
            svg, "responsiveness", "External responsiveness",
            "Measured external PRs: 9 across 2 shown repos; median "
            "per-repo average wait: 3.00 h.")

    def test_empty_responsiveness_card_describes_empty_state(self):
        svg = responsiveness.render_responsiveness(
            responsiveness.THEMES["tokyonight"], [])

        self.assert_accessible_card(
            svg, "responsiveness", "External responsiveness",
            "No external PRs yet.")


if __name__ == "__main__":
    unittest.main()
