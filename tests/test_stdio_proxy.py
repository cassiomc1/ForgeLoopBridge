import io
import json
import threading
import urllib.error

import pytest

from bridge_hub import stdio_proxy

WAIT_SECONDS = 3
STREAM_ID = 7
STREAM_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": STREAM_ID,
    "method": "events/stream",
    "params": {"name": "updates"},
}
CANCEL_PAYLOAD = {
    "jsonrpc": "2.0",
    "method": "notifications/cancelled",
    "params": {"requestId": STREAM_ID},
}


class FakeResponse:
    def __init__(self, *, content_type="application/json", body=b"", lines=()):
        self.headers = {"Content-Type": content_type}
        self.body = body
        self.lines = lines
        self.close_calls = 0
        self.read_calls = 0
        self.iter_calls = 0

    def read(self):
        self.read_calls += 1
        return self.body

    def __iter__(self):
        self.iter_calls += 1
        return iter(self.lines)

    def close(self):
        self.close_calls += 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def join_workers(workers):
    for worker in workers:
        worker.join(WAIT_SECONDS)
        assert not worker.is_alive(), "stdio worker did not finish"


@pytest.fixture
def proxy(monkeypatch):
    output = []
    workers = []
    thread_errors = []
    original_thread = threading.Thread
    monkeypatch.setattr(stdio_proxy, "_active_streams", {})
    monkeypatch.setattr(stdio_proxy, "_write_stdout", output.append)

    def start_worker(*, target, args, daemon):
        with stdio_proxy._active_streams_lock:
            assert stdio_proxy._active_streams[args[3]] is args[4]
            assert args[4]["response"] is None

        def run():
            try:
                target(*args)
            except BaseException as exc:
                thread_errors.append(exc)

        worker = original_thread(target=run, daemon=daemon)
        workers.append(worker)
        return worker

    def no_network(*args, **kwargs):
        raise AssertionError("urlopen must be mocked")

    monkeypatch.setattr(stdio_proxy.threading, "Thread", start_worker)
    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", no_network)
    yield output, workers
    join_workers(workers)
    assert not thread_errors
    assert stdio_proxy._active_streams == {}


def run_proxy(monkeypatch, payloads):
    monkeypatch.setattr(
        stdio_proxy.sys, "stdin", (json.dumps(payload) + "\n" for payload in payloads)
    )
    assert stdio_proxy.main(["--url", "http://bridge.test/", "--token", "test-token"]) == 0


@pytest.mark.parametrize("kind", ["connection", "timeout", "http"])
def test_initial_connection_errors_are_forwarded_and_cleaned_up(monkeypatch, proxy, kind):
    output, workers = proxy
    error_body = io.BytesIO(b"unavailable")
    if kind == "http":
        error = urllib.error.HTTPError("http://bridge.test/mcp", 503, "Unavailable", {}, error_body)
        message = "HTTP 503: unavailable"
    else:
        error = urllib.error.URLError("offline") if kind == "connection" else TimeoutError("timed out")
        message = str(error)

    def fail_open(req, *, timeout):
        assert timeout == 300
        raise error

    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", fail_open)
    run_proxy(monkeypatch, [STREAM_PAYLOAD])
    join_workers(workers)

    assert [json.loads(line) for line in output] == [{
        "jsonrpc": "2.0", "id": STREAM_ID,
        "error": {"code": -32000, "message": message},
    }]
    if kind == "http":
        assert error_body.closed


@pytest.mark.parametrize("content_type", ["text/event-stream", "application/json"])
def test_successful_stream_forwarding_and_cleanup(monkeypatch, proxy, content_type):
    output, workers = proxy
    response = FakeResponse(
        content_type=content_type,
        body=b'  {"result":"done"}\n',
        lines=[b": keepalive\n", b"data: \n", b'data: {"result":"one"}\n',
               b'\n', b'data: {"result":"two"}\n'],
    )

    def open_stream(req, *, timeout):
        assert timeout == 300
        assert req.full_url == "http://bridge.test/mcp"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer test-token"
        assert req.get_header("Accept") == "text/event-stream, application/json"
        assert req.get_header("Mcp-name") == "updates"
        assert json.loads(req.data) == STREAM_PAYLOAD
        return response

    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", open_stream)
    run_proxy(monkeypatch, [STREAM_PAYLOAD])
    join_workers(workers)

    expected = ["one", "two"] if content_type == "text/event-stream" else ["done"]
    assert [json.loads(line)["result"] for line in output] == expected
    assert response.close_calls == 1
    assert stdio_proxy._active_streams == {}


@pytest.mark.parametrize("outcome", ["sse", "json", "http_error", "connection_error"])
def test_cancel_before_headers_closes_response_without_output(monkeypatch, proxy, outcome):
    output, workers = proxy
    opening = threading.Event()
    release_headers = threading.Event()
    response = FakeResponse(
        content_type="text/event-stream" if outcome == "sse" else "application/json",
        body=b'{"result":"late"}', lines=[b'data: {"result":"late"}\n'],
    )
    error_body = io.BytesIO(b"late error")

    def delayed_open(req, *, timeout):
        opening.set()
        assert release_headers.wait(WAIT_SECONDS), "headers were not released"
        if outcome == "http_error":
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, error_body)
        if outcome == "connection_error":
            raise urllib.error.URLError("late failure")
        return response

    def input_payloads():
        yield STREAM_PAYLOAD
        assert opening.wait(WAIT_SECONDS), "worker did not start opening"
        yield CANCEL_PAYLOAD
        assert stdio_proxy._active_streams == {}
        release_headers.set()

    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", delayed_open)
    try:
        run_proxy(monkeypatch, input_payloads())
    finally:
        release_headers.set()
        join_workers(workers)

    assert output == []
    if outcome in {"sse", "json"}:
        assert response.close_calls == 1
        assert response.read_calls == response.iter_calls == 0
    elif outcome == "http_error":
        assert error_body.closed
    assert stdio_proxy._active_streams == {}


