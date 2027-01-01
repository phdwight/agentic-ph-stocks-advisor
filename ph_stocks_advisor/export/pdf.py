"""
PDF output formatter.

Renders a :class:`~ph_stocks_advisor.infra.repository.ReportRecord` as a
styled A4 PDF document using *fpdf2*.
"""

from __future__ import annotations

import re

from fpdf import FPDF
from fpdf.fonts import FontFace

from ph_stocks_advisor.export.formatter import (
    DATA_SOURCES,
    DISCLAIMER,
    OutputFormatter,
    format_timestamp,
    inspect_report_sections,
    is_separator_line,
    is_table_line,
    split_table_row,
)
from ph_stocks_advisor.infra.repository import ReportRecord

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_PAGE_W = 210  # A4 mm
_MARGIN = 15
_BODY_W = _PAGE_W - 2 * _MARGIN
_MAX_ROW_LINES = 20  # wrapped lines per table cell; well under a page even with ragged wrapping


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


class _ReportPDF(FPDF):
    """Custom FPDF subclass with header/footer branding."""

    def __init__(self, symbol: str, verdict: str) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self._symbol = symbol
        self._verdict = verdict
        self.set_auto_page_break(auto=True, margin=30)
        self.set_margins(_MARGIN, _MARGIN, _MARGIN)

    def header(self) -> None:
        self.set_font("Helvetica", "B", 9)
        self.set_text_color(120, 120, 120)
        self.cell(0, 6, "Philippine Stock Advisor", align="L")
        self.cell(0, 6, self._symbol, align="R", new_x="LMARGIN", new_y="NEXT")
        self.set_draw_color(200, 200, 200)
        self.line(_MARGIN, self.get_y(), _PAGE_W - _MARGIN, self.get_y())
        self.ln(4)

    def footer(self) -> None:
        self.set_y(-28)
        self.set_draw_color(200, 200, 200)
        self.line(_MARGIN, self.get_y(), _PAGE_W - _MARGIN, self.get_y())
        self.ln(2)
        self.set_font("Helvetica", "I", 6.5)
        self.set_text_color(140, 140, 140)
        self.multi_cell(_BODY_W, 3, _sanitize(DISCLAIMER), align="C")
        self.ln(0.5)
        self.set_text_color(160, 160, 160)
        self.multi_cell(_BODY_W, 3, _sanitize(DATA_SOURCES), align="C")
        self.set_font("Helvetica", "I", 7)
        self.set_x(self.l_margin)  # multi_cell leaves x at the right margin
        self.cell(0, 4, f"Page {self.page_no()}/{{nb}}", align="C")


# Characters outside latin-1 that appear in PH stock reports
_UNICODE_SUBS: dict[str, str] = {
    "\u20b1": "PHP ",  # ₱
    "\u2022": "-",  # •
    "\u2013": "-",  # –
    "\u2014": "-",  # —
    "\u2018": "'",  # '
    "\u2019": "'",  # '
    "\u201c": '"',  # "
    "\u201d": '"',  # "
    "\u2026": "...",  # …
    "\u2212": "-",  # − (losing it would turn a loss into a gain)
    "\u2010": "-",  # hyphen
    "\u2011": "-",  # non-breaking hyphen
    "\u2009": " ",  # thin space
    "\u202f": " ",  # narrow no-break space
    "\u2264": "<=",  # ≤
    "\u2265": ">=",  # ≥
    "\u2248": "~",  # ≈
    "\u2192": "->",  # →
    "\u2191": "up ",  # ↑
    "\u2193": "down ",  # ↓
}


def _sanitize(text: str) -> str:
    """Replace non-latin-1 characters so built-in PDF fonts can render them."""
    for char, repl in _UNICODE_SUBS.items():
        text = text.replace(char, repl)
    return text.encode("latin-1", errors="replace").decode("latin-1")


def _strip_markdown_bold(text: str) -> str:
    """Remove **bold** markers from text."""
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text)


