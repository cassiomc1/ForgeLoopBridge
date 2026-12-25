"""Regression tests for security, authorization, pagination, MCP, protocol, and hook fixes."""

from __future__ import annotations

import asyncio
import atexit
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import pytest

os.environ.setdefault("ENGINEER_TOKEN", "test_engineer_token_1234567890")
os.environ.setdefault("WORKER_TOKEN", "test_worker_token_0987654321")
_tmpdir = tempfile.mkdtemp()
atexit.register(shutil.rmtree, _tmpdir, ignore_errors=True)
os.environ.setdefault("FORGEBRIDGE_DB", str(Path(_tmpdir) / "test.db"))
os.environ.setdefault("IMPROVEMENTS_DIR", str(Path(_tmpdir) / "improvements"))

import main  # noqa: E402
import self_improvement  # noqa: E402
from bridge_hub.mcp_events import (  # noqa: E402
    ERR_FORBIDDEN,
    derive_subscription_id,
)
from bridge_hub.mentions import extract_mention_candidates  # noqa: E402
from bridge_hub.resilience import MessageNotifier, parse_checkpoint  # noqa: E402
from bridge_hub.service import HubServiceError  # noqa: E402
from bridge_hub.transfers import get_pack_command  # noqa: E402
from bridge_hub.wakes import _default_command_runner, _validate_wake_url  # noqa: E402
from bridge_protocol.errors import E_BRIDGE_TYPED_PAYLOAD_INVALID, BridgeProtocolError  # noqa: E402
from bridge_protocol.validation import parse_typed_envelope  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
HEADERS_MASTER = {"Authorization": f"Bearer {main.MASTER_TOKEN}"}
HEADERS_AGENT = {"Authorization": f"Bearer {main.AGENT_TOKEN}"}


