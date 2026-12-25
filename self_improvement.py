#!/usr/bin/env python3
"""Master-Agent Bridge — Self-Improvement Subsystem.

Automatically generates standardized `<task_name>-<date>-<time>.md` logs
for every system execution, capturing actionable fixes, architectural learnings,
and performance insights identified by the Master or Agent in English.
"""

from __future__ import annotations

import os
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_IMPROVEMENTS_DIR = "improvements"


def get_improvements_dir(custom_dir: Path | str | None = None, *, create: bool = True) -> Path:
    """Resolve the directory where self-improvement markdown files are stored."""
    if custom_dir:
        path = Path(custom_dir)
    else:
        path = Path(os.getenv("IMPROVEMENTS_DIR", DEFAULT_IMPROVEMENTS_DIR))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def sanitize_task_name(task_name: str | None) -> str:
    """Normalize a task or order name into a safe, bounded filesystem slug."""
    if not task_name:
        return "general-task"

    # Replace non-alphanumeric chars with hyphen
    slug = re.sub(r"[^a-zA-Z0-9_\-]+", "-", str(task_name).strip())
    # Collapse multiple hyphens/underscores
    slug = re.sub(r"-{2,}", "-", slug).strip("-_").lower()
    # Strictly retain ASCII alphanumeric characters, hyphens, and underscores
    clean = "".join(c for c in slug if c.isascii() and (c.isalnum() or c in ("-", "_")))
    if not clean:
        return "general-task"
    return clean[:50]


def is_valid_improvement_filename(filename: str) -> bool:
    """Validate improvement markdown filename in linear time without regex backtracking."""
    if not isinstance(filename, str) or not (4 <= len(filename) <= 128):
        return False
    if not filename.endswith(".md"):
        return False
    stem = filename[:-3]
    return all(c.isascii() and (c.isalnum() or c in ("_", "-")) for c in stem)


def generate_improvement_filename(task_name: str | None, timestamp: datetime | None = None) -> str:
    """Generate a standard `<task_name>-<date>-<time>.md` filename."""
    slug = sanitize_task_name(task_name)
    now = timestamp or datetime.now(UTC)
    # Format: <task_name>-YYYY-MM-DD-HH-MM-SS.md
    date_time_str = now.strftime("%Y-%m-%d-%H-%M-%S")
    safe_name = f"{slug}-{date_time_str}.md"
    base_name = os.path.basename(safe_name)
    if not is_valid_improvement_filename(base_name):
        return f"general-task-{date_time_str}.md"
    return base_name



def _format_list_or_str(items: list[Any] | str | None, default_msg: str) -> str:
    """Helper to format bullet lists or string sections."""
    if not items:
        return f"- {default_msg}"
    if isinstance(items, str):
        cleaned = items.strip()
        if not cleaned:
            return f"- {default_msg}"
        return cleaned
    cleaned_list = [str(item).strip() for item in items if item is not None and str(item).strip()]
    if not cleaned_list:
        return f"- {default_msg}"
    return "\n".join(f"- {item}" for item in cleaned_list)


