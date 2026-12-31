"""Helpers for reading LangChain chat messages."""

from __future__ import annotations

from typing import Any


def message_text(message: Any) -> str:
    """Return the plain text of an LLM response.

    ``content`` is a string for simple replies but a *list of blocks* when the
    model also emits thinking or citation blocks. ``str()`` on such a list
    would put its Python ``repr`` into the report, so only text is kept.
    """
    content = message.content
    if not isinstance(content, list):
        return str(content)
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)
