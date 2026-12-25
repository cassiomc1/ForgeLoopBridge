"""Out-of-band file transfer management for ForgeLoopBridge."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shlex
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from .service import HubServiceError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_BLOB_NAME_RE = re.compile(r"^(?:\.tmp-[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.bin$")
_CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;\s*[A-Za-z0-9_.+-]+=[A-Za-z0-9_.+-]+)*$")


def validate_transfer_name(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise HubServiceError("E_TRANSFER_INVALID_NAME", "Transfer filename cannot be empty", status_code=422)
    if len(name.encode("utf-8")) > 255:
        raise HubServiceError("E_TRANSFER_INVALID_NAME", "Transfer filename exceeds 255 bytes", status_code=422)
    if name in {".", ".."} or "/" in name or "\\" in name or ".." in name:
        raise HubServiceError("E_TRANSFER_INVALID_NAME", "Transfer filename cannot contain path separators", status_code=422)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise HubServiceError("E_TRANSFER_INVALID_NAME", "Transfer filename contains invalid control characters", status_code=422)
    return name


def validate_sha256(raw: str) -> str:
    digest = raw.strip().lower()
    if not _SHA256_RE.match(digest):
        raise HubServiceError("E_TRANSFER_INVALID_SHA256", "sha256 must be 64 lowercase hex characters", status_code=422)
    return digest


def resolve_safe_blob_path(uploads_dir: Path, storage_relpath: str) -> Path:
    safe_name = os.path.basename(storage_relpath)
    if safe_name != storage_relpath or not _SAFE_BLOB_NAME_RE.match(safe_name):
        raise HubServiceError("E_TRANSFER_PATH_INVALID", "Invalid transfer storage path", status_code=400)
    base_dir = os.path.realpath(uploads_dir)
    candidate_str = os.path.normpath(os.path.join(base_dir, safe_name))
    if not candidate_str.startswith(base_dir + os.sep):
        raise HubServiceError("E_TRANSFER_PATH_INVALID", "Invalid transfer storage path", status_code=400)
    return Path(candidate_str)


def get_pack_command(folder: str = "<folder>") -> dict[str, str]:
    raw_folder = str(folder).strip() if folder is not None else ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_folder):
        raise HubServiceError(
            "E_TRANSFER_INVALID_FOLDER",
            "folder cannot contain control characters",
            status_code=422,
        )
    safe_folder = raw_folder or "<folder>"
    folder_arg = '"<folder>"' if safe_folder == "<folder>" else shlex.quote(safe_folder)
    cmd = (
        f'OUT=$(mktemp /tmp/bridge-pack-XXXXXX.tar.gz) && '
        f'tar -czf "$OUT" -C {folder_arg} . && '
        f'BYTES=$(wc -c < "$OUT" | tr -d " ") && '
        f'FILES=$(tar -tzf "$OUT" | wc -l | tr -d " ") && '
        f'SHA=$( (shasum -a 256 "$OUT" 2>/dev/null || sha256sum "$OUT") | awk \'{{print $1}}\' ) && '
        f'printf "archive=%s\\nsize_bytes=%s\\nfile_count=%s\\nsha256=%s\\n" "$OUT" "$BYTES" "$FILES" "$SHA"'
    )
    return {
        "command": cmd,
        "notes": "Run locally to pack a folder into .tar.gz and obtain size_bytes, file_count, and sha256 for prepare_transfer.",
    }


def sanitize_content_disposition_filename(name: str) -> str:
    cleaned = "".join(
        ch if (32 <= ord(ch) <= 126 and ch not in {'"', "\\", ";"}) else "_"
        for ch in name
    ).strip()
    return cleaned or "download.bin"


class TransferTicketStore:
    """Short-lived in-memory download tickets (never embeds auth tokens in URLs)."""

    def __init__(self, *, max_tickets: int = 10_000) -> None:
        self._tickets: dict[str, tuple[str, float]] = {}
        self._max_tickets = max(64, max_tickets)

    def _purge(self, now: float) -> None:
        expired = [key for key, (_, exp) in self._tickets.items() if exp <= now]
        for key in expired:
            self._tickets.pop(key, None)
        if len(self._tickets) >= self._max_tickets:
            overflow = len(self._tickets) - self._max_tickets + 1
            oldest = sorted(self._tickets.items(), key=lambda item: item[1][1])[:overflow]
            for key, _ in oldest:
                self._tickets.pop(key, None)

    def issue(self, transfer_id: str, ttl_seconds: float) -> tuple[str, float]:
        now = time.monotonic()
        self._purge(now)
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (transfer_id, now + ttl_seconds)
        return ticket, ttl_seconds

    def validate(self, ticket: str, transfer_id: str) -> bool:
        now = time.monotonic()
        self._purge(now)
        entry = self._tickets.get(ticket)
        if entry is None:
            return False
        stored_id, expires_at = entry
        return stored_id == transfer_id and expires_at > now

    def clear(self) -> None:
        self._tickets.clear()


def _transfer_dict(row: Any, *, now: float | None = None) -> dict[str, Any]:
    current = now if now is not None else time.time()
    data = dict(row)
    expired = float(data["expires_at"]) <= current
    status = "EXPIRED" if expired and data["status"] != "EXPIRED" else data["status"]
    return {
        "id": data["id"],
        "sender_role": data["sender_role"],
        "sender_participant_id": data.get("sender_participant_id"),
        "name": data["name"],
        "kind": data["kind"],
        "size_bytes": int(data["size_bytes"]),
        "sha256": data["sha256"],
        "content_type": data.get("content_type"),
        "file_count": data.get("file_count"),
        "status": status,
        "message_id": data.get("message_id"),
        "conversation_id": data.get("conversation_id"),
        "created_at": data["created_at"],
        "expires_at": data["expires_at"],
        "expired": expired,
    }


async def prepare_transfer(
    db: Any,
    *,
    sender_role: str,
    sender_participant_id: str | None,
    name: str,
    kind: str,
    size_bytes: int,
    sha256: str,
    content_type: str | None = None,
    file_count: int | None = None,
    conversation_id: str | None = None,
    max_transfer_bytes: int,
    ttl_days: int,
) -> dict[str, Any]:
    clean_name = validate_transfer_name(name)
    clean_kind = kind.strip().lower()
    if clean_kind not in {"file", "folder"}:
        raise HubServiceError("E_TRANSFER_INVALID_KIND", "kind must be 'file' or 'folder'", status_code=422)
    if size_bytes <= 0:
        raise HubServiceError("E_TRANSFER_INVALID_SIZE", "size_bytes must be positive", status_code=422)
    if size_bytes > max_transfer_bytes:
        raise HubServiceError(
            "E_TRANSFER_TOO_LARGE",
            f"Transfer size {size_bytes} exceeds maximum {max_transfer_bytes} bytes",
            status_code=413,
        )
    clean_sha = validate_sha256(sha256)
    if ttl_days < 1:
        raise HubServiceError("E_TRANSFER_INVALID_TTL", "ttl_days must be at least 1", status_code=422)
    clean_content_type: str | None = None
    if content_type is not None and content_type.strip():
        candidate_ct = content_type.strip()
        if len(candidate_ct) > 128 or not _CONTENT_TYPE_RE.match(candidate_ct):
            raise HubServiceError(
                "E_TRANSFER_INVALID_CONTENT_TYPE",
                "content_type must be a valid MIME type",
                status_code=422,
            )
        clean_content_type = candidate_ct
    if clean_kind == "folder" and file_count is not None and file_count < 0:
        raise HubServiceError("E_TRANSFER_INVALID_COUNT", "file_count cannot be negative", status_code=422)

    transfer_id = str(uuid.uuid4())
    now = time.time()
    expires_at = now + ttl_days * 86_400
    relpath = f"{transfer_id}.bin"

    await db.execute(
        """
        INSERT INTO file_transfers (
            id, sender_role, sender_participant_id, name, kind, size_bytes, sha256,
            content_type, file_count, storage_relpath, status, conversation_id,
            created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PREPARED', ?, ?, ?)
        """,
        (
            transfer_id,
            sender_role,
            sender_participant_id,
            clean_name,
            clean_kind,
            int(size_bytes),
            clean_sha,
            clean_content_type,
            file_count,
            relpath,
            conversation_id,
            now,
            expires_at,
        ),
    )
    await db.commit()
    return {
        "transfer_id": transfer_id,
        "name": clean_name,
        "kind": clean_kind,
        "size_bytes": int(size_bytes),
        "sha256": clean_sha,
        "status": "PREPARED",
        "upload_url": f"/api/transfers/{transfer_id}/upload",
        "max_bytes": max_transfer_bytes,
        "expires_at": expires_at,
        "upload_command": (
            f'curl -fsS -X PUT -H "Authorization: Bearer $BRIDGE_TOKEN" '
            f'--data-binary "@<local_file_path>" "$BRIDGE_URL/api/transfers/{transfer_id}/upload"'
        ),
    }


async def stream_upload_transfer(
    db: Any,
    *,
    transfer_id: str,
    uploads_dir: Path,
    chunks: AsyncIterator[bytes],
    max_transfer_bytes: int,
    uploader_role: str | None = None,
    uploader_participant_id: str | None = None,
) -> dict[str, Any]:
    cur = await db.execute("SELECT * FROM file_transfers WHERE id = ?", (transfer_id,))
    row = await cur.fetchone()
    if row is None:
        raise HubServiceError("E_TRANSFER_NOT_FOUND", "Transfer not found", status_code=404)
    if uploader_role is not None and uploader_role != "master":
        owner_pid = row["sender_participant_id"]
        if owner_pid is not None and uploader_participant_id != owner_pid:
            raise HubServiceError(
                "E_TRANSFER_FORBIDDEN",
                "Only the transfer creator or Master can upload this transfer",
                status_code=403,
            )
        if owner_pid is None and row["sender_role"] != uploader_role:
            raise HubServiceError(
                "E_TRANSFER_FORBIDDEN",
                "Only the transfer creator or Master can upload this transfer",
                status_code=403,
            )
    now = time.time()
    if float(row["expires_at"]) <= now or row["status"] == "EXPIRED":
        raise HubServiceError("E_TRANSFER_EXPIRED", "Transfer has expired", status_code=410)
    if row["status"] != "PREPARED":
        raise HubServiceError(
            "E_TRANSFER_ALREADY_UPLOADED",
            f"Transfer is already in state '{row['status']}'",
            status_code=412,
        )

    expected_size = int(row["size_bytes"])
    expected_sha = row["sha256"]
    await asyncio.to_thread(uploads_dir.mkdir, parents=True, exist_ok=True)
    target_path = resolve_safe_blob_path(uploads_dir, str(row["storage_relpath"]))
    tmp_path = resolve_safe_blob_path(uploads_dir, f".tmp-{secrets.token_hex(16)}.bin")

    hasher = hashlib.sha256()
    received = 0
    handle = await asyncio.to_thread(tmp_path.open, "wb")
    try:
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                received += len(chunk)
                if received > max_transfer_bytes or received > expected_size:
                    raise HubServiceError(
                        "E_TRANSFER_SIZE_EXCEEDED",
                        f"Uploaded bytes exceed declared size ({expected_size})",
                        status_code=413,
                    )

                def _write_and_hash(data: bytes) -> None:
                    hasher.update(data)
                    handle.write(data)

                await asyncio.to_thread(_write_and_hash, chunk)
        finally:
            await asyncio.to_thread(handle.close)

        if received != expected_size:
            raise HubServiceError(
                "E_TRANSFER_SIZE_MISMATCH",
                f"Expected {expected_size} bytes, received {received}",
                status_code=400,
            )
        digest = hasher.hexdigest()
        if digest != expected_sha:
            raise HubServiceError(
                "E_TRANSFER_SHA256_MISMATCH",
                f"SHA-256 mismatch (expected {expected_sha}, got {digest})",
                status_code=400,
            )
        await asyncio.to_thread(os.replace, tmp_path, target_path)
    except Exception:
        await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
        raise

    finish_now = time.time()
    update_cur = await db.execute(
        """
        UPDATE file_transfers
        SET status = 'UPLOADED'
        WHERE id = ? AND status = 'PREPARED' AND expires_at > ?
        """,
        (transfer_id, finish_now),
    )
    await db.commit()
    if (update_cur.rowcount or 0) != 1:
        await asyncio.to_thread(target_path.unlink, missing_ok=True)
        cur_after = await db.execute("SELECT status, expires_at FROM file_transfers WHERE id = ?", (transfer_id,))
        after_row = await cur_after.fetchone()
        if after_row is None:
            raise HubServiceError("E_TRANSFER_NOT_FOUND", "Transfer not found", status_code=404)
        if float(after_row["expires_at"]) <= finish_now or after_row["status"] == "EXPIRED":
            raise HubServiceError("E_TRANSFER_EXPIRED", "Transfer expired during upload", status_code=410)
        raise HubServiceError(
            "E_TRANSFER_ALREADY_UPLOADED",
            f"Transfer is already in state '{after_row['status']}'",
            status_code=412,
        )
    cur = await db.execute("SELECT * FROM file_transfers WHERE id = ?", (transfer_id,))
    return _transfer_dict(await cur.fetchone(), now=finish_now)


def _sweep_stale_temp_blobs(uploads_dir: Path, cutoff: float) -> None:
    if not uploads_dir.is_dir():
        return
    try:
        for entry in uploads_dir.iterdir():
            if not entry.name.startswith(".tmp-") or not entry.name.endswith(".bin"):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


async def cleanup_expired_transfers(db: Any, *, uploads_dir: Path) -> int:
    now = time.time()
    rows = await db.execute_fetchall(
        "SELECT id, storage_relpath FROM file_transfers WHERE expires_at <= ? AND status <> 'EXPIRED'",
        (now,),
    )
    cleaned = 0
    for row in rows:
        try:
            path = resolve_safe_blob_path(uploads_dir, row["storage_relpath"])
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except Exception:
            pass
        await db.execute(
            "UPDATE file_transfers SET status = 'EXPIRED' WHERE id = ?",
            (row["id"],),
        )
        cleaned += 1
    if cleaned:
        await db.commit()
    await asyncio.to_thread(_sweep_stale_temp_blobs, uploads_dir, now - 3600.0)
    return cleaned


async def list_transfers(
    db: Any,
    *,
    uploads_dir: Path,
    conversation_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    await cleanup_expired_transfers(db, uploads_dir=uploads_dir)
    now = time.time()
    clamped = max(1, min(limit, 500))
    if conversation_id:
        rows = await db.execute_fetchall(
            """
            SELECT * FROM file_transfers
            WHERE conversation_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (conversation_id, clamped),
        )
    else:
        rows = await db.execute_fetchall(
            """
            SELECT * FROM file_transfers
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (clamped,),
        )
    return [_transfer_dict(row, now=now) for row in rows]


async def get_transfer_details(
    db: Any,
    *,
    transfer_id: str,
    uploads_dir: Path,
) -> dict[str, Any]:
    await cleanup_expired_transfers(db, uploads_dir=uploads_dir)
    cur = await db.execute("SELECT * FROM file_transfers WHERE id = ?", (transfer_id,))
    row = await cur.fetchone()
    if row is None:
        raise HubServiceError("E_TRANSFER_NOT_FOUND", "Transfer not found", status_code=404)
    receipts = await db.execute_fetchall(
        """
        SELECT reader_key, participant_id, first_fetched_at, fetch_count
        FROM file_transfer_receipts
        WHERE transfer_id = ?
        ORDER BY first_fetched_at ASC
        """,
        (transfer_id,),
    )
    info = _transfer_dict(row)
    info["receipts"] = [dict(r) for r in receipts]
    return info


async def record_transfer_fetch(
    db: Any,
    *,
    transfer_id: str,
    reader_key: str,
    participant_id: str | None,
) -> None:
    now = time.time()
    await db.execute(
        """
        INSERT INTO file_transfer_receipts (transfer_id, reader_key, participant_id, first_fetched_at, fetch_count)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT(transfer_id, reader_key) DO UPDATE SET fetch_count = fetch_count + 1
        """,
        (transfer_id, reader_key, participant_id, now),
    )
    await db.commit()