def _is_placeholder_or_rule(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if re.fullmatch(r"[-=*_\s]{3,}", stripped) and any(ch in "-=*_" for ch in stripped):
        return True
    lowered = stripped.lower()
    if lowered in {"none", "none.", "n/a", "n/a."} or (
        lowered.startswith("<none") and lowered.endswith(">")
    ):
        return True
    return False


def extract_improvement_sections(raw_markdown: str) -> dict[str, list[str]]:
    """Parse out sections from agent's execution markdown content."""
    result: dict[str, list[str]] = {
        "improvements": [],
        "issues": [],
        "action_items": [],
    }
    if not raw_markdown:
        return result

    current_section: str | None = None
    lines = raw_markdown.splitlines()

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        if _is_placeholder_or_rule(stripped):
            continue

        bullet_match = re.match(r"^(?:[-*+]|\d+[.)])\s+(.+)$", stripped)
        if bullet_match:
            if current_section:
                item = bullet_match.group(1).strip()
                if item and not _is_placeholder_or_rule(item):
                    result[current_section].append(item)
            continue

        upper_stripped = stripped.upper()
        if upper_stripped.startswith(("STATUS:", "ORDER ID:", "ORDER:", "TASK ID:", "PRIORITY:", "TITLE:")):
            current_section = None
            continue

        cleaned_heading = stripped.strip("*_")
        if stripped.startswith("#") or cleaned_heading.endswith(":"):
            upper_heading = cleaned_heading.upper()
            if any(h in upper_heading for h in ("SELF-IMPROVEMENT", "IMPROVEMENT", "SYSTEM SUGGESTION")):
                current_section = "improvements"
            elif any(h in upper_heading for h in ("FRICTION POINT", "IDENTIFIED ISSUE", "BLOCKER", "FRICTION", "ISSUES")):
                current_section = "issues"
            elif any(h in upper_heading for h in ("ACTION ITEM", "NEXT STEP")):
                current_section = "action_items"
            else:
                current_section = None
            continue

        if current_section:
            result[current_section].append(stripped)

    return result


def create_improvement_record(
    task_name: str | None,
    role: str = "agent",
    status: str = "COMPLETED",
    summary: str = "",
    improvements: list[str] | str | None = None,
    issues: list[str] | str | None = None,
    action_items: list[str] | str | None = None,
    raw_content: str | None = None,
    target_dir: Path | str | None = None,
    timestamp: datetime | None = None,
    record_id: int | None = None,
) -> Path:
    """Create and write a standard `<task_name>-<date>-<time>.md` self-improvement record.

    Returns the Path to the created file. A persisted message ID plus its creation
    timestamp makes API retries reuse an existing record without rewriting it.
    """
    now = timestamp or datetime.now(UTC)
    directory = get_improvements_dir(target_dir)
    filename = generate_improvement_filename(task_name, now)
    if record_id is not None:
        if isinstance(record_id, bool) or not isinstance(record_id, int) or record_id < 1:
            raise ValueError("record_id must be a positive integer")
        suffix = f"-message-{record_id}.md"
        stem = filename[:-3]
        max_stem = 128 - len(suffix)
        if max_stem < 4:
            raise ValueError("record_id produces filename exceeding 128 characters")
        filename = f"{stem[:max_stem]}{suffix}"

    # Extract sections from raw_content if explicit lists were omitted
    if raw_content and (not improvements or not issues or not action_items):
        extracted = extract_improvement_sections(raw_content)
        if not improvements and extracted["improvements"]:
            improvements = extracted["improvements"]
        if not issues and extracted["issues"]:
            issues = extracted["issues"]
        if not action_items and extracted["action_items"]:
            action_items = extracted["action_items"]

    display_role = role.capitalize()
    effective_task = task_name.strip() if task_name else "General Execution"
    effective_summary = summary.strip() if summary else (
        f"Execution of task '{effective_task}' by {display_role} finished with status {status}."
    )

    improvements_text = _format_list_or_str(
        improvements, "No immediate system improvements requested for this execution."
    )
    issues_text = _format_list_or_str(
        issues, "No blockers, bottlenecks, or friction points observed."
    )
    action_items_text = _format_list_or_str(
        action_items, "Continue adhering to established standards and automated test verifications."
    )

    content = f"""# Self-Improvement Record: {effective_task}

- **Date & Time:** {now.isoformat()}
- **Source Role:** {display_role}
- **Execution Status:** {status}
- **Task / Order ID:** {effective_task}

---

## 1. Executive Summary
{effective_summary}

## 2. Friction Points & Identified Issues
{issues_text}

## 3. Recommended System Improvements
{improvements_text}

## 4. Concrete Action Items & Next Steps
{action_items_text}

---
*Generated automatically by Master-Agent Bridge Self-Improvement Subsystem.*
"""

    base_dir = os.path.realpath(str(directory))
    tmp_path = os.path.join(base_dir, f".tmp-{secrets.token_hex(12)}.md")
    try:
        with open(tmp_path, "x", encoding="utf-8") as f:
            f.write(content)
            f.flush()
        for _ in range(32):
            dest_path = os.path.realpath(os.path.join(base_dir, filename))
            # Normalize and check containment before accessing the destination.
            if os.path.commonpath([base_dir, dest_path]) != base_dir or dest_path == base_dir:
                raise ValueError("Invalid target path outside improvements directory")
            try:
                os.link(tmp_path, dest_path)
                return Path(dest_path)
            except FileExistsError:
                if record_id is not None:
                    return Path(dest_path)
                filename = f"{generate_improvement_filename(task_name, now)[:-3]}-{secrets.token_hex(6)}.md"
        raise RuntimeError("Could not allocate unique improvement filename")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def list_improvement_records(
    target_dir: Path | str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List recorded improvement markdown files sorted by newest first."""
    directory = get_improvements_dir(target_dir, create=False)
    if not directory.is_dir():
        return []
    records: list[dict[str, Any]] = []

    file_entries: list[tuple[Path, os.stat_result]] = []
    for f in directory.iterdir():
        if (
            not f.is_symlink()
            and f.is_file()
            and is_valid_improvement_filename(f.name)
            and f.name.lower() != "readme.md"
        ):
            try:
                file_entries.append((f, f.stat()))
            except OSError:
                continue

    # Sort descending by modification time, then filename for determinism
    file_entries.sort(key=lambda item: (item[1].st_mtime, item[0].name), reverse=True)

    for f, stat in file_entries[:max(0, limit)]:
        # Bound preview reads to eight chunks of at most 1024 characters.
        try:
            with f.open(encoding="utf-8", errors="replace") as stream:
                snippet = "".join(stream.readline(1024) for _ in range(8)).rstrip("\n")
        except Exception:
            snippet = ""

        records.append({
            "filename": f.name,
            "size_bytes": stat.st_size,
            "created_at": stat.st_mtime,
            "snippet": snippet,
        })

    return records


def read_improvement_record(
    filename: str,
    target_dir: Path | str | None = None,
) -> str:
    """Read a specific improvement record markdown, preventing directory traversal."""
    # Strict format check: must be an exact safe filename without any directory separators
    if not is_valid_improvement_filename(filename) or filename.lower() == "readme.md":
        raise FileNotFoundError(f"Improvement record not found: {filename}")

    safe_name = os.path.basename(filename)
    if safe_name != filename:
        raise FileNotFoundError(f"Improvement record not found: {filename}")

    directory = get_improvements_dir(target_dir, create=False)
    if not directory.is_dir():
        raise FileNotFoundError(f"Improvement record not found: {filename}")
    directory = directory.resolve()
    real_dir = os.path.realpath(directory)

    # Search directory entries so we only read pre-existing files without constructing arbitrary paths
    matched_entry: Path | None = None
    for entry in directory.iterdir():
        if not entry.is_symlink() and entry.is_file() and entry.name == safe_name:
            matched_entry = entry
            break

    if matched_entry is None:
        raise FileNotFoundError(f"Improvement record not found: {filename}")

    real_entry = os.path.realpath(matched_entry)
    if not real_entry.startswith(real_dir + os.path.sep) and real_entry != real_dir:
        raise FileNotFoundError(f"Improvement record not found: {filename}")

    return matched_entry.read_text(encoding="utf-8")

