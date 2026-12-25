"""Zero-dependency stdio-to-Streamable-HTTP MCP proxy for ForgeLoopBridge.

Installed as the ``forgeloopbridge-mcp`` console script so stdio MCP hosts and
policy engines (such as HOL Guard) can launch a dedicated executable basename.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_stdout_lock = threading.Lock()
_active_streams_lock = threading.Lock()
_active_streams: dict[Any, dict[str, Any]] = {}
_DEFAULT_URLOPEN = urllib.request.urlopen


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization header when redirecting across origins or downgrading scheme."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_p = urllib.parse.urlsplit(req.full_url)
        new_p = urllib.parse.urlsplit(new_req.full_url)
        same_origin = (
            old_p.scheme == new_p.scheme
            and old_p.hostname == new_p.hostname
            and old_p.port == new_p.port
        )
        if not same_origin:
            new_req.remove_header("Authorization")
        return new_req


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    if urllib.request.urlopen is not _DEFAULT_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    return _SAFE_OPENER.open(req, timeout=timeout)


def _is_valid_req_id(val: Any) -> bool:
    return isinstance(val, (str, int, float)) and not isinstance(val, bool)


def _close_response(resp_obj: Any) -> None:
    if resp_obj is None:
        return
    try:
        raw_fp = getattr(resp_obj, "fp", None)
        raw_sock = getattr(getattr(raw_fp, "raw", None), "_sock", None)
        if raw_sock is not None and hasattr(raw_sock, "shutdown"):
            raw_sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        resp_obj.close()
    except Exception:
        pass


def _close_stream_once(stream: dict[str, Any] | None) -> None:
    if stream is None:
        return
    with _active_streams_lock:
        if stream.get("closed"):
            return
        resp_obj = stream.get("response")
        if resp_obj is None:
            return
        stream["closed"] = True
    _close_response(resp_obj)
def _write_stdout(line: str) -> None:
    with _stdout_lock:
        sys.stdout.write(line.rstrip("\n") + "\n")
        sys.stdout.flush()


def _format_http_error_line(req_id: Any, code: int, err_body: str) -> str:
    try:
        parsed = json.loads(err_body)
        if isinstance(parsed, dict) and parsed.get("jsonrpc") == "2.0" and "error" in parsed:
            if parsed.get("id") is None and req_id is not None:
                parsed["id"] = req_id
            return json.dumps(parsed)
    except Exception:
        pass
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": f"HTTP {code}: {err_body}"},
        }
    )


def _run_stream_request(
    mcp_url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    req_id: Any,
    stream: dict[str, Any],
) -> None:
    stream_headers = dict(headers)
    stream_headers["Accept"] = "text/event-stream, application/json"
    params = payload.get("params")
    if isinstance(params, dict) and isinstance(params.get("name"), str):
        stream_headers["Mcp-Name"] = params["name"]

    req = urllib.request.Request(
        mcp_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=stream_headers,
        method="POST",
    )
    resp = None
    try:
        with _active_streams_lock:
            if _active_streams.get(req_id) is not stream:
                return
        resp = _urlopen(req, timeout=300)
        with _active_streams_lock:
            if _active_streams.get(req_id) is not stream:
                return
            stream["response"] = resp
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" in ctype:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                with _active_streams_lock:
                    active = _active_streams.get(req_id) is stream
                if not active:
                    break
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if data_str:
                        _write_stdout(data_str)
        else:
            body = resp.read().decode("utf-8").strip()
            with _active_streams_lock:
                active = _active_streams.get(req_id) is stream
            if active and body:
                _write_stdout(body)
    except urllib.error.HTTPError as exc:
        resp = exc
        err_body = exc.read().decode("utf-8", errors="replace")
        with _active_streams_lock:
            active = _active_streams.get(req_id) is stream
        if active and req_id is not None:
            _write_stdout(_format_http_error_line(req_id, exc.code, err_body))
    except Exception as exc:
        with _active_streams_lock:
            active = _active_streams.get(req_id) is stream
        if active and req_id is not None:
            err = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
            _write_stdout(json.dumps(err))
    finally:
        with _active_streams_lock:
            if _active_streams.get(req_id) is stream:
                _active_streams.pop(req_id)
            if stream.get("response") is None and resp is not None:
                stream["response"] = resp
        _close_stream_once(stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="forgeloopbridge-mcp",
        description="Stdio-to-Streamable-HTTP MCP proxy for ForgeLoopBridge.",
    )
    parser.add_argument(
        "--url",
        default=os.getenv("BRIDGE_URL", "http://localhost:8000"),
        help="Base URL of the ForgeLoopBridge server (default: $BRIDGE_URL or http://localhost:8000)",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Bearer token (defaults to $BRIDGE_TOKEN, $AGENT_TOKEN, or $MASTER_TOKEN)",
    )
    args = parser.parse_args(argv)

    bridge_url = (args.url or "http://localhost:8000").rstrip("/")
    parsed_url = urllib.parse.urlsplit(bridge_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        sys.stderr.write("BRIDGE_URL must be an http:// or https:// URL with a hostname.\n")
        return 1

    token = (
        args.token
        or os.getenv("BRIDGE_TOKEN")
        or os.getenv("AGENT_TOKEN")
        or os.getenv("MASTER_TOKEN")
        or ""
    )
    if not token:
        sys.stderr.write("BRIDGE_TOKEN (or AGENT_TOKEN / MASTER_TOKEN) must be set.\n")
        return 1

    mcp_url = f"{bridge_url}/mcp"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }

    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            _write_stdout(json.dumps(err))
            continue

        if isinstance(payload, dict):
            method = payload.get("method")
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

            if method == "notifications/cancelled":
                target_id = params.get("requestId")
                if not _is_valid_req_id(target_id):
                    continue
                with _active_streams_lock:
                    stream = _active_streams.pop(target_id, None)
                _close_stream_once(stream)
                continue

            if method == "events/stream":
                req_id = payload.get("id")
                if not _is_valid_req_id(req_id):
                    _write_stdout(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {
                                    "code": -32600,
                                    "message": "events/stream requires a scalar string or numeric id",
                                },
                            }
                        )
                    )
                    continue
                # Register a distinct pending stream so cancellation cannot be lost.
                stream = {"response": None}
                with _active_streams_lock:
                    old_stream = _active_streams.get(req_id)
                    _active_streams[req_id] = stream
                _close_stream_once(old_stream)
                t = threading.Thread(
                    target=_run_stream_request,
                    args=(mcp_url, headers, payload, req_id, stream),
                    daemon=True,
                )
                t.start()
                continue

        req_headers = dict(headers)
        if isinstance(payload, dict):
            params = payload.get("params")
            if isinstance(params, dict) and isinstance(params.get("name"), str):
                req_headers["Mcp-Name"] = params["name"]

        req = urllib.request.Request(
            mcp_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        try:
            with _urlopen(req, timeout=130) as resp:
                body = resp.read().decode("utf-8").strip()
                if body:
                    _write_stdout(body)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                exc.close()
            except Exception:
                pass
            if isinstance(payload, list):
                batch_errs = [
                    json.loads(_format_http_error_line(item.get("id"), exc.code, err_body))
                    for item in payload
                    if isinstance(item, dict) and item.get("id") is not None
                ]
                if batch_errs:
                    _write_stdout(json.dumps(batch_errs))
            else:
                req_id = payload.get("id") if isinstance(payload, dict) else None
                if req_id is not None:
                    _write_stdout(_format_http_error_line(req_id, exc.code, err_body))
        except Exception as exc:
            if isinstance(payload, list):
                batch_errs = [
                    {"jsonrpc": "2.0", "id": item.get("id"), "error": {"code": -32000, "message": str(exc)}}
                    for item in payload
                    if isinstance(item, dict) and item.get("id") is not None
                ]
                if batch_errs:
                    _write_stdout(json.dumps(batch_errs))
            else:
                req_id = payload.get("id") if isinstance(payload, dict) else None
                if req_id is not None:
                    err = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
                    _write_stdout(json.dumps(err))
    return 0


def cli() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    cli()