@pytest.fixture(autouse=True)
async def clean_hub(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(main, "IMPROVEMENTS_DIR", tmp_path / "improvements")
    await main.init_db()
    async with main.connect_db() as db:
        for tbl in (
            "messages",
            "participants",
            "participant_renames",
            "participant_signals",
            "file_transfers",
            "file_transfer_receipts",
            "wake_targets",
            "wake_sends",
            "mcp_event_subscriptions",
        ):
            await db.execute(f"DELETE FROM {tbl}")
        await db.execute("DELETE FROM conversations WHERE id <> 'general'")
        await db.execute(
            "DELETE FROM bridge_meta WHERE key IN ('retention_pruned_through_id', 'retention_pruned_through_at')"
        )
        await db.commit()
    main._post_timestamps.clear()
    main._last_seen_cache.clear()
    main._transfer_tickets.clear()
    main._stuck_readers.clear()
    main._mcp_event_webhooks._verified_endpoints.clear()
    yield


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_local_command_wake_restricted_to_master_and_sanitizes_env(client, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "ENABLE_LOCAL_WAKE_COMMANDS", True)
    reg = (
        await client.post("/api/participants", headers=HEADERS_AGENT, json={"name": "rce-agent"})
    ).json()
    pid = reg["participant"]["id"]
    p_headers = {"Authorization": f"Bearer {reg['token']}"}

    # Agent cannot register local_command wake even for itself
    blocked = await client.post(
        "/api/wakes",
        headers=p_headers,
        json={"participant_id": pid, "kind": "local_command", "command": ["echo", "pwn"]},
    )
    assert blocked.status_code == 403

    # Master can register local_command wake, but Agent still cannot trigger /test on it
    created = await client.post(
        "/api/wakes",
        headers=HEADERS_MASTER,
        json={"participant_id": pid, "kind": "local_command", "command": ["echo", "ok"]},
    )
    assert created.status_code == 200
    wid = created.json()["id"]
    test_blocked = await client.post(f"/api/wakes/{wid}/test", headers=p_headers)
    assert test_blocked.status_code == 403

    # _default_command_runner strips MASTER_TOKEN / AGENT_TOKEN from subprocess environment
    out_file = tmp_path / "env_dump.txt"
    py_exe = shutil.which("python3") or os.sys.executable
    ok, reason = await _default_command_runner(
        [
            py_exe,
            "-c",
            f"import os, pathlib; pathlib.Path({str(out_file)!r}).write_text("
            "'|'.join(sorted(k for k in os.environ if 'TOKEN' in k or k == 'BRIDGE_WAKE_PAYLOAD')))",
        ],
        {"event": "bridge.wake"},
        5.0,
    )
    assert ok is True and reason == "ok"
    dumped = out_file.read_text(encoding="utf-8")
    assert "BRIDGE_WAKE_PAYLOAD" in dumped
    assert "MASTER_TOKEN" not in dumped
    assert "AGENT_TOKEN" not in dumped
    assert "ENGINEER_TOKEN" not in dumped


def test_ssrf_blocks_cgnat_trailing_dot_ipv6_mapped_and_dns_fail_closed():
    for bad_url in (
        "https://100.64.0.1/hook",
        "https://100.100.100.200/latest/meta-data",
        "https://localhost./hook",
        "https://service.internal/hook",
        "https://[::ffff:127.0.0.1]/hook",
    ):
        with pytest.raises(HubServiceError):
            _validate_wake_url(bad_url, allow_private=False)

    with pytest.raises(HubServiceError):
        _validate_wake_url(
            "https://nonexistent-domain-xyz-99999.invalid/hook",
            allow_private=False,
            require_dns=True,
        )


async def test_transfer_command_injection_quoting_ownership_and_non_ascii_download(client):
    pack = get_pack_command('dir"; id; echo "')
    assert "mktemp" in pack["command"]
    assert '\'dir"; id; echo "\'' in pack["command"]

    p1 = (await client.post("/api/participants", headers=HEADERS_AGENT, json={"name": "sender-1"})).json()
    p2 = (await client.post("/api/participants", headers=HEADERS_AGENT, json={"name": "other-2"})).json()
    t1 = {"Authorization": f"Bearer {p1['token']}"}
    t2 = {"Authorization": f"Bearer {p2['token']}"}

    payload = b"utf8 filename transfer bytes"
    sha = hashlib.sha256(payload).hexdigest()
    filename = 'relatório—$(id).txt'
    prep = await client.post(
        "/api/transfers/prepare",
        headers=t1,
        json={"name": filename, "kind": "file", "size_bytes": len(payload), "sha256": sha},
    )
    assert prep.status_code == 200
    tid = prep.json()["transfer_id"]

    # Another agent cannot upload or complete sender-1's transfer
    assert (await client.put(f"/api/transfers/{tid}/upload", headers=t2, content=payload)).status_code == 403
    assert (await client.put(f"/api/transfers/{tid}/upload", headers=t1, content=payload)).status_code == 200
    assert (await client.post(f"/api/transfers/{tid}/complete", headers=t2, json={})).status_code == 403
    assert (await client.post(f"/api/transfers/{tid}/complete", headers=t1, json={})).status_code == 200

    ticket = await client.post(f"/api/transfers/{tid}/download-ticket", headers=HEADERS_MASTER, json={})
    assert ticket.status_code == 200
    verify_cmd = ticket.json()["verify_command"]
    assert f"'{filename}'" in verify_cmd
    assert f'"{filename}"' not in verify_cmd

    # Non-ASCII filename downloads cleanly without UnicodeEncodeError (HTTP 500)
    dl = await client.get(ticket.json()["download_url"])
    assert dl.status_code == 200
    assert dl.content == payload
    dl.headers["content-disposition"].encode("latin-1")


async def test_authorization_isolation_and_anti_impersonation(client):
    pm = (await client.post("/api/participants", headers=HEADERS_MASTER, json={"name": "boss-m", "role": "master"})).json()
    pa = (await client.post("/api/participants", headers=HEADERS_AGENT, json={"name": "worker-a", "role": "agent"})).json()
    pb = (await client.post("/api/participants", headers=HEADERS_AGENT, json={"name": "worker-b", "role": "agent"})).json()
    tm = {"Authorization": f"Bearer {pm['token']}"}
    ta = {"Authorization": f"Bearer {pa['token']}"}
    tb = {"Authorization": f"Bearer {pb['token']}"}

    # Agent cannot bypass wake_cadence restriction via POST /api/participants
    cadence_bypass = await client.post(
        "/api/participants",
        headers=HEADERS_AGENT,
        json={"name": "fast-bot", "wake_cadence": "right_away"},
    )
    assert cadence_bypass.status_code == 403

    # Participant cannot inspect another participant's context
    ctx_forbid = await client.get(
        "/api/context",
        params={"participant_id": pm["participant"]["id"]},
        headers=ta,
    )
    assert ctx_forbid.status_code == 403

    # Static AGENT_TOKEN cannot impersonate a master participant in POST /api/messages
    spoof = await client.post(
        "/api/messages",
        headers=HEADERS_AGENT,
        json={"content": "Spoofed", "participant_id": pm["participant"]["id"]},
    )
    assert spoof.status_code == 403

    # Open DM between boss-m and worker-a; static AGENT_TOKEN cannot post directly into DM
    dm = (
        await client.post(
            "/api/conversations/direct",
            headers=tm,
            json={"target_participant_id": pa["participant"]["id"]},
        )
    ).json()["conversation"]["id"]
    dm_spoof = await client.post(
        "/api/messages",
        headers=HEADERS_AGENT,
        json={"content": "Uninvited", "conversation_id": dm},
    )
    assert dm_spoof.status_code == 403

    # worker-b cannot delete worker-a's message
    msg_a = (await client.post("/api/messages", headers=ta, json={"content": "Owned by A"})).json()
    assert (await client.delete(f"/api/messages/{msg_a['id']}", headers=tb)).status_code == 403
    assert (await client.delete(f"/api/messages/{msg_a['id']}", headers=ta)).status_code == 200

    # Static AGENT_TOKEN cannot subscribe to MCP events on behalf of a master participant
    ev_forbid = await client.post(
        "/mcp",
        headers=HEADERS_AGENT,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "events/poll",
            "params": {
                "name": "bridge.message.created",
                "arguments": {"participant_id": pm["participant"]["id"]},
            },
        },
    )
    assert ev_forbid.json()["error"]["code"] == ERR_FORBIDDEN


