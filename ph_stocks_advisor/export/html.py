"""
HTML output formatter.

Renders a :class:`~ph_stocks_advisor.infra.repository.ReportRecord` as a
self-contained, responsive HTML page with embedded CSS.
"""

from __future__ import annotations

import html as _html
import re
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

from ph_stocks_advisor.export.formatter import (
    DATA_SOURCES,
    DISCLAIMER,
    OutputFormatter,
    format_timestamp,
    inspect_report_sections,
)
from ph_stocks_advisor.infra.repository import ReportRecord


def _get_version() -> str:
    try:
        return _pkg_version("ph-stocks-advisor")
    except PackageNotFoundError:
        return "dev"


# ---------------------------------------------------------------------------
# CSS
# ---------------------------------------------------------------------------

_CSS = """\
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
:root{--bg:#F5F1ED;--card:rgba(255,255,255,0.70);--text:#2E4A56;--text-sec:#4A6470;
  --text-muted:#7A8E98;--accent:#3D8A7E;--emerald:#3D8A7E;--crimson:#D85E52;
  --border:rgba(46,74,86,0.08);--radius:12px}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:'Inter',-apple-system,BlinkMacSystemFont,sans-serif;background:var(--bg);
  color:var(--text);line-height:1.65;letter-spacing:-0.01em;padding:2rem;
  -webkit-font-smoothing:antialiased}
.container{max-width:820px;margin:0 auto;overflow:hidden}
header{background:rgba(16,14,62,0.85);backdrop-filter:blur(16px);
  border:1px solid rgba(255,255,255,0.08);border-radius:16px;
  padding:2rem 2.5rem 1.5rem;margin-bottom:1.5rem}
header h1{font-size:1.75rem;font-weight:800;letter-spacing:-0.03em;margin-bottom:.35rem}
header .meta{font-size:.8rem;color:var(--text-muted)}
.verdict-row{margin-top:.6rem;display:flex;align-items:center;gap:.5rem}
.verdict-label{font-size:.85rem;font-weight:600;color:var(--text-sec);
  text-transform:lowercase;letter-spacing:0.03em}
.badge{display:inline-block;padding:.35rem 1.3rem;border-radius:999px;font-weight:700;
  font-size:.85rem;color:#fff;letter-spacing:0.04em}
.badge.buy{background:var(--emerald);box-shadow:0 2px 12px rgba(114,170,238,0.3)}
.badge.not-buy{background:var(--crimson);box-shadow:0 2px 12px rgba(200,160,64,0.3)}
main{display:flex;flex-direction:column;gap:1.2rem}
section{background:var(--card);backdrop-filter:blur(16px);
  border:1px solid rgba(255,255,255,0.08);border-radius:16px;padding:2rem 2.2rem}
section h2{font-size:.95rem;font-weight:700;color:var(--text);letter-spacing:-0.01em;
  padding-bottom:.6rem;margin-bottom:1rem;border-bottom:1px solid var(--border)}
section p,section li{font-size:.88rem;color:var(--text-sec);line-height:1.75}
section p{margin-bottom:.6rem}
section ul{padding-left:1.2rem;margin:.4rem 0 .6rem}
section li{margin-bottom:.35rem;padding-left:.3rem}
section strong{font-weight:600;color:var(--text)}
footer{text-align:center;padding:2rem 0;font-size:.7rem;color:var(--text-muted);
  border-top:1px solid var(--border);margin-top:1.5rem;line-height:1.6}
footer .disclaimer{margin-bottom:.3rem}
footer .sources{font-style:italic;opacity:.7}
footer .version{margin-top:.3rem;opacity:.5;font-size:.65rem}
@media print{body{padding:0;background:#fff;color:#222}
  section{background:#fff;border:1px solid #ddd}
  header{background:#f5f5f5;border:1px solid #ddd}
  .badge.buy{background:#4488cc}.badge.not-buy{background:#b8962e}}
"""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _esc(text: str) -> str:
    """HTML-escape text."""
    return _html.escape(text, quote=True)


def _md_bold_to_html(text: str) -> str:
    """Convert ``**bold**`` markers to ``<strong>``."""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)


def _is_table_line(line: str) -> bool:
    """Return *True* if *line* looks like part of a Markdown table."""
    return line.startswith("|") and line.endswith("|")


def _is_separator_line(line: str) -> bool:
    """Return *True* for table separator rows like ``|---|---|``."""
    return bool(re.match(r"^\|[\s:|-]+\|$", line))


