"""Percentage badges in ``report-viz.js``, run in Node against a stub element."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "ph_stocks_advisor/web/static/report-viz.js"

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")


def _badge(text: str) -> str:
    """Return ``pos``/``neg`` for the badge drawn on *text*, or ``""`` for none."""
    harness = f"""
globalThis.document = {{ addEventListener() {{}} }};
const el = {{ innerHTML: {json.dumps(text)}, textContent: {json.dumps(text)}, querySelector: () => null }};
{SCRIPT.read_text(encoding="utf-8")}
enhancePercentages({{ querySelectorAll: () => [el] }});
console.log((el.innerHTML.match(/pct-badge-(pos|neg)/) || ["", ""])[1]);
"""
    out = subprocess.run(  # noqa: S603  fixed command, test-only input
        [NODE or "node", "-"], input=harness, capture_output=True, text=True, check=True, timeout=30
    )
    return out.stdout.strip()


@pytest.mark.parametrize(
    ("text", "badge"),
    [
        ("closed at ₱12.50 -3.2%", "neg"),
        ("moved −5.2% today", "neg"),  # typographic minus
        ("a gain of +4.1%", "pos"),
        ("16% below its high", "neg"),
        ("dropped sharply, losing 12%", "neg"),
        ("The stock dropped 8% from above ₱20.", "neg"),  # both words: the nearest decides
        ("It rallied 18% after a selloff.", "pos"),
        ("up 12.8% overall with a drawdown that was mild", "pos"),  # "drawdown" is another clause
        ("margin of 5-7%", ""),
        ("from 5% – 7%", ""),
        ("5 to 7%", ""),
    ],
)
def test_changes_get_a_badge_and_ranges_do_not(text, badge):
    assert _badge(text) == badge
