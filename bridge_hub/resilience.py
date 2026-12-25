"""Resilience primitives: long-poll message notifier, stuck-reader tracker, and cursor formatting."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("bridge.resilience")


class MessageNotifier:
    """In-memory pub/sub notifier for long-polling readers."""

    def __init__(self) -> None:
        self._waiters: set[asyncio.Event] = set()
        self._version: int = 0

    @property
    def version(self) -> int:
        return self._version

    def notify(self) -> None:
        self._version += 1
        for waiter in list(self._waiters):
            waiter.set()

    def clear(self) -> None:
        self.notify()
        self._waiters.clear()

    async def wait_for_message(
        self,
        timeout: float,
        request: Any = None,
        *,
        since_version: int | None = None,
    ) -> bool:
        """Wait up to ``timeout`` seconds for a new message notification.

        Returns True if notified, False on timeout or client disconnect.
        """
        if since_version is not None and self._version != since_version:
            return True
        if timeout <= 0:
            return False
        event = asyncio.Event()
        self._waiters.add(event)
        if since_version is not None and self._version != since_version:
            self._waiters.discard(event)
            return True
        deadline = time.monotonic() + timeout
        try:
            while not event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                if request is not None and hasattr(request, "is_disconnected"):
                    if await request.is_disconnected():
                        return False
                    step = min(remaining, 1.0)
                else:
                    step = remaining
                try:
                    await asyncio.wait_for(event.wait(), timeout=step)
                    return True
                except TimeoutError:
                    continue
            return True
        finally:
            self._waiters.discard(event)


@dataclass
class _ReaderState:
    checkpoint: str
    polls: int
    reported: bool
    first_seen_at: float
    last_seen_at: float
    plugin: str | None = None


class StuckReadersTracker:
    """Detect readers polling the same checkpoint repeatedly while messages wait."""

    def __init__(
        self,
        threshold: int = 5,
        *,
        stale_seconds: float = 600.0,
        max_readers: int = 2048,
    ) -> None:
        self.threshold = max(2, threshold)
        self.stale_seconds = max(30.0, stale_seconds)
        self.max_readers = max(64, max_readers)
        self._readers: dict[str, _ReaderState] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.stale_seconds
        stale_keys = [k for k, st in self._readers.items() if st.last_seen_at < cutoff]
        for key in stale_keys:
            self._readers.pop(key, None)
        if len(self._readers) > self.max_readers:
            overflow = len(self._readers) - self.max_readers
            oldest = sorted(self._readers.items(), key=lambda item: item[1].last_seen_at)[:overflow]
            for key, _ in oldest:
                self._readers.pop(key, None)

    def observe(
        self,
        reader_key: str,
        checkpoint: str,
        waiting_count: int,
        plugin: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        self._prune(now)
        if waiting_count <= 0:
            self._readers.pop(reader_key, None)
            return None

        state = self._readers.get(reader_key)
        if state is None or state.checkpoint != checkpoint:
            self._readers[reader_key] = _ReaderState(
                checkpoint=checkpoint,
                polls=1,
                reported=False,
                first_seen_at=now,
                last_seen_at=now,
                plugin=plugin,
            )
            return None

        state.polls += 1
        state.last_seen_at = now
        if plugin is not None:
            state.plugin = plugin

        if state.polls < self.threshold:
            return None

        newly_reported = not state.reported
        state.reported = True
        alert = {
            "reader_key": reader_key,
            "checkpoint": state.checkpoint,
            "polls": state.polls,
            "plugin": state.plugin,
            "first_seen_at": state.first_seen_at,
            "last_seen_at": state.last_seen_at,
        }
        if newly_reported:
            logger.warning(
                "Stuck reader detected: %s polled checkpoint %s %d times with pending messages",
                reader_key,
                checkpoint,
                state.polls,
            )
        return alert

    def list_stuck(self) -> list[dict[str, Any]]:
        self._prune(time.time())
        return [
            {
                "reader_key": key,
                "checkpoint": state.checkpoint,
                "polls": state.polls,
                "plugin": state.plugin,
                "first_seen_at": state.first_seen_at,
                "last_seen_at": state.last_seen_at,
            }
            for key, state in self._readers.items()
            if state.reported
        ]

    def clear(self) -> None:
        self._readers.clear()


def format_checkpoint(generation: str, after_id: int) -> str:
    return f"{generation}:{max(0, int(after_id))}"


def parse_checkpoint(checkpoint: str | None) -> tuple[str | None, int]:
    """Parse ``<generation>:<after_id>`` or integer string into ``(generation, after_id)``."""
    if not checkpoint:
        return None, 0
    raw = checkpoint.strip()
    if ":" in raw:
        gen_part, _, id_part = raw.partition(":")
        gen_clean = gen_part.strip()
        id_clean = id_part.strip()
        if not gen_clean:
            raise ValueError("checkpoint generation prefix cannot be empty")
        if not id_clean or not id_clean.isascii() or not id_clean.isdigit():
            raise ValueError("checkpoint message id must be a non-negative integer")
        return gen_clean, int(id_clean)
    if not raw.isascii() or not raw.isdigit():
        raise ValueError("checkpoint must be a non-negative integer or '<generation>:<id>'")
    return None, int(raw)