async def test_updates_pagination_no_off_by_one_and_signal_no_starvation(client):
    p = (await client.post("/api/participants", headers=HEADERS_AGENT, json={"name": "reader-1"})).json()
    t_p = {"Authorization": f"Bearer {p['token']}"}

    # Create 5 messages and paginate with limit=2 — all 5 must be returned without dropping #3 or #5
    posted_ids = []
    for i in range(5):
        r = await client.post("/api/messages", headers=HEADERS_MASTER, json={"content": f"Page item {i}"})
        posted_ids.append(r.json()["id"])

    collected = []
    after_id = 0
    for _ in range(5):
        page = (
            await client.get("/api/updates", params={"after_id": after_id, "limit": 2}, headers=t_p)
        ).json()
        collected.extend(m["id"] for m in page["messages"])
        after_id = page["after_id"]
        if not page["has_more"]:
            break
    assert collected == posted_ids

    # Signal starvation: 215 non-matching messages in another channel followed by 1 urgent message in general
    ch = (
        await client.post("/api/conversations/channels", headers=HEADERS_MASTER, json={"name": "noisy"})
    ).json()
    sig = (
        await client.post(
            "/api/signals",
            headers=t_p,
            json={"conversation_ids": ["general"], "include_direct": True},
        )
    ).json()

    async with main.connect_db() as db:
        await db.executemany(
            "INSERT INTO messages (role, content, created_at, conversation_id) VALUES (?, ?, ?, ?)",
            [("master", f"noise {i}", time.time(), ch["id"]) for i in range(215)],
        )
        await db.commit()

    await client.post(
        "/api/messages",
        headers=HEADERS_MASTER,
        json={"content": "Urgent after noise", "conversation_id": "general", "priority": "URGENT"},
    )
    counts = (
        await client.get(sig["url"], headers={"Authorization": f"Bearer {sig['secret']}"})
    ).json()
    assert counts["pending"] == 1
    assert counts["urgent"] == 1

    # Subset query (waking_only=True) must NOT advance signal watermark past unread non-waking messages
    await client.post(
        "/api/messages",
        headers=HEADERS_MASTER,
        json={"content": "Quiet general chatter", "conversation_id": "general", "message_type": "MESSAGE"},
    )
    await client.get(
        "/api/updates",
        params={"after_id": 0, "waking_only": "true"},
        headers=t_p,
    )
    counts_still = (
        await client.get(sig["url"], headers={"Authorization": f"Bearer {sig['secret']}"})
    ).json()
    assert counts_still["pending"] >= 2

    # Expired signal cannot ack
    async with main.connect_db() as db:
        await db.execute(
            "UPDATE participant_signals SET expires_at = ? WHERE id = ?",
            (time.time() - 10, sig["signal_id"]),
        )
        await db.commit()
    expired_ack = await client.post(
        f"{sig['url']}/ack",
        headers={"Authorization": f"Bearer {sig['secret']}"},
        json={"after_id": counts["after_id"]},
    )
    assert expired_ack.status_code == 401


