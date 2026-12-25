"""@mention extraction and participant resolution for ForgeLoopBridge."""

from __future__ import annotations

import re
from typing import Any

# Match `@name` only at start of text or after chars that cannot belong to an address/path/handle,
# and do not match scoped package names (`@scope/pkg`) or truncated prefixes of >64-char tokens.
_TAGGED_RE = re.compile(r"(?<![A-Za-z0-9_.@/\\-])@([A-Za-z][A-Za-z0-9_-]{0,63})(?![A-Za-z0-9_/\\-])")
_MAX_TAGS = 64


def _strip_code_spans(body: str) -> str:
    """Remove fenced code blocks (```...```) and inline backtick spans in strict O(n) time."""
    out: list[str] = []
    n = len(body)
    i = 0
    unmatched_line_end = -1
    unmatched_counts: set[int] = set()

    while i < n:
        if body[i] != "`":
            out.append(body[i])
            i += 1
            continue

        start = i
        while i < n and body[i] == "`":
            i += 1
        tick_count = i - start

        # Fenced code block (3+ backticks): consume until matching closing fence or EOF
        if tick_count >= 3:
            fence = "`" * tick_count
            close_idx = body.find(fence, i)
            out.append(" ")
            if close_idx == -1:
                break
            i = close_idx + tick_count
            continue

        # Inline code span (1 or 2 backticks): search on the same line for exact delimiter
        line_end = body.find("\n", i)
        search_end = n if line_end == -1 else line_end
        if search_end != unmatched_line_end:
            unmatched_line_end = search_end
            unmatched_counts.clear()

        if tick_count in unmatched_counts:
            out.append(body[start:i])
            continue

        pos = i
        close_idx = -1
        while pos < search_end:
            found = body.find("`", pos, search_end)
            if found == -1:
                break
            run_end = found + 1
            while run_end < search_end and body[run_end] == "`":
                run_end += 1
            if (run_end - found) == tick_count:
                close_idx = found
                break
            pos = run_end

        if close_idx != -1:
            out.append(" ")
            i = close_idx + tick_count
        else:
            unmatched_counts.add(tick_count)
            out.append(body[start:i])
    return "".join(out)


def extract_mention_candidates(body: str, max_tags: int = _MAX_TAGS) -> list[list[str]]:
    """Extract ordered candidate participant handles from message text.

    Ignores code blocks, inline backticks, emails (e.g. ``ana@example.com``),
    and scoped package names (e.g. ``pkg/@scope``). For trailing punctuation
    like ``@ana-`` or ``@ana_``, returns ``[name, trimmed]`` in order.
    """
    if not body:
        return []

    sanitized = _strip_code_spans(body)
    seen: set[str] = set()
    found: list[list[str]] = []
    for match in _TAGGED_RE.finditer(sanitized):
        name = match.group(1)
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        trimmed = name.rstrip("-_")
        candidates = [name] if trimmed == name or not trimmed else [name, trimmed]
        found.append(candidates)
        if len(found) >= max_tags:
            break
    return found


async def resolve_mentions(db: Any, body: str) -> list[dict[str, str]]:
    """Resolve @mentions in ``body`` against active (non-removed) participants."""
    candidates = extract_mention_candidates(body)
    if not candidates:
        return []

    flat_lower = list(dict.fromkeys(c.lower() for group in candidates for c in group))
    placeholders = ", ".join("?" for _ in flat_lower)
    rows = await db.execute_fetchall(
        f"""
        SELECT id, name
        FROM participants
        WHERE removed_at IS NULL
          AND lower(name) IN ({placeholders})
        """,
        tuple(flat_lower),
    )
    by_lower = {row["name"].lower(): {"id": row["id"], "name": row["name"]} for row in rows}

    resolved: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for group in candidates:
        for candidate in group:
            hit = by_lower.get(candidate.lower())
            if hit is not None:
                if hit["id"] not in seen_ids:
                    seen_ids.add(hit["id"])
                    resolved.append(hit)
                break
    return resolved