def _render_table(rows: list[str]) -> str:
    """Convert collected Markdown table lines into an HTML ``<table>``.

    Two-column tables get the compact ``metrics-table`` class; wider
    tables use the default full-width style.
    """
    # Count columns from the first non-separator row.
    col_count = 0
    for row in rows:
        if not _is_separator_line(row):
            col_count = len([c for c in row.strip("|").split("|")])
            break

    table_cls = "metrics-table" if col_count <= 2 else "wide-table"
    html_parts: list[str] = [f'<table class="{table_cls}">']
    header_done = False
    for row in rows:
        if _is_separator_line(row):
            continue
        cells = [c.strip() for c in row.strip("|").split("|")]
        if not header_done:
            html_parts.append("<thead><tr>")
            html_parts.extend(f"<th>{_md_bold_to_html(_esc(c))}</th>" for c in cells)
            html_parts.append("</tr></thead><tbody>")
            header_done = True
        else:
            html_parts.append("<tr>")
            html_parts.extend(f"<td>{_md_bold_to_html(_esc(c))}</td>" for c in cells)
            html_parts.append("</tr>")
    if header_done:
        html_parts.append("</tbody>")
    html_parts.append("</table>")
    return "\n".join(html_parts)


def _body_to_html(body: str) -> str:
    """Convert a plain-text / light-markdown section body to HTML tags."""
    parts: list[str] = []
    in_list = False
    table_buf: list[str] = []

    def _flush_table() -> None:
        if table_buf:
            parts.append(_render_table(table_buf))
            table_buf.clear()

    for raw_line in body.strip().splitlines():
        line = raw_line.strip()
        # Strip trailing dashes the LLM sometimes appends
        line = re.sub(r"-{2,}\s*$", "", line)

        # ---- Markdown table rows ----
        if _is_table_line(line):
            if in_list:
                parts.append("</ul>")
                in_list = False
            table_buf.append(line)
            continue

        # If we were collecting table rows and hit a non-table line, flush.
        _flush_table()

        if not line:
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append("<p></p>")
            continue

        # ---- Markdown headings (### … , ## … , # …) ----
        heading_match = re.match(r"^(#{1,6})\s+(.*)", line)
        if heading_match:
            if in_list:
                parts.append("</ul>")
                in_list = False
            level = len(heading_match.group(1))
            # Bump heading level so # becomes <h3>, ## → <h4>, ### → <h5>
            # This avoids clashing with the page-level <h1>/<h2>.
            tag_level = min(level + 2, 6)
            heading_text = heading_match.group(2).strip()
            parts.append(f"<h{tag_level}>{_md_bold_to_html(_esc(heading_text))}</h{tag_level}>")
            continue

        if line.startswith("- ") or line.startswith("* "):
            if not in_list:
                parts.append("<ul>")
                in_list = True
            bullet_text = re.sub(r"^([-*]\s+)+", "", line[2:]).strip()
            parts.append(f"<li>{_md_bold_to_html(_esc(bullet_text))}</li>")
        else:
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<p>{_md_bold_to_html(_esc(line))}</p>")

    _flush_table()
    if in_list:
        parts.append("</ul>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Formatter
# ---------------------------------------------------------------------------


class HtmlFormatter(OutputFormatter):
    """Renders stock-analysis reports as self-contained HTML pages."""

    @property
    def file_extension(self) -> str:
        return ".html"

    @property
    def format_label(self) -> str:
        return "HTML"

    @property
    def emoji(self) -> str:
        return "🌐"

    def render(self, record: ReportRecord) -> bytes:  # noqa: D401
        """Build a complete HTML document and return UTF-8 bytes."""
        is_buy = record.verdict.upper() == "BUY"
        badge_cls = "buy" if is_buy else "not-buy"
        ts = format_timestamp(record.created_at)

        inspection = inspect_report_sections(record)
        sections_html: list[str] = []
        if inspection.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in inspection.warnings)
            sections_html.append(
                "<section style=\"border-left:4px solid #d97706;\">\n"
                "<h2>Attention — Incomplete or Degraded Analysis</h2>\n"
                f"<ul>{warn_items}</ul>\n</section>"
            )
        for sec in inspection.sections:
            body = sec.body.strip()
            if not body or sec.title.lower().startswith("verdict"):
                continue
            badge_note = f" [{_esc(sec.badge)}]" if sec.status != "complete" else ""
            heading_html = f"<h2>{_esc(sec.title)}{badge_note}</h2>"
            sections_html.append(f"<section>\n{heading_html}\n{_body_to_html(body)}\n</section>")

        html_str = f"""\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(record.symbol)} Stock Analysis</title>
<style>{_CSS}</style>
</head>
<body>
<div class="container">
<header>
  <h1>{_esc(record.symbol)} Stock Analysis</h1>
  <div class="verdict-row"><span class="verdict-label">Verdict:</span>\
 <span class="badge {badge_cls}">{_esc(record.verdict)}</span></div>
  <div class="meta">Generated: {_esc(ts)}</div>
</header>
<main>
{chr(10).join(sections_html)}
</main>
<footer>
  <div class="disclaimer">{_esc(DISCLAIMER)}</div>
  <div class="sources">{_esc(DATA_SOURCES)}</div>
  <div class="version">v{_esc(_get_version())}</div>
</footer>
</div>
</body>
</html>
"""
        return html_str.encode("utf-8")


# ---------------------------------------------------------------------------
# Standalone CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """``ph-advisor-html`` CLI — delegates to the shared :func:`export_cli`."""
    from ph_stocks_advisor.export.formatter import export_cli

    export_cli(HtmlFormatter())


if __name__ == "__main__":
    main()