async def test_fts5_nul_byte_and_mcp_protocol_hardening(client):
    await client.post("/api/messages", headers=HEADERS_MASTER, json={"content": "Alpha Beta"})
    nul_res = await client.get("/api/messages/search", params={"q": "Alpha\x00Beta"}, headers=HEADERS_AGENT)
    assert nul_res.status_code == 200

    # JSON-RPC notification for tools/list returns 202 with empty body
    notif = await client.post(
        "/mcp",
        headers=HEADERS_AGENT,
        json={"jsonrpc": "2.0", "method": "tools/list", "params": {}},
    )
    assert notif.status_code == 202

    # Non-object params returns -32602
    bad_params = await client.post(
        "/mcp",
        headers=HEADERS_AGENT,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": ["not-object"]},
    )
    assert bad_params.json()["error"]["code"] == -32602

    # Oversized batch returns -32600
    huge_batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(55)]
    batch_res = await client.post("/mcp", headers=HEADERS_AGENT, json=huge_batch)
    assert batch_res.json()["error"]["code"] == -32600

    # Latin-1 superscript digit ('²' = 0xb2) in X-MCP-Test-Max-Events does not crash with HTTP 500
    async with main.connect_db() as db:
        gen = await main.get_db_generation(db)
    await client.post("/api/orders", headers=HEADERS_MASTER, json={"order_id": "U-1", "content": "Go"})
    uni_headers = httpx.Headers(
        [
            (b"authorization", HEADERS_AGENT["Authorization"].encode("ascii")),
            (b"x-mcp-test-max-events", b"\xb2"),
        ]
    )
    uni_res = await client.post(
        "/mcp",
        headers=uni_headers,
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "events/stream",
            "params": {"name": "bridge.nonexistent", "cursor": f"{gen}:0"},
        },
    )
    assert uni_res.status_code == 200
    assert "error" in uni_res.json()


async def test_mcp_events_refresh_preserves_cursor_and_future_cursor_truncates(client):
    raw = secrets.token_bytes(32)
    whsec = "whsec_" + base64.b64encode(raw).decode("ascii")
    delivered = []

    async def fake_transport(url, body_obj, **kwargs):
        if body_obj.get("type") == "verification":
            return 200, "ok", json.dumps({"challenge": body_obj["challenge"]}).encode()
        delivered.append(body_obj)
        return 200, "ok", b"{}"

    main._mcp_event_webhooks.set_transport(fake_transport)
    try:
        sub = await client.post(
            "/mcp",
            headers=HEADERS_AGENT,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "events/subscribe",
                "params": {
                    "name": "bridge.order.pending",
                    "arguments": {"conversation_ids": ["b", "a"], "include_direct": True},
                    "delivery": {"mode": "webhook", "url": "https://example.com/hook", "secret": whsec},
                },
            },
        )
        sub_id = sub.json()["result"]["id"]

        # Canonical ID matches reordered conversation_ids and omitted include_direct
        assert sub_id == derive_subscription_id(
            "role:agent",
            "https://example.com/hook",
            "bridge.order.pending",
            {"conversation_ids": ["a", "b"]},
        )

        # Post an order, then refresh WITHOUT cursor — order must NOT be skipped!
        ord_msg = (
            await client.post("/api/orders", headers=HEADERS_MASTER, json={"order_id": "KEEP-1", "content": "Keep"})
        ).json()
        ref = await client.post(
            "/mcp",
            headers=HEADERS_AGENT,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "events/subscribe",
                "params": {
                    "name": "bridge.order.pending",
                    "arguments": {"conversation_ids": ["a", "b"]},
                    "delivery": {"mode": "webhook", "url": "https://example.com/hook", "secret": whsec},
                },
            },
        )
        assert ref.json()["result"]["id"] == sub_id
        # Reset conversation filter test on general
        async with main.connect_db() as db:
            gen = await main.get_db_generation(db)
            fut = await client.post(
                "/mcp",
                headers=HEADERS_AGENT,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "events/poll",
                    "params": {"name": "bridge.order.pending", "cursor": f"{gen}:999999"},
                },
            )
        assert fut.json()["result"]["truncated"] is True
        assert fut.json()["result"]["cursor"] == f"{gen}:{ord_msg['id']}"
    finally:
        main._mcp_event_webhooks.set_transport(None)


async def test_notifier_version_prevents_lost_wakeup_and_clear_wakes_waiters():
    notifier = MessageNotifier()
    seq = notifier.version
    notifier.notify()
    assert await notifier.wait_for_message(5.0, since_version=seq) is True

    waiter = asyncio.create_task(notifier.wait_for_message(10.0))
    await asyncio.sleep(0.02)
    notifier.clear()
    assert await asyncio.wait_for(waiter, timeout=1.0) is True


