"""Plain text from a model message, and the markdown Discord can render."""

import re

_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)

_ROW_RE = re.compile(r"^\|.*\|\s*$")
_SEP_RE = re.compile(r"^\|[\s:|-]+\|\s*$")


def _joined(content) -> str:
    """An LLM message content (str or content-block list) as unstripped text."""
    if isinstance(content, str):
        return content
    return "".join(
        block if isinstance(block, str) else block.get("text", "")
        for block in content
        if isinstance(block, str | dict)
    )


def _text(content) -> str:
    """Coerce an LLM message content (str or content-block list) to plain text."""
    return _joined(content).strip()


def _split_row(line: str) -> list[str]:
    s = line.strip()
    s = s.removeprefix("|")
    s = s.removesuffix("|")
    return [c.strip() for c in s.split("|")]


def _convert_tables(text: str) -> str:
    """Turn a markdown table into Discord bullets."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines) and _ROW_RE.match(lines[i].strip()) and _SEP_RE.match(lines[i + 1].strip()):
            i += 2
            rows: list[list[str]] = []
            while i < len(lines) and _ROW_RE.match(lines[i].strip()):
                rows.append(_split_row(lines[i]))
                i += 1
            for row in rows:
                if not row:
                    continue
                label = row[0]
                rest = row[1:]
                if len(rest) <= 1:
                    out.append(f"- **{label}:** {rest[0] if rest else ''}".rstrip())
                else:
                    out.append(f"- **{label}:** " + " \u00b7 ".join(rest))
            out.append("")
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def discordify(text: str) -> str:
    """Normalize markdown Discord can't render: ``#`` headings -> **bold** and markdown tables -> bullet lists."""
    parts = text.split("```")
    for i in range(0, len(parts), 2):
        parts[i] = _HEADING_RE.sub(r"**\1**", parts[i])
        parts[i] = _convert_tables(parts[i])
    return "```".join(parts)