@pytest.mark.parametrize("outcome", ["sse", "json", "read_error"])
def test_cancel_during_read_closes_response_and_suppresses_late_output(monkeypatch, proxy, outcome):
    output, workers = proxy
    reading = threading.Event()
    release_read = threading.Event()

    class BlockedResponse(FakeResponse):
        def __iter__(self):
            reading.set()
            assert release_read.wait(WAIT_SECONDS), "stream read was not released"
            yield b'data: {"result":"late"}\n'

        def read(self):
            reading.set()
            assert release_read.wait(WAIT_SECONDS), "body read was not released"
            if outcome == "read_error":
                raise OSError("closed during read")
            return b'{"result":"late"}'

    response = BlockedResponse(
        content_type="text/event-stream" if outcome == "sse" else "application/json"
    )
    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", lambda *a, **kw: response)

    def input_payloads():
        yield STREAM_PAYLOAD
        assert reading.wait(WAIT_SECONDS), "worker did not start reading"
        yield CANCEL_PAYLOAD
        assert response.close_calls == 1
        assert stdio_proxy._active_streams == {}
        release_read.set()

    try:
        run_proxy(monkeypatch, input_payloads())
    finally:
        release_read.set()
        join_workers(workers)

    assert output == []
    assert response.close_calls >= 1


@pytest.mark.parametrize("old_phase", ["headers", "body"])
def test_old_worker_cannot_remove_or_close_replacement(monkeypatch, proxy, old_phase):
    output, workers = proxy
    old_waiting = threading.Event()
    new_waiting = threading.Event()
    release_old = threading.Event()
    release_new = threading.Event()

    class BlockedStream(FakeResponse):
        def __init__(self, waiting, release, result):
            super().__init__(content_type="text/event-stream")
            self.waiting = waiting
            self.release = release
            self.result = result

        def __iter__(self):
            self.waiting.set()
            assert self.release.wait(WAIT_SECONDS), "stream was not released"
            yield ("data: " + json.dumps({"result": self.result}) + "\n").encode()

    old_response = BlockedStream(old_waiting, release_old, "old")
    new_response = BlockedStream(new_waiting, release_new, "new")
    open_calls = []

    def open_stream(req, *, timeout):
        open_calls.append(req)
        if len(open_calls) == 1:
            if old_phase == "headers":
                old_waiting.set()
                assert release_old.wait(WAIT_SECONDS), "old headers were not released"
            return old_response
        return new_response

    def input_payloads():
        yield STREAM_PAYLOAD
        assert old_waiting.wait(WAIT_SECONDS), "old worker did not start"
        yield STREAM_PAYLOAD
        assert new_waiting.wait(WAIT_SECONDS), "replacement did not start"
        release_old.set()
        join_workers(workers[:1])
        with stdio_proxy._active_streams_lock:
            assert stdio_proxy._active_streams[STREAM_ID]["response"] is new_response
        assert old_response.close_calls == 1
        assert new_response.close_calls == 0
        release_new.set()

    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", open_stream)
    try:
        run_proxy(monkeypatch, input_payloads())
    finally:
        release_old.set()
        release_new.set()
        join_workers(workers)

    assert [json.loads(line) for line in output] == [{"result": "new"}]
    assert new_response.close_calls == 1


def test_ordinary_request_forwards_response_with_long_poll_timeout(monkeypatch, proxy):
    output, workers = proxy
    payload = {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "poll"}}
    response = FakeResponse(body=b'  {"jsonrpc":"2.0","id":8,"result":{}}\n')

    def open_request(req, *, timeout):
        assert timeout == 130
        assert req.full_url == "http://bridge.test/mcp"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer test-token"
        assert req.get_header("Accept") == "application/json"
        assert req.get_header("Mcp-name") == "poll"
        assert json.loads(req.data) == payload
        return response

    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", open_request)
    run_proxy(monkeypatch, [payload])

    assert output == ['{"jsonrpc":"2.0","id":8,"result":{}}']
    assert response.close_calls == 1
    assert workers == []


def test_ordinary_request_timeout_is_forwarded(monkeypatch, proxy):
    output, workers = proxy

    def timeout_open(req, *, timeout):
        assert timeout == 130
        raise TimeoutError("timed out")

    monkeypatch.setattr(stdio_proxy.urllib.request, "urlopen", timeout_open)
    run_proxy(monkeypatch, [{"jsonrpc": "2.0", "id": 8, "method": "tools/call"}])

    assert [json.loads(line) for line in output] == [{
        "jsonrpc": "2.0", "id": 8,
        "error": {"code": -32000, "message": "timed out"},
    }]
    assert workers == []