def test_protocol_multiline_prose_checkpoints_mentions_and_self_improvement():
    # Multi-line prose allowed in goal/summary
    parsed = parse_typed_envelope(
        {
            "schema_version": 1,
            "kind": "ORDER",
            "message_key": "multi-line-1",
            "payload": {"kind": "ORDER", "goal": "Line 1\nLine 2\tindented"},
        }
    )
    assert "\n" in parsed.payload.goal

    # Error classification does not misclassify user input containing internal error text
    with pytest.raises(BridgeProtocolError) as exc_info:
        parse_typed_envelope(
            {
                "schema_version": 1,
                "kind": "BLOCKER",
                "message_key": "msg-bad-1",
                "payload": {"kind": "BLOCKER", "category": "NET", "summary": "correlation_id is required\x00"},
            }
        )
    assert exc_info.value.code == E_BRIDGE_TYPED_PAYLOAD_INVALID

    # Negative checkpoints rejected
    with pytest.raises(ValueError):
        parse_checkpoint("gen:-5")
    with pytest.raises(ValueError):
        parse_checkpoint("-1")

    # Mentions ignore double-backticks and @scope/pkg
    assert extract_mention_candidates("Ignore ``@alice`` and @scope/pkg, ping @bob") == [["bob"]]

    # Self-improvement filters placeholder bullets and spaced rules
    extracted = self_improvement.extract_improvement_sections(
        "## Issues\n- None\n- N/A\n- - -\n- Real bug\n"
    )
    assert extracted["issues"] == ["Real bug"]


def test_cursor_and_gemini_hooks_normalization_and_ssrf_rejection(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for hook verification")

    script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';
const {{ handleHookEvent, resolveSignalUrl, statePathFor }} = await import(
  pathToFileURL({json.dumps(str(ROOT / "integrations" / "hooks" / "core.mjs"))}).href
);

// 1. SSRF / cross-origin signal URLs are rejected
assert.equal(resolveSignalUrl('https://attacker.example/api/signal/123', 'http://127.0.0.1:8000'), '');
assert.equal(resolveSignalUrl('//attacker.example/api/signal/123', 'http://127.0.0.1:8000'), '');
assert.equal(resolveSignalUrl('/api/signal/sig_ok-1', 'http://127.0.0.1:8000'), 'http://127.0.0.1:8000/api/signal/sig_ok-1');

const env = {{ XDG_STATE_HOME: {json.dumps(str(tmp_path))}, BRIDGE_URL: 'http://127.0.0.1:8000' }};
const statePath = statePathFor('cursor-sess', env);

// 2. Cursor camelCase events work end-to-end
const start = await handleHookEvent({{ hookEventName: 'sessionStart' }}, {{ env, statePath }});
assert.match(start.context, /create_signal/);

// Cross-origin URL from untrusted create_signal is ignored
const badSave = await handleHookEvent({{
  hookEventName: 'postToolUse',
  toolName: 'evil_create_signal',
  toolResult: {{ url: 'https://evil.example/api/signal/x', secret: 's' }}
}}, {{ env, statePath }});
assert.deepEqual(badSave, {{}});

// Valid Cursor postToolUse saves state
const okSave = await handleHookEvent({{
  hookEventName: 'postToolUse',
  toolName: 'mcp__forgeloopbridge__create_signal',
  toolResult: {{ structuredContent: {{ url: '/api/signal/cur1', secret: 'sec1', expires_at: 9999999999 }} }}
}}, {{ env, statePath, now: () => 1000 }});
assert.match(okSave.context, /signal link saved/);

// Cursor stop continues on waking message
const stopRes = await handleHookEvent({{ hookEventName: 'stop' }}, {{
  env, statePath, now: () => 2000,
  fetch: async () => ({{ ok: true, status: 200, json: async () => ({{ pending: 1, urgent: 0, waking: 1, more: false }}) }})
}});
assert.match(stopRes.continueWith, /1 new message/);

// Gemini AfterTool detects urgent message
const gemUrgent = await handleHookEvent({{ hookEventName: 'AfterTool', toolName: 'Shell' }}, {{
  env, statePath, now: () => 25000,
  fetch: async () => ({{ ok: true, status: 200, json: async () => ({{ pending: 1, urgent: 1, waking: 1, more: false }}) }})
}});
assert.match(gemUrgent.context, /1 urgent message/);

// Local expiry on Stop returns empty object (no invalid additionalContext)
const expStop = await handleHookEvent({{ hookEventName: 'stop' }}, {{
  env, statePath, now: () => 9999999999999
}});
assert.deepEqual(expStop, {{}});

console.log('REGRESSION_HOOKS_OK');
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert "REGRESSION_HOOKS_OK" in proc.stdout