def _write_table(pdf: _ReportPDF, rows: list[str]) -> None:
    """Draw collected Markdown table lines as a real table."""
    cells = [split_table_row(row) for row in rows if not is_separator_line(row)]
    if not cells:
        return
    width = max(len(row) for row in cells)
    cells = [[_sanitize(_strip_markdown_bold(c)) for c in row + [""] * (width - len(row))] for row in cells]
    pdf.set_font("Helvetica", "", 9)
    # fpdf2 cannot break a row across pages and raises when one is taller than
    # a page, so a table with a very long cell is written out as text.
    column_w = _BODY_W / width - 3
    if any(pdf.get_string_width(c) > column_w * _MAX_ROW_LINES for row in cells for c in row):
        pdf.set_font("Helvetica", "", 10)
        for row in cells[1:] or cells:
            text = "; ".join(f"{h}: {c}" if h else c for h, c in zip(cells[0], row, strict=True) if c)
            pdf.multi_cell(_BODY_W, 5, text, new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
        return
    pdf.set_draw_color(200, 200, 200)
    pdf.set_fill_color(255, 255, 255)  # cells inherit the verdict badge's fill otherwise
    heading = FontFace(emphasis="BOLD", fill_color=(238, 241, 246))
    with pdf.table(line_height=5, text_align="LEFT", padding=1, headings_style=heading) as table:
        for row in cells:
            table.row(row)
    pdf.set_font("Helvetica", "", 10)
    pdf.ln(2)


def _write_section(pdf: _ReportPDF, title: str, body: str) -> None:
    """Write a titled section, handling tables, bullet lists and paragraphs."""
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(43, 43, 143)
    pdf.cell(0, 8, _sanitize(_strip_markdown_bold(title)), new_x="LMARGIN", new_y="NEXT")
    pdf.set_draw_color(43, 43, 143)
    pdf.line(_MARGIN, pdf.get_y(), _MARGIN + 60, pdf.get_y())
    pdf.ln(3)

    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(40, 40, 40)

    table_rows: list[str] = []
    for line in [*body.strip().splitlines(), ""]:
        line = line.strip()
        if is_table_line(line):
            table_rows.append(line)
            continue
        if table_rows:
            _write_table(pdf, table_rows)
            table_rows = []
        if not line:
            pdf.ln(2)
            continue

        heading = re.match(r"#{1,6}\s+(.+)", line)
        if heading:
            pdf.set_font("Helvetica", "B", 10)
            pdf.multi_cell(_BODY_W, 5, _sanitize(_strip_markdown_bold(heading.group(1))), new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 10)
            pdf.ln(1)
            continue

        # Strip leftover markdown artefacts before rendering
        clean = _sanitize(_strip_markdown_bold(line))
        # Remove trailing dashes the LLM sometimes appends
        clean = re.sub(r"-{2,}\s*$", "", clean)

        if clean.startswith("- ") or clean.startswith("* "):
            bullet_text = re.sub(r"^([-*]\s+)+", "", clean[2:]).strip()
            pdf.cell(6, 5, "-")
            pdf.multi_cell(_BODY_W - 8, 5, f" {bullet_text}")
            pdf.ln(1)
        else:
            pdf.multi_cell(_BODY_W, 5, clean)
            pdf.ln(1)

    pdf.ln(3)


# ---------------------------------------------------------------------------
# Formatter
# ---------------------------------------------------------------------------


class PdfFormatter(OutputFormatter):
    """Renders stock-analysis reports as styled A4 PDF documents."""

    @property
    def file_extension(self) -> str:
        return ".pdf"

    @property
    def format_label(self) -> str:
        return "PDF"

    @property
    def emoji(self) -> str:
        return "📄"

    def render(self, record: ReportRecord) -> bytes:  # noqa: D401
        """Build a PDF from *record* and return raw bytes."""
        pdf = _ReportPDF(symbol=record.symbol, verdict=record.verdict)
        pdf.alias_nb_pages()
        pdf.add_page()

        # Title block
        pdf.set_font("Helvetica", "B", 20)
        pdf.set_text_color(16, 14, 62)
        pdf.cell(0, 12, f"{record.symbol} Stock Analysis", new_x="LMARGIN", new_y="NEXT")

        # Verdict label + pill-shaped badge
        is_buy = record.verdict.upper() == "BUY"
        pdf.set_font("Helvetica", "B", 14)
        pdf.set_text_color(120, 120, 120)
        label = "Verdict: "
        pdf.cell(pdf.get_string_width(label), 10, label)

        # Pill badge (only the verdict value)
        if is_buy:
            pdf.set_fill_color(114, 170, 238)
        else:
            pdf.set_fill_color(200, 160, 64)
        pdf.set_text_color(255, 255, 255)
        badge_text = f" {record.verdict} "
        badge_w = pdf.get_string_width(badge_text) + 10
        badge_h = 10
        badge_x = pdf.get_x()
        badge_y = pdf.get_y()
        pdf.rect(badge_x, badge_y, badge_w, badge_h, style="F", round_corners=True, corner_radius=badge_h / 2)
        pdf.set_xy(badge_x, badge_y)
        pdf.cell(badge_w, badge_h, badge_text, align="C", new_x="LMARGIN", new_y="NEXT")

        # Date
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(130, 130, 130)
        ts = format_timestamp(record.created_at)
        pdf.cell(0, 8, f"Generated: {ts}", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)

        # Sections (with recovered specialist sections & warnings)
        inspection = inspect_report_sections(record)
        if inspection.warnings:
            warn_body = "\n".join(f"- {w}" for w in inspection.warnings)
            _write_section(pdf, "Attention - Incomplete or Degraded Analysis", warn_body)
        for sec in inspection.sections:
            body = sec.body.strip()
            if not body or sec.title.lower().startswith("verdict"):
                continue
            heading = f"{sec.title} [{sec.badge}]" if sec.status != "complete" else sec.title
            _write_section(pdf, heading, body)

        return pdf.output()  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Standalone CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """``ph-advisor-pdf`` CLI — delegates to the shared :func:`export_cli`."""
    from ph_stocks_advisor.export.formatter import export_cli

    export_cli(PdfFormatter())


if __name__ == "__main__":
    main()
