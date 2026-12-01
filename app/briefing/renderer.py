"""Render brief Markdown to standalone, print-friendly HTML."""

from __future__ import annotations

import markdown as md_lib

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{
    font-family: Georgia, 'Times New Roman', serif;
    line-height: 1.65; max-width: 46rem; margin: 0 auto; padding: 2rem 1.25rem 4rem;
    color: #1a1a1a; background: #fdfcf9;
  }}
  h1 {{ font-size: 2rem; letter-spacing: 0.08em; border-bottom: 3px double #1a1a1a; padding-bottom: .4rem; }}
  h2 {{ font-size: 1.25rem; margin-top: 2.2rem; border-bottom: 1px solid #c9c4b8; padding-bottom: .25rem; }}
  h3 {{ font-size: 1.05rem; margin-top: 1.6rem; }}
  a {{ color: #1d4ed8; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  li {{ margin: .35rem 0; }}
  em {{ color: #555; }}
  @media (prefers-color-scheme: dark) {{
    body {{ color: #e7e2d8; background: #17181a; }}
    h1 {{ border-color: #e7e2d8; }}
    h2 {{ border-color: #44453f; }}
    a {{ color: #7aa2ff; }}
    em {{ color: #a7a49b; }}
  }}
  @media print {{
    body {{ background: #fff; color: #000; max-width: none; }}
    a {{ color: #000; }}
    a[href]::after {{ content: " (" attr(href) ")"; font-size: .75em; color: #444; word-break: break-all; }}
  }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def render_html(markdown_text: str, title: str = "Dimon Brief") -> str:
    body = md_lib.markdown(markdown_text, extensions=["extra", "sane_lists"])
    return _HTML_TEMPLATE.format(title=title, body=body)
