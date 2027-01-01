"""Drawing of the SVG cards, shared by the renderers."""
import re
from collections import namedtuple

import ghwidgets_journal


_XML_FORBIDDEN = getattr(ghwidgets_journal, "_XML_FORBIDDEN")
FONT = ('font-family="JetBrains Mono, ui-monospace, '
        'SFMono-Regular, Menlo, monospace"')


def fmt_sig(value):
    # At three significant digits, 999.5 rounds to 1000.
    size, unit = (1, "") if abs(value) < 999.5 else (1000, "k") if abs(value) < 999_500 else (1_000_000, "M")
    value /= size
    return f"{value:.{max(0, 2 - int(f'{value:.2e}'[-3:]))}f}{unit}"


def fmt_short(n):
    n = int(n)
    return str(n) if abs(n) < 1000 else fmt_sig(n)


def xml_escape(s):
    s = _XML_FORBIDDEN.sub("", str(s))
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def xml_color(value, fallback="#888888"):
    # GitHub language colors are hex, so anything else is hostile or corrupt.
    return (value if re.fullmatch(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", str(value)) else fallback)


TableRow = namedtuple("TableRow", "repo score values")


def render_score_table(C, y, rows, columns, *, score_label, accent, empty, top_n=None, relative=False):
    # Columns are (x, heading, color). Relative scores anchor to every input row, before the top-N cut.
    parts = [
        f'<text x="20" y="{y}" fill="{C["dim"]}" font-size="10">repo</text>'
        + ''.join(f'<text x="{x}" y="{y}" text-anchor="end" fill="{C["dim"]}" font-size="10">{xml_escape(label)}</text>'
                  for x, label, _ in columns)
        + f'<text x="500" y="{y}" text-anchor="end" fill="{C["dim"]}" font-size="10">{xml_escape(score_label)}</text>']
    y += 17
    top = rows if top_n is None else rows[:top_n]
    if not top:
        parts.append(f'<text x="20" y="{y}" fill="{C["dim"]}" font-size="11">{xml_escape(empty)}</text>')
        return parts, y + 16
    best = (max(row.score for row in rows) or 1) if relative else 10.0
    for row in top:
        scaled = row.score / best * 10.0 if relative else row.score
        label = row.repo if len(row.repo) <= 34 else row.repo[:33] + "…"
        parts.append(
            f'<text x="20" y="{y}" fill="{C["fg"]}" font-size="11">{xml_escape(label)}</text>'
            + ''.join(f'<text x="{x}" y="{y}" text-anchor="end" fill="{color}" font-size="11">{xml_escape(value)}</text>'
                      for (x, _, color), value in zip(columns, row.values))
            + f'<text x="500" y="{y}" text-anchor="end" fill="{accent}" font-size="11" font-weight="500">{fmt_sig(scaled)}</text>'
            f'<rect x="20" y="{y + 5}" width="480" height="3" rx="1.5" fill="{C["border"]}" fill-opacity="0.35"/>'
            f'<rect x="20" y="{y + 5}" width="{max(row.score / best * 480, 2):.1f}" height="3" rx="1.5" fill="{accent}"/>')
        y += 22
    return parts, y


def base_card(C, w, h, body, *, card, title, desc):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-labelledby="{card}-title {card}-desc" {FONT}>
  <title id="{card}-title">{xml_escape(title)}</title>
  <desc id="{card}-desc">{xml_escape(desc)}</desc>
  <defs>
    <linearGradient id="bgGrad" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{C['bg']}"/>
      <stop offset="1" stop-color="{C['bg2']}"/>
    </linearGradient>
    <pattern id="grain" patternUnits="userSpaceOnUse" width="3" height="3">
      <rect width="3" height="1" fill="white" fill-opacity="0.012"/>
    </pattern>
  </defs>
  <rect width="{w}" height="{h}" rx="8" fill="url(#bgGrad)"/>
  <rect width="{w}" height="{h}" rx="8" fill="url(#grain)"/>
  <rect width="{w}" height="{h}" rx="8" fill="none" stroke="{C['border']}" stroke-width="1"/>
  {body}
</svg>"""


def stamp_cache_notice(C, svg, fetched_at):
    # A post-pass; the card grows by a strip for the notice alone.
    (w, h), *_ = re.findall(r'width="(\d+)" height="(\d+)"', svg)
    tall = int(h) + 14
    svg = svg.replace(f'width="{w}" height="{h}"', f'width="{w}" height="{tall}"').replace(f'"0 0 {w} {h}"', f'"0 0 {w} {tall}"')
    return svg.replace("</svg>", f'  <text x="10" y="{tall - 8}" fill="{C["dim"]}" font-size="10">'
                                 f'cached data from {xml_escape(fetched_at)}</text>\n</svg>')
