#!/usr/bin/env python3
"""Native C-ABI v1 smoke test for the OpenDesign CPA plugin.

    python3 scripts/smoke-abi.py dist/open-design.so [--json-report PATH]

Loads the c-shared library with ctypes exactly like CPA's dlopen host, supplies
a fake host callback table (host.auth.save/list, host.http.do/do_stream/
stream_read/stream_close, host.stream.emit/close), and drives plugin.register,
management, auth.parse, model.for_auth, executor.execute and
executor.execute_stream against a loopback fake upstream.

--cpa-live boots the stock local CPA binary instead, routed to the same
loopback fake through a CONNECT proxy (inference on amr-link, billing on
amr-api) so the whole path is exercised offline. The management quota route is
covered by both modes: not_configured never touches the wire, a configured
credential caches wallet/funding reads and refresh=1 fetches them once behind
the 60s throttle, and clear_billing drops the cache while inference keeps
working. --cpa-quota-snapshot runs only the isolated ordered auth-file replay;
it briefly gates repairs using permissions on the temporary fixture auth-dir and
requires convergence once permissions are restored. --cpa-snapshot-ungated
uses an atomic replace without that gate, but can be inconclusive if a repair
wins the observation race. Neither mode tests native concurrent attribution.

Safety: only fixture secrets are used (sk-amr-test-fixture,
test-od-control-key-fixture-*); the only endpoints contacted are 127.0.0.1 fake
servers. Temporary data lives in a mkdtemp directory that is removed with
shutil.rmtree (never `rm -rf`). No SSH, production config, real credential or
real inference is touched, and the report records booleans for secrets rather
than their values.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import datetime as dt
import json
import re
import shutil
import os
import select
import socket
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURE_KEY = "sk-amr-test-fixture"
# Every control key / workspace is a fixture. A real production control key is
# never read, accepted or written by this script.
FIXTURE_CONTROL_KEY = "test-od-control-key-fixture-0123456789"
FIXTURE_WORKSPACE_ID = "test-workspace"
# Extra throwaway hostname used only by the cross-origin redirect probe. It is
# deliberately *not* part of the CONNECT allowlist: that probe needs its own
# per-probe allow() so "other origins are refused" stays provable.
REDIRECT_PROBE_HOST = "redirect-probe.example.test"
OPEN_DESIGN_HOSTS = ("amr-link.open-design.ai", "amr-api.open-design.ai")
# Only these two origins may ever be tunnelled (plus the probe's own host while
# that probe runs). Anything else must be refused by the loopback proxy.
BASE_CONNECT_ALLOW = tuple(h + ":443" for h in OPEN_DESIGN_HOSTS)
FIXTURE_SANS = OPEN_DESIGN_HOSTS + (REDIRECT_PROBE_HOST,)
PLUGIN_ID = "open-design"
API = "/v0/management/" + PLUGIN_ID
CONSOLE = "/v0/resource/plugins/" + PLUGIN_ID + "/console"
# Version is asserted against internal/opendesign/types.go instead of a literal,
# so a release bump does not silently weaken the check.
TYPES_GO = Path(__file__).resolve().parent.parent / "internal/opendesign/types.go"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def expected_version():
    """Read the single `Version = "x.y.z"` constant from types.go.

    The comparison below still requires metadata/status to equal this value, so a
    stale binary against a bumped source fails instead of reporting PASS.
    """
    source = TYPES_GO.read_text()
    found = re.findall(r'^\s*Version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', source, re.M)
    require(len(found) == 1,
            "expected exactly one Version constant in %s, found %r" % (TYPES_GO, found))
    return found[0]


def parse_rfc3339(value):
    require(isinstance(value, str), "expected an RFC3339 string, got %r" % (value,))
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return dt.datetime.fromisoformat(text)


# Every reason a "malformed" quota failure may carry. The plugin builds it from
# its own checks only; nothing from the upstream body is ever placed in it.
MALFORMED_REASONS = {"credential_config", "body_too_large", "not_json_object", "balance_missing",
                     "balance_not_string", "balance_format", "funding_format"}


def assert_keys(value, expected, label):
    """Require an object to carry exactly the contract's keys.

    Missing, renamed and extra keys all fail: the quota shape is fixed by the
    published contract, so a lenient subset check would hide a regression.
    """
    require(isinstance(value, dict), "%s must be an object, got %r" % (label, value))
    got, want = set(value), set(expected)
    require(got == want,
            "%s keys = %s, want %s" % (label, sorted(got), sorted(want)))


def official_billing_fixture():
    """Official wallet/funding-check payloads (vela-wallet.ts / vela-billing.ts).

    Every value is a fixture. The funding document keeps schemaVersion 1, the
    exact workspace, modelId:null (the model-less read the official client
    requires) and real enum/null shapes; no field is guessed.
    """
    generated = "2026-11-02T00:00:00Z"
    return {
        "wallet": {"balanceUsd": "12.345", "updatedAt": None},
        "workspace_id": FIXTURE_WORKSPACE_ID,
        "funding": {
            "schemaVersion": 1,
            "workspaceId": FIXTURE_WORKSPACE_ID,
            "workspaceMemberId": "test-workspace-member",
            "modelId": None,
            "generatedAt": generated,
            "balanceUsd": "12.345",
            "funding": "coding_plan",
            "modelCovered": None,
            "fundingCheck": "available",
            "codingPlan": {
                "workspaceId": FIXTURE_WORKSPACE_ID,
                "generatedAt": generated,
                "eligible": True,
                "tier": "plus",
                "windows": [{
                    "policyId": "test-5h",
                    "durationSeconds": 18000,
                    "resetMode": "anchored_recurring",
                    "usedCredits": "200",
                    "limitCredits": "1000",
                    "remainingCredits": "800",
                    "windowStart": "2026-11-02T00:00:00Z",
                    "resetsAt": "2026-11-02T05:00:00Z",
                }],
            },
        },
    }


def stamp_funding_generated_at(billing):
    """Return the fixture with a current `generatedAt` when the case asks for it.

    A recovery proof requires an official timestamp that is demonstrably newer
    than the pause observation and no older than 30 seconds. The frozen fixture
    timestamp cannot satisfy that, so a recovery case must let the fake official
    API answer with the current clock, like the real API does.
    """
    if not billing.get("stamp_funding_now"):
        return billing
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    funding = dict(billing["funding"])
    funding["generatedAt"] = now
    plan = dict(funding.get("codingPlan") or {})
    plan["generatedAt"] = now
    funding["codingPlan"] = plan
    return dict(billing, funding=funding)


def billing_reply(billing, name):
    """Pick (status, payload) for one fake billing route.

    `<name>` is "wallet" or "funding"; the fixture may override
    `<name>_status`, `<name>_error` (body when non-200) or `<name>_body` (body
    that must still be sent with 200, e.g. a malformed document).
    """
    status = billing.get(name + "_status", 200)
    if name + "_body" in billing:
        return status, billing[name + "_body"]
    if status != 200:
        return status, billing.get(name + "_error", {"error": "upstream"})
    return status, billing[name]


def funding_reply(billing, path):
    billing = stamp_funding_generated_at(billing)
    status, payload = billing_reply(billing, "funding")
    model_ids = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("modelId", [])
    # Optional per-model answer, used by the concurrent-pause case to prove that
    # one model's `available` is not enough to clear a two-model pause. The
    # default (no entry for the model) keeps the historic single shape.
    by_model = billing.get("funding_check_by_model") or {}
    if status == 200 and model_ids and isinstance(payload, dict):
        model = model_ids[0]
        payload = dict(payload, modelId=model, modelCovered=True)
        check = by_model.get(model)
        if check is not None:
            payload = dict(payload, modelCovered=check == "available", fundingCheck=check)
    return status, payload


def billing_hits(origin):
    """Fake billing-API requests only (the inference origin is counted apart)."""
    return [r for r in origin.requests
            if (r.get("host") or "").split(":", 1)[0] == "amr-api.open-design.ai"]


# ---------------------------------------------------------------- fake upstream
class FakeUpstream:
    """Loopback OpenAI-compatible upstream; records every request it sees."""

    def __init__(self):
        self.requests = []
        self.fail = {}          # path suffix -> (status, body)
        self.server = None
        self.port = None
        # Official-shape billing fixture served on the pinned amr-api host.
        self.billing = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def _record(self, body):
                outer.requests.append({
                    "method": self.command,
                    "host": self.headers.get("Host"),
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": body,
                })

            def _buffer(self, status, payload, ctype="application/json", headers=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._record(b"")
                for suffix, entry in outer.fail.items():
                    if self.path.endswith(suffix):
                        status, payload = entry[0], entry[1]
                        hdrs = entry[2] if len(entry) > 2 else None
                        self._buffer(status, payload.encode(), headers=hdrs)
                        return
                if self._billing():
                    return
                if self.path.endswith("/models"):
                    body = {"object": "list", "data": [
                        {"id": "deepseek-v4.1-flash", "object": "model", "owned_by": "opendesign"},
                        {"id": "glm-5.3-flash", "object": "model", "owned_by": "opendesign"},
                    ]}
                    self._buffer(200, json.dumps(body).encode())
                    return
                self._buffer(404, b'{"error":{"message":"not found"}}')

            def _billing(self):
                """Official wallet/funding shapes on the pinned billing origin only."""
                billing = outer.billing
                host = (self.headers.get("Host") or "").split(":", 1)[0]
                if not billing or host != "amr-api.open-design.ai":
                    return False
                if self.path == "/api/v1/wallet/balance":
                    status, payload = billing_reply(billing, "wallet")
                    self._buffer(status, json.dumps(payload).encode())
                    return True
                if urllib.parse.urlsplit(self.path).path == (
                        "/api/v1/workspaces/%s/billing/funding-check" % billing["workspace_id"]):
                    status, payload = funding_reply(billing, self.path)
                    self._buffer(status, json.dumps(payload).encode())
                    return True
                self._buffer(404, b'{"error":{"message":"not found"}}')
                return True

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                self._record(raw)
                for suffix, entry in outer.fail.items():
                    if self.path.endswith(suffix):
                        status, payload = entry[0], entry[1]
                        hdrs = entry[2] if len(entry) > 2 else None
                        self._buffer(status, payload.encode(), headers=hdrs)
                        return
                if not self.path.endswith("/chat/completions"):
                    self._buffer(404, b'{"error":{"message":"not found"}}')
                    return
                try:
                    req = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    req = {}
                if req.get("stream"):
                    frames = [
                        {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                         "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
                        {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                         "choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}]},
                        {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                         "choices": [{"index": 0, "delta": {"content": " from OpenDesign"}, "finish_reason": None}]},
                        {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 21, "completion_tokens": 5, "total_tokens": 26}},
                    ]
                    # Deliberately split one frame across two TCP writes to exercise
                    # the plugin's own SSE reassembly.
                    blob = "".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n"
                    cut = blob.index("Hello") + 2
                    chunks = [blob[:cut].encode(), blob[cut:].encode()]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for piece in chunks:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                        self.wfile.flush()
                        time.sleep(0.01)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return
                body = {
                    "id": "cc-nonstream", "object": "chat.completion", "model": "deepseek-v4.1-flash",
                    "choices": [{"index": 0, "message": {
                        "role": "assistant",
                        "content": "Hello",
                        "tool_calls": [{"id": "call_1", "type": "function",
                                        "function": {"name": "lookup", "arguments": '{"q":"x"}'}}],
                    }, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
                }
                self._buffer(200, json.dumps(body).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


# --------------------------------------------------------------- C ABI plumbing
class Buffer(ctypes.Structure):
    _fields_ = [("ptr", ctypes.c_void_p), ("length", ctypes.c_size_t)]


# Plugin-side: int (*)(char*, uint8_t*, size_t, cliproxy_buffer*)
CallFn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p,
                          ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t,
                          ctypes.POINTER(Buffer))
# Host-side: int (*)(void*, const char*, const uint8_t*, size_t, cliproxy_buffer*)
# The leading void* is host_ctx; CPA passes it on every callback.
HostCallFn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p,
                              ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t,
                              ctypes.POINTER(Buffer))
FreeFn = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_size_t)
ShutdownFn = ctypes.CFUNCTYPE(None)


class PluginAPI(ctypes.Structure):
    _fields_ = [("abi_version", ctypes.c_uint32), ("call", CallFn),
                ("free_buffer", FreeFn), ("shutdown", ShutdownFn)]


class FakeHost:
    """Host side of the C ABI: implements the callback function table."""

    def __init__(self, upstream, auth_dir):
        self.upstream = upstream
        self.auth_dir = Path(auth_dir)
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        self.calls = []
        self.callback_failures = []  # any exception raised inside dispatch()
        self.operations = {}         # host.http.operation_open id -> record
        self.cancelled_operations = []
        self.next_operation = 0
        self.upstream_streams = {}   # host stream id -> list of byte chunks
        self.client_streams = {}     # plugin output stream id -> emitted records
        self.closed_upstreams = []
        self.closed_clients = []
        self.next_stream = 0
        self.auth_files = {}
        self._keepalive = []         # keep ctypes buffers alive across the call

    # -- fake upstream transport (mirrors CPA host.http.* semantics) --
    def _http(self, method, url, headers, body):
        # Two pinned origins only: inference on amr-link, billing on amr-api.
        parsed = urllib.parse.urlsplit(url)
        require(parsed.scheme == "https" and parsed.hostname in OPEN_DESIGN_HOSTS,
                "plugin must call a pinned OpenDesign origin: %s" % url)
        origin_name = parsed.hostname
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        # Redirect the pinned hostname to the loopback fake without touching DNS.
        # Loopback-only test: this is our own HTTP client, not the plugin's.
        conn = socket.create_connection(("127.0.0.1", self.upstream.port), timeout=5)
        try:
            hdrs = {"Host": origin_name, "Connection": "close"}
            for name, values in (headers or {}).items():
                hdrs[name] = values[0] if isinstance(values, list) else values
            payload = body or b""
            request = "%s %s HTTP/1.1\r\n" % (method, path)
            for name, value in hdrs.items():
                request += "%s: %s\r\n" % (name, value)
            if payload:
                request += "Content-Length: %d\r\n" % len(payload)
            request += "\r\n"
            conn.sendall(request.encode() + payload)
            raw = b""
            while b"\r\n\r\n" not in raw:
                piece = conn.recv(65536)
                if not piece:
                    break
                raw += piece
            head, _, rest = raw.partition(b"\r\n\r\n")
            lines = head.split(b"\r\n")
            status = int(lines[0].split()[1])
            # CPA's host.http.* returns http.Header: map[string][]string.
            resp_headers = {}
            for line in lines[1:]:
                name, _, value = line.partition(b":")
                resp_headers.setdefault(name.decode().strip().lower(), []).append(
                    value.decode().strip())
            if ",".join(resp_headers.get("transfer-encoding", [])).lower() == "chunked":
                while not rest.endswith(b"0\r\n\r\n"):
                    piece = conn.recv(65536)
                    if not piece:
                        break
                    rest += piece
                rest = _dechunk(rest)
            else:
                length = int((resp_headers.get("content-length") or ["0"])[0] or 0)
                while len(rest) < length:
                    piece = conn.recv(65536)
                    if not piece:
                        break
                    rest += piece
            return status, resp_headers, rest
        finally:
            conn.close()

    # -- host callback table --
    def callback(self, _ctx, method, request, request_len, response):
        # ctypes swallows exceptions raised out of a CFUNCTYPE callback (it only
        # prints "Exception ignored"), which would let a broken fake host look
        # like a pass. Catch everything, answer with a host_error envelope, and
        # remember the failure so the scenario can require() on it.
        try:
            name = ctypes.string_at(method).decode()
            raw = bytes(bytearray(request[:request_len])) if request_len else b""
            payload = json.loads(raw) if raw else {}
            result = self.dispatch(name, payload)
            envelope = {"ok": True, "result": result}
            code = 0
        except Exception as exc:  # noqa: BLE001 - must not escape into ctypes
            self.callback_failures.append({
                "method": name if "name" in locals() else "<undecodable>",
                "error": "%s: %s" % (type(exc).__name__, exc),
            })
            envelope = {"ok": False, "error": {"code": "host_error",
                                               "message": "%s: %s" % (type(exc).__name__, exc),
                                               "http_status": 500}}
            code = 1
        data = json.dumps(envelope).encode()
        holder = ctypes.create_string_buffer(data, len(data))
        self._keepalive.append(holder)
        response[0].ptr = ctypes.cast(holder, ctypes.c_void_p)
        response[0].length = len(data)
        return code

    def _named(self, status, headers, body=None):
        """host.http.do result exactly as CPA marshals pluginapi.HTTPResponse.

        Note the asymmetry: this one has NO json tags, so the wire keys are
        PascalCase, while do_stream/stream_read use explicit snake_case tags.
        """
        return {"StatusCode": status, "Headers": headers, "Body": body}

    def dispatch(self, name, payload):
        self.calls.append({"method": name, "payload": payload})
        if name == "host.http.operation_open":
            # CPA binds the operation to host_callback_id and returns an opaque
            # numeric id; quiesce later cancels through host.http.cancel.
            self.next_operation += 1
            operation_id = str(self.next_operation)
            self.operations[operation_id] = {
                "host_callback_id": payload.get("host_callback_id") or "",
                "cancelled": False,
            }
            return {"operation_id": operation_id}
        if name == "host.http.cancel":
            operation_id = str(payload.get("operation_id") or "")
            require(operation_id in self.operations,
                    "host.http.cancel for unknown operation %r" % operation_id)
            self.operations[operation_id]["cancelled"] = True
            self.cancelled_operations.append(operation_id)
            return {}
        if name == "host.auth.save":
            file_name = payload["name"]
            require(file_name.endswith(".json"), "host.auth.save name must end with .json")
            require("/" not in file_name, "host.auth.save name must be a bare file name")
            doc = payload["json"]
            path = self.auth_dir / file_name
            path.write_text(json.dumps(doc))
            self.auth_files[file_name] = doc
            return {"name": file_name, "path": str(path)}
        if name == "host.auth.list":
            files = []
            for file_name, doc in self.auth_files.items():
                files.append({"id": doc.get("id", ""), "name": file_name,
                              "provider": doc.get("type", ""),
                              "label": doc.get("label", ""),
                              "disabled": bool(doc.get("disabled"))})
            return {"files": files}
        if name == "host.http.do":
            status, headers, body = self._http(payload.get("method", "GET"),
                                               payload["url"], payload.get("headers"),
                                               payload.get("body") and
                                               base64.b64decode(payload["body"]))
            # CPA marshals pluginapi.HTTPResponse with NO json tags, so the wire
            # is {"StatusCode":..,"Headers":..,"Body":..}. --allow-snake-case-host
            # downgrades this to the plugin's own field names so the remaining
            # ABI surface can still be exercised while a casing bug is open.
            return self._named(status, headers, body=base64.b64encode(body).decode())
        if name == "host.http.do_stream":
            status, headers, body = self._http(payload.get("method", "POST"),
                                               payload["url"], payload.get("headers"),
                                               payload.get("body") and
                                               base64.b64decode(payload["body"]))
            self.next_stream += 1
            stream_id = "upstream-%d" % self.next_stream
            self.upstream_streams[stream_id] = body
            # rpcHostHTTPStreamResponse has explicit `json:"status_code"` tags.
            return {"status_code": status, "headers": headers, "stream_id": stream_id}
        if name == "host.http.stream_read":
            stream_id = payload["stream_id"]
            require(stream_id in self.upstream_streams,
                    "stream_read on unknown stream %s" % stream_id)
            body = self.upstream_streams[stream_id]
            self.upstream_streams[stream_id] = b""
            # rpcHostHTTPStreamReadResponse is snake_case too.
            return {"payload": base64.b64encode(body).decode() if body else "",
                    "done": not body}
        if name == "host.http.stream_close":
            self.closed_upstreams.append(payload["stream_id"])
            self.upstream_streams.pop(payload["stream_id"], None)
            return {}
        if name == "host.stream.emit":
            stream_id = payload["stream_id"]
            self.client_streams.setdefault(stream_id, []).append(
                base64.b64decode(payload.get("payload") or ""))
            return {}
        if name == "host.stream.close":
            self.closed_clients.append({"stream_id": payload["stream_id"],
                                        "error": payload.get("error")})
            return {}
        raise AssertionError("plugin called unexpected host method %r" % name)


def env_text(envelope):
    return json.dumps(envelope, sort_keys=True)


# ------------------------------------------------------- real CPA host (offline)
# Stock CPA builds that load native plugins are found locally at
#   /tmp/cpa-v8.0.48-audit.vMdl5Y/cli-proxy-api                 (v8.0.48, commit dbb70621)
#   /tmp/cpa-audit-gny4ig42/v8.0.48/CLIProxyAPI-8.0.48/        (matching source tree)
# This mode boots that binary against a throwaway config and only touches
# non-egress paths: dlopen/register, management routes, host.auth.save. The
# /upstream-models and chat-completions calls would reach the real
# amr-link.open-design.ai origin, so they are deliberately skipped here and stay
# covered by the ctypes mode above with a loopback upstream.
CPA_DEFAULT = "/tmp/cpa-v8.0.48-audit.vMdl5Y/cli-proxy-api"


def run_cpa(artifact, binary, version):
    import subprocess
    import urllib.request

    binary = Path(binary).resolve()
    require(binary.is_file(), "CPA binary not found: %s" % binary)
    work = Path(tempfile.mkdtemp(prefix="opendesign-cpa-"))
    evidence = {}
    process = None
    try:
        (work / "plugins/linux/amd64").mkdir(parents=True)
        shutil.copyfile(artifact, work / "plugins/linux/amd64/open-design.so")
        (work / "auths").mkdir()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        management_key = "smoke-management-fixture-key"
        client_key = "smoke-client-fixture-key"
        config = "\n".join([
            "config-version: 8",
            "server:",
            "  host: 127.0.0.1",
            "  port: %d" % port,
            "management:",
            "  secret-key: %s" % management_key,
            "  allow-remote: false",
            "  disable-control-panel: true",
            "  disable-auto-update-panel: true",
            "access:",
            "  api-keys:",
            "    - %s" % client_key,
            "oauth:",
            "  auth-dir: %s" % (work / "auths"),
            "routing:",
            "  retry:",
            "    request-retry: 0",
            "plugins:",
            "  enabled: true",
            "  dir: %s" % (work / "plugins"),
            "  configs:",
            "    open-design:",
            "      enabled: true",
            "      data_dir: %s" % (work / "data"),
            "",
        ])
        (work / "config.yaml").write_text(config)
        (work / "config.yaml").chmod(0o600)

        log = (work / "cpa.log").open("wb")
        process = subprocess.Popen(
            [str(binary), "-config", str(work / "config.yaml"), "-local-model"],
            cwd=str(work), stdout=log, stderr=log, start_new_session=True)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(path, body=None, method=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (port, path), data=data,
                method=method,
                headers={"Authorization": "Bearer " + management_key,
                         "Content-Type": "application/json"})
            with opener.open(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, raw, dict(resp.headers)

        deadline = time.monotonic() + 60
        plugins = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError("CPA exited early; see %s" % (work / "cpa.log"))
            try:
                status, raw, _ = request("/v0/management/plugins")
                if status == 200:
                    plugins = json.loads(raw)["plugins"]
                    if any(x["id"] == PLUGIN_ID and x["registered"] for x in plugins):
                        break
            except Exception:  # noqa: BLE001 - startup race
                pass
            time.sleep(0.25)
        else:
            raise AssertionError("CPA never registered the plugin; see %s" % (work / "cpa.log"))

        entry = next(x for x in plugins if x["id"] == PLUGIN_ID)
        evidence["host_registration"] = {
            "plugin_id": entry["id"], "registered": entry["registered"],
            "effective_enabled": entry.get("effective_enabled"),
            "version": entry.get("version")}

        status, raw, headers = request(API + "/status")
        require(status == 200, "real host status returned %s" % status)
        body = json.loads(raw)
        require(body["version"] == version, body)
        require(FIXTURE_KEY not in raw.decode(), "status leaked the api key")
        evidence["host_status"] = {"version": body["version"],
                                   "base_url": body["base_url"],
                                   "cpa_version": headers.get("X-Cpa-Version")}

        status, raw, _ = request(API + "/credentials",
                                 {"label": "fixture", "api_key": FIXTURE_KEY})
        require(status == 201, "real host credential create returned %s: %s" % (status, raw))
        require(FIXTURE_KEY not in raw.decode(), "credential response leaked the key")
        credential_id = json.loads(raw)["id"]
        status, raw, _ = request(API + "/config", CONCURRENCY_OFF)
        require(status == 200 and json.loads(raw)["concurrency"]["enabled"] is False,
                "could not switch the concurrency protection off: %s %s" % (status, raw[:200]))
        saved = list((work / "auths").glob("*.json"))
        require(saved, "host.auth.save did not write into auth-dir")
        require(any(FIXTURE_KEY in f.read_text() for f in saved),
                "credential did not land in the CPA auth-dir")
        evidence["host_auth_save"] = {"files": [f.name for f in saved],
                                      "contains_key": True}

        status, raw, _ = request(API + "/models", {"models": [
            {"id": "deepseek-flash", "upstream_id": "deepseek-v4.1-flash"}]})
        require(status == 200, "real host models POST returned %s: %s" % (status, raw))
        status, raw, _ = request(API + "/status")
        # Compare the mapping identity, not the whole row: since 0.4.5 a row
        # also carries the opaque reasoning_revision used for optimistic
        # locking, which made the original exact comparison fail on any host.
        host_models = json.loads(raw)["models"]
        require([(m.get("id"), m.get("upstream_id")) for m in host_models] ==
                [("deepseek-flash", "deepseek-v4.1-flash")], raw)
        require(all(isinstance(m.get("reasoning_revision"), str) and m["reasoning_revision"]
                    for m in host_models), "a saved mapping lost its reasoning revision: %s" % raw)
        evidence["host_models"] = [{"id": m["id"], "upstream_id": m["upstream_id"]} for m in host_models]

        status, raw, _ = request(API + "/credentials?id=" + credential_id, method="DELETE")
        require(status == 200, "real host credential delete returned %s: %s" % (status, raw))
        require(not list((work / "auths").glob("*.json")),
                "credential file survived deletion")
        evidence["host_credential_delete"] = {"auth_dir_empty": True}
        return evidence
    except AssertionError as exc:
        evidence.setdefault("status", "FAIL")
        evidence.setdefault("failure", str(exc)[:600])
        return evidence
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------- real CPA host + local fake origin
# End-to-end mode. The plugin keeps its pinned origins
# (https://amr-link.open-design.ai/v1 for inference,
#  https://amr-api.open-design.ai for billing; no core test hook), so the host
# is steered onto a throwaway local origin purely through CPA configuration:
#   requests.proxy-url -> loopback HTTP CONNECT proxy -> fake TLS origin
#   SSL_CERT_FILE      -> test CA trusted only by the CPA child process
# The proxy's allowlist is the closed set {amr-link, amr-api}:443 plus the
# redirect probe's own host for the duration of that probe. The leaf cert SANs
# cover exactly those names; both are asserted in the report.
# No /etc/hosts, no system trust store and no system proxy are touched.

class LocalProxy:
    """Loopback HTTP CONNECT proxy that only dials allow-listed destinations.

    The allowlist is a closed set: the two pinned OpenDesign origins, plus a
    per-probe host only while that probe runs. Everything else is refused and
    recorded, which is how "no other egress" is proven.
    """

    def __init__(self, allow=BASE_CONNECT_ALLOW):
        self.allow = set(allow)
        self.connects = []
        self.refused = []
        self.server = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_CONNECT(self):
                target = self.path
                if target not in outer.allow:
                    outer.refused.append(target)
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                outer.connects.append(target)
                require(outer.origin_port is not None, "proxy has no fake origin port")
                upstream = socket.create_connection(("127.0.0.1", outer.origin_port), timeout=10)
                self.send_response(200, "Connection Established")
                self.end_headers()
                self.wfile.flush()
                self._pipe(upstream)

            def do_GET(self):
                outer.refused.append("plain-http:" + self.path)
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                outer.refused.append("plain-http:" + self.path)
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _pipe(self, upstream):
                client = self.connection
                sockets = [client, upstream]
                try:
                    while True:
                        readable, _, errored = select.select(sockets, [], sockets, 30)
                        if errored or not readable:
                            return
                        for sock in readable:
                            try:
                                data = sock.recv(65536)
                            except OSError:
                                return
                            if not data:
                                return
                            (upstream if sock is client else client).sendall(data)
                finally:
                    upstream.close()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def allow_more(self, target):
        self.allow.add(target)

    def disallow(self, target):
        self.allow.discard(target)

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


class TlsFakeOrigin:
    """OpenAI-shaped fake upstream behind a private-CA TLS socket."""

    def __init__(self, cert, key):
        self.cert = Path(cert)
        self.key = Path(key)
        self.requests = []
        self.server = None
        # When set, GET /models answers 307 pointing at this absolute URL so the
        # real host's redirect policy can be observed on the wire.
        self.redirect_to = None
        # When set, /chat/completions answers this (status, body) instead.
        self.fail = None
        # Official-shape billing fixture (wallet + funding-check). When None the
        # billing routes answer 404, so an unexpected call is visible.
        self.billing = None
        # When set, /chat/completions failures are decided per attempt by this
        # predicate (given the bearer header), so a retry-scheduling leg can make
        # exactly one account fail and observe the host rotating to the other.
        self.retry_fail = None
        # When set, a map of upstream model -> {"gate": Event, "arrived": Event,
        # "status": int, "body": str}. A matching /chat/completions call parks
        # its handler on `gate` (after recording the request) and then answers
        # with the given status/body, so a test can hold one request open while
        # another one on the same inference key completes.
        self.hold_chat = None
        # park_chat(bearer) may return an Event the handler waits on before it
        # answers normally; rate_limit(bearer) returning True answers 429. Both
        # are per attempt, so one account can be made busy or limited while the
        # other keeps serving.
        self.park_chat = None
        self.rate_limit = None

    def start(self):
        outer = self

        class Handler(FakeUpstreamHandler):
            owner = outer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.cert), str(self.key))
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    """Shared OpenAI-shaped responses; records what the real CPA host sent."""

    protocol_version = "HTTP/1.1"
    owner = None

    def log_message(self, *_args):
        pass

    def _send(self, status, payload, ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _record(self, raw):
        self.owner.requests.append({
            "method": self.command,
            "host": self.headers.get("Host"),
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "user_agent": self.headers.get("User-Agent"),
            "body": raw,
            "tls": isinstance(self.connection, ssl.SSLSocket),
        })

    def do_GET(self):
        self._record(b"")
        if self._billing():
            return
        if (self.path.endswith("/models") and self.owner.redirect_to
                and (self.headers.get("Host") or "").startswith("amr-link")):
            self._send(307, b'{"error":{"message":"moved"}}',
                       extra={"Location": self.owner.redirect_to})
            return
        if self.path.endswith("/models"):
            self._send(200, json.dumps({"object": "list", "data": [
                {"id": "deepseek-v4.1-flash", "object": "model", "owned_by": "opendesign"},
                {"id": "glm-5.3-flash", "object": "model", "owned_by": "opendesign"},
            ]}).encode())
            return
        self._send(404, b'{"error":{"message":"not found"}}')

    def _billing(self):
        """Serve the fake billing API only on the pinned amr-api origin.

        The wallet/funding responses are the official shapes from
        vela-wallet.ts / vela-billing.ts / contracts collab.ts. There is no
        passthrough of the request, query or headers.
        """
        billing = self.owner.billing
        host = (self.headers.get("Host") or "").split(":", 1)[0]
        if not billing or host != "amr-api.open-design.ai":
            return False
        if self.path == "/api/v1/wallet/balance":
            status, payload = billing_reply(billing, "wallet")
            self._send(status, json.dumps(payload).encode())
            return True
        funding_path = "/api/v1/workspaces/%s/billing/funding-check" % \
            billing["workspace_id"]
        if urllib.parse.urlsplit(self.path).path == funding_path:
            status, payload = funding_reply(billing, self.path)
            self._send(status, json.dumps(payload).encode())
            return True
        self._send(404, b'{"error":{"message":"not found"}}')
        return True

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self._record(raw)
        retry_fail = getattr(self.owner, "retry_fail", None)
        if retry_fail is not None and self.path.endswith("/chat/completions"):
            if retry_fail(self.headers.get("Authorization")):
                self._send(400, json.dumps({
                    "message": "[code=tier_limit_exceeded] membership concurrency "
                               "limit exceeded: 11/10 resets 2026-11-03T16:32:30Z",
                    "type": "invalid_request_error"}).encode())
                return
        rate_limit = getattr(self.owner, "rate_limit", None)
        if rate_limit is not None and self.path.endswith("/chat/completions"):
            if rate_limit(self.headers.get("Authorization")):
                # The production shape of a rate limit: 429 with the code field.
                self._send(429, json.dumps({"error": {
                    "code": "rate_limit_exceeded", "message": "too many requests",
                    "type": "rate_limit_error"}}).encode())
                return
        park = getattr(self.owner, "park_chat", None)
        if park is not None and self.path.endswith("/chat/completions"):
            gate = park(self.headers.get("Authorization"))
            if gate is not None:
                # Bounded only so a broken case cannot hang the suite forever.
                gate.wait(150)
        hold = getattr(self.owner, "hold_chat", None)
        if hold is not None and self.path.endswith("/chat/completions"):
            try:
                held_model = json.loads(raw or b"{}").get("model")
            except json.JSONDecodeError:
                held_model = None
            entry = hold.get(held_model)
            if entry is not None:
                entry["arrived"].set()
                # Bounded only so a broken case cannot hang the suite forever.
                entry["gate"].wait(120)
                self._send(entry["status"], entry["body"].encode())
                return
        if self.owner.fail is not None and self.path.endswith("/chat/completions"):
            status, body = self.owner.fail
            self._send(status, body.encode() if isinstance(body, str) else body)
            return
        if not self.path.endswith("/chat/completions"):
            self._send(404, b'{"error":{"message":"not found"}}')
            return
        req = json.loads(raw or b"{}")
        if req.get("stream"):
            frames = [
                {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                 "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
                {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                 "choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}]},
                {"id": "cc-1", "object": "chat.completion.chunk", "model": "deepseek-v4.1-flash",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 21, "completion_tokens": 5, "total_tokens": 26}},
            ]
            blob = "".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n"
            payload = blob.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        body = {
            "id": "cc-nonstream", "object": "chat.completion", "model": "deepseek-v4.1-flash",
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "Hello",
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "lookup", "arguments": '{"q":"x"}'}}],
            }, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
        }
        self._send(200, json.dumps(body).encode())


def make_test_ca(work, san=",".join(FIXTURE_SANS)):
    """Create a throwaway CA + leaf cert for the TLS fake origin (openssl only)."""
    work = Path(work)
    ca_key, ca_crt = work / "ca.key", work / "ca.crt"
    leaf_key, leaf_csr, leaf_crt = work / "origin.key", work / "origin.csr", work / "origin.crt"
    ext = work / "origin.ext"
    ext.write_text(
        "subjectAltName=%s\n"
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        % ",".join("DNS:" + n.strip() for n in san.split(",")))
    quiet = {"check": True, "capture_output": True}
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=opendesign smoke test CA",
                    "-keyout", str(ca_key), "-out", str(ca_crt)], **quiet)
    # -subj splits on commas, so the leaf CN is one hostname; the full
    # multi-host list lives in subjectAltName where TLS actually looks.
    subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes",
                    "-subj", "/CN=%s" % san.split(",")[0].strip(),
                    "-keyout", str(leaf_key), "-out", str(leaf_csr)], **quiet)
    subprocess.run(["openssl", "x509", "-req", "-in", str(leaf_csr), "-CA", str(ca_crt),
                    "-CAkey", str(ca_key), "-CAcreateserial", "-days", "2",
                    "-extfile", str(ext), "-out", str(leaf_crt)], **quiet)
    return ca_crt, leaf_crt, leaf_key


def assert_cert_sans(cert_path):
    """Require the throwaway leaf to carry exactly the fixture SAN set.

    TLS hostname verification is what makes the fake origin transparent, so the
    cert must cover both pinned OpenDesign hosts (plus the redirect probe host).
    """
    text = subprocess.run(["openssl", "x509", "-in", str(cert_path), "-noout", "-text"],
                          check=True, capture_output=True).stdout.decode()
    match = re.search(r"X509v3 Subject Alternative Name:\s*\n\s*(.+)", text)
    require(match is not None, "leaf certificate has no subjectAltName")
    names = [item.strip().split(":", 1)[1]
             for item in match.group(1).split(",") if item.strip().startswith("DNS:")]
    require(sorted(names) == sorted(FIXTURE_SANS),
            "leaf SAN = %r, want %r" % (names, list(FIXTURE_SANS)))
    return names


def probe_proxy_refusal(proxy):
    """Prove the loopback proxy enforces its allowlist (harness self-check).

    A raw CONNECT to a host that is not the pinned OpenDesign origins must be
    answered with 403 and never tunnelled. Loopback only: this is our own client
    talking to our own proxy, not the plugin and not the internet.
    """
    target = "registry.npmjs.org:443"
    require(target not in proxy.allow, "refusal probe host is allow-listed")
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as conn:
        conn.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n"
                      % (target, target)).encode())
        status_line = conn.recv(4096).split(b"\r\n", 1)[0].decode(errors="replace")
    refused = target in proxy.refused
    tunnelled = target in proxy.connects
    require(refused and not tunnelled,
            "proxy did not refuse %s (status=%r refused=%r tunnelled=%r)"
            % (target, status_line, refused, tunnelled))
    return {"target": target, "status_line": status_line, "refused": refused,
            "tunnelled": tunnelled}


def run_cpa_live(artifact, binary, version):
    """Boot real CPA against a loopback CONNECT proxy + private-CA TLS fake origin."""
    binary = Path(binary).resolve()
    require(binary.is_file(), "CPA binary not found: %s" % binary)
    work = Path(tempfile.mkdtemp(prefix="opendesign-cpa-live-"))
    evidence = {}
    process = None
    proxy = origin = None
    log = None
    try:
        ca_crt, leaf_crt, leaf_key = make_test_ca(work)
        sans = assert_cert_sans(leaf_crt)
        origin = TlsFakeOrigin(leaf_crt, leaf_key)
        proxy = LocalProxy()
        proxy.origin_port = None
        origin.start()
        proxy.origin_port = origin.port
        proxy.start()

        (work / "plugins/linux/amd64").mkdir(parents=True)
        shutil.copyfile(artifact, work / "plugins/linux/amd64/open-design.so")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        management_key = "smoke-management-fixture-key"
        client_key = "smoke-client-fixture-key"
        config = "\n".join([
            "config-version: 8",
            "server:",
            "  host: 127.0.0.1",
            "  port: %d" % port,
            "management:",
            "  secret-key: %s" % management_key,
            "  allow-remote: false",
            "  disable-control-panel: true",
            "  disable-auto-update-panel: true",
            "requests:",
            "  proxy-url: http://127.0.0.1:%d" % proxy.port,
            "access:",
            "  api-keys:",
            "    - %s" % client_key,
            "oauth:",
            "  auth-dir: %s" % (work / "auths"),
            "routing:",
            "  retry:",
            "    request-retry: 0",
            "plugins:",
            "  enabled: true",
            "  dir: %s" % (work / "plugins"),
            "  configs:",
            "    open-design:",
            "      enabled: true",
            "      data_dir: %s" % (work / "data"),
            "",
        ])
        (work / "config.yaml").write_text(config)
        (work / "config.yaml").chmod(0o600)

        env = {k: v for k, v in os.environ.items()
               if k.lower() not in ("http_proxy", "https_proxy", "all_proxy",
                                    "no_proxy", "ssl_cert_file", "ssl_cert_dir")}
        # Only this child process trusts the throwaway CA.
        env["SSL_CERT_FILE"] = str(ca_crt)
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        log = (work / "cpa.log").open("wb")
        holder = {"process": None}

        def boot(timeout=60):
            """(Re)start the unmodified host against the same fixture directory."""
            if holder["process"] is not None and holder["process"].poll() is None:
                holder["process"].terminate()
                holder["process"].wait(timeout=20)
            holder["process"] = process = subprocess.Popen(
                [str(binary), "-config", str(work / "config.yaml"), "-local-model"],
                cwd=str(work), stdout=log, stderr=log, start_new_session=True, env=env)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AssertionError("case CPA exited during registration")
                try:
                    status, raw, _ = request("/v0/management/plugins", timeout=5)
                    if status == 200 and any(x["id"] == PLUGIN_ID and x["registered"]
                                             for x in json.loads(raw)["plugins"]):
                        return
                except Exception:  # noqa: BLE001 - startup race
                    pass
                time.sleep(0.25)
            raise AssertionError("case CPA never registered the plugin")

        def stop():
            if holder["process"] is not None and holder["process"].poll() is None:
                holder["process"].terminate()
                try:
                    holder["process"].wait(timeout=20)
                except subprocess.TimeoutExpired:
                    holder["process"].kill()
                    holder["process"].wait(timeout=10)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(path, body=None, method=None, timeout=60):
            # /v0/management/* needs the management key; /v1/* needs a client
            # access.api-keys entry. Mixing them yields CPA's own 401.
            data = json.dumps(body).encode() if body is not None else None
            token = management_key if path.startswith("/v0/") else client_key
            req = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (port, path), data=data, method=method,
                headers={"Authorization": "Bearer " + token,
                         "Content-Type": "application/json"})
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers)

        boot()

        stage_failures = []

        # The allowlist is a closed set and this proves it is enforced, so
        # "the plugin only reached amr-link/amr-api" is evidence, not a claim.
        evidence["proxy_allowlist"] = {
            "allow": sorted(proxy.allow),
            "cert_sans": sans,
            "refusal": probe_proxy_refusal(proxy),
        }

        # ---------------- standard UI flow ----------------
        # 1. add the key first, exactly like the console does.
        status, raw, _ = request(API + "/credentials",
                                 {"label": "fixture", "api_key": FIXTURE_KEY})
        require(status == 201, "credential create returned %s: %s" % (status, raw))
        credential_id = json.loads(raw)["id"]
        require(FIXTURE_KEY not in raw.decode(), "credential response leaked the key")
        status, raw, _ = request(API + "/config", CONCURRENCY_OFF)
        require(status == 200 and json.loads(raw)["concurrency"]["enabled"] is False,
                "could not switch the concurrency protection off: %s %s" % (status, raw[:200]))
        evidence["ui_flow"] = {"credential_create": {"status": status,
                                                     "leaked_key": False}}

        # 2. discover upstream models through the real host HTTP path.
        status, raw, _ = request(API + "/upstream-models?credential_id=" + credential_id)
        require(status == 200, "discover returned %s: %s" % (status, raw[:300]))
        discovered = [m["id"] for m in json.loads(raw)["data"]]
        require(discovered == ["deepseek-v4.1-flash", "glm-5.3-flash"], discovered)
        evidence["ui_flow"]["discover"] = {"ids": discovered}

        # 3. save the mapping AFTER the key exists; CPA must refresh the
        #    registration so the alias becomes routable without a restart.
        status, raw, _ = request(API + "/models", {"models": [
            {"id": "deepseek-flash", "upstream_id": "deepseek-v4.1-flash"}]})
        require(status == 200, "models POST returned %s: %s" % (status, raw))

        def client_models(timeout=30, want=("deepseek-flash",), absent=()):
            """Poll GET /v1/models until `want` are all present and `absent` are gone.

            Waiting for the expected state (not just the first response) matters:
            disable/delete are asynchronous through the host's registration
            refresh, so sampling once would race and report a false failure.
            """
            deadline = time.monotonic() + timeout
            seen = None
            while time.monotonic() < deadline:
                status, raw, _ = request("/v1/models", method="GET")
                if status == 200:
                    seen = sorted(m["id"] for m in json.loads(raw).get("data", []))
                    if (all(w in seen for w in want)
                            and not any(a in seen for a in absent)):
                        return seen
                time.sleep(0.25)
            require(seen is not None, "GET /v1/models never returned a valid model list")
            return seen

        seen = client_models()
        evidence["ui_flow"]["alias_after_mapping"] = seen
        if not seen or "deepseek-flash" not in seen:
            stage_failures.append(
                "alias not routable after adding the mapping (host registration "
                "not refreshed): /v1/models=%s" % seen)

        # ---- GET /models through host.http.do over the CONNECT proxy ----
        try:
            status, raw, _ = request(API + "/upstream-models?credential_id=" + credential_id)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        if status != 200:
            # Distinguish "our fake upstream failed" from "the plugin mangled a
            # good upstream response". If the body is the origin's own JSON, the
            # loopback path already worked and the failure is host-result decoding.
            hit = [r for r in origin.requests if r["path"].endswith("/models")]
            evidence["host_upstream_models"] = {
                "status": "BLOCKED_BY_CORE_BUG" if hit and b'"object"' in raw else "FAIL",
                "surfaced_status": status,
                "surfaced_body_head": raw.decode(errors="replace")[:200],
                "origin_was_reached": bool(hit),
                "origin_returned_200": bool(hit and hit[-1]["tls"]),
                "origin_saw_bearer": bool(hit and hit[-1]["authorization"]),
                "via_connect_proxy": proxy.connects,
            }
        else:
            require([m["id"] for m in json.loads(raw)["data"]] ==
                    ["deepseek-v4.1-flash", "glm-5.3-flash"], raw)
            models_hit = [r for r in origin.requests if r["path"].endswith("/models")]
            require(models_hit and models_hit[-1]["tls"], "upstream not reached over TLS")
            require(models_hit[-1]["authorization"] == "Bearer " + FIXTURE_KEY,
                    "GET /models lost the bearer key")
            evidence["host_upstream_models"] = {
                "status": "PASS",
                "ids": [m["id"] for m in json.loads(raw)["data"]],
                "url_origin": "amr-link.open-design.ai:443",
                "tls": True,
                "authorization_present": True,
                "via_connect_proxy": "amr-link.open-design.ai:443" in proxy.connects,
            }

        # ---- 2. POST /chat/completions, non-streaming, 200 + tools + usage ----
        try:
            status, raw, _ = request("/v1/chat/completions", {
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {
                    "name": "lookup", "parameters": {"type": "object"}}}],
                "stream": False,
            })
            sent_hits = [r for r in origin.requests
                         if r["path"].endswith("/chat/completions")]
            sent = json.loads(sent_hits[-1]["body"]) if sent_hits else {}
            if status == 200:
                body = json.loads(raw)
                require(body["model"] == "deepseek-flash", body)
                require(body["usage"]["total_tokens"] == 19, body)
                require(body["choices"][0]["message"]["tool_calls"][0]["function"]["name"]
                        == "lookup", body["choices"])
                require(sent.get("model") == "deepseek-v4.1-flash", sent)
                require("tools" in sent, "tools dropped")
                evidence["host_chat_completions"] = {
                    "status": "PASS", "upstream_model": sent["model"],
                    "alias": body["model"], "tools_forwarded": True,
                    "usage": body["usage"]}
            else:
                evidence["host_chat_completions"] = {
                    "status": "BLOCKED_BY_CORE_BUG" if sent_hits else "FAIL",
                    "surfaced_status": status,
                    "surfaced_body_head": raw.decode(errors="replace")[:200],
                    "origin_was_reached": bool(sent_hits),
                    "origin_saw_upstream_model": sent.get("model") if sent else None,
                    "origin_saw_tools": "tools" in sent}
        except urllib.error.HTTPError as exc:
            evidence["host_chat_completions"] = {
                "status": "FAIL", "surfaced_status": exc.code,
                "surfaced_body_head": exc.read().decode(errors="replace")[:200]}

        # Exercise reasoning through the real host adapter, not just by calling
        # the plugin executor directly. Some CPA versions strip parameters for
        # models that do not advertise user-defined metadata.
        status, raw, _ = request(API + "/models/reasoning", {
            "model": "deepseek-flash", "upstream_id": "deepseek-v4.1-flash",
            "reasoning_mapping": {"enabled": True, "rules": [{"from": "medium", "to": "high"}]},
        })
        require(status == 200, "reasoning policy save returned %s" % status)
        reasoning_checks = {}
        for streaming in (False, True):
            label = "stream" if streaming else "buffered"
            try:
                status, _, _ = request("/v1/chat/completions", {
                    "model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}],
                    "reasoning_effort": "medium", "stream": streaming,
                })
                hits = [r for r in origin.requests if r["path"].endswith("/chat/completions")]
                sent = json.loads(hits[-1]["body"]) if hits else {}
                passed = status == 200 and sent.get("reasoning_effort") == "high"
                reasoning_checks[label] = {"status": "PASS" if passed else "FAIL",
                                           "mapped_effort": sent.get("reasoning_effort")}
                if not passed:
                    stage_failures.append("host reasoning mapping failed for " + label)
            except urllib.error.HTTPError as exc:
                reasoning_checks[label] = {"status": "FAIL", "http_status": exc.code}
                stage_failures.append("host reasoning request failed for " + label)
        evidence["host_reasoning_mapping"] = reasoning_checks
        status, _, _ = request(API + "/models/reasoning", {
            "model": "deepseek-flash", "upstream_id": "deepseek-v4.1-flash",
            "reasoning_mapping": {"enabled": False, "rules": []},
        })
        require(status == 200, "reasoning policy reset returned %s" % status)

        # ---- 3. POST /chat/completions, streaming SSE ----
        try:
            status, raw, _ = request("/v1/chat/completions", {
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            })
            frames = [json.loads(line[6:].strip()) for line in raw.decode().splitlines()
                      if line.startswith("data: ") and line[6:].strip() not in ("", "[DONE]")]
            require(status == 200, "stream returned %s" % status)
            require(len(frames) >= 3, "expected >=3 SSE frames, got %r" % raw[:300])
            require(any(f["choices"][0].get("delta", {}).get("content") == "Hello"
                        for f in frames), frames)
            require(frames[-1]["usage"]["total_tokens"] == 26, frames[-1])
            require(all(f["model"] == "deepseek-flash" for f in frames),
                    "stream lost the alias")
            # The row the real host just produced: a stream records when its
            # first output arrived and yields an output rate, read back through
            # the host's own management route.
            status, raw, _ = request(API + "/request-logs?limit=5")
            require(status == 200, "request-logs after the stream returned %s" % status)
            stream_rows = [row for row in json.loads(raw)["logs"] if row.get("stream") and row.get("status") == "success"]
            require(stream_rows, "the stream produced no successful log row: %s" % raw[:300])
            newest = stream_rows[0]
            require(isinstance(newest.get("first_token_ms"), int) and
                    0 <= newest["first_token_ms"] <= newest["duration_ms"],
                    "stream row has no consistent first_token_ms: %s" % newest)
            require("output_tokens_per_second" in newest, "stream row lost its derived rate: %s" % newest)
            require(newest["output_tokens"] == 5 and newest["total_tokens"] == 26, newest)
            evidence["host_chat_stream"] = {"status": "PASS", "frames": len(frames),
                                            "alias_restored": True,
                                            "usage": frames[-1]["usage"],
                                            "log_first_token_recorded": True}
        except (urllib.error.HTTPError, AssertionError) as exc:
            detail = exc.read().decode(errors="replace") if isinstance(
                exc, urllib.error.HTTPError) else str(exc)
            evidence["host_chat_stream"] = {"status": "FAIL",
                                            "detail": detail[:200]}

        # ---- 4. upstream 401 / 429 status preserved end to end ----
        # ---- 5. upstream 401 / 429, each in its own isolated CPA process ----
        # A real 401 or 429 makes CPA cool the credential down, so a second
        # request in the same process would be answered by the host
        # ("auth_unavailable") and prove nothing about the plugin. Each error
        # case therefore gets a fresh host, credential and model mapping.
        evidence["host_http_status"] = {}
        for code in (429, 401):
            case = run_cpa_live_error(binary, artifact, code, version)
            evidence["host_http_status"][str(code)] = case

        # Test plugin-controlled manual disable while a quota block is active in
        # its own process, since the intentional 402 changes host scheduling.
        evidence["host_quota_manual_disable"] = _live_case(binary, artifact, version, quota_manual=True)
        # A due pause is recovered only by a fresh official available check; a
        # failing check must keep the pause and the operator's manual disable.
        evidence["host_quota_recovery"] = _live_case(binary, artifact, version, quota_recovery=True)
        # Two concurrent in-flight requests on one inference key, two different
        # upstream models, the slow one landing a structured 402 last.
        evidence["host_quota_concurrent"] = _live_case(
            binary, artifact, version, quota_concurrent=True)
        # Ordered file-snapshot replay, not a claim about native concurrent writes.
        evidence["host_quota_snapshot_replay"] = _live_case(
            binary, artifact, version, quota_snapshot_replay=True)

        # ---- 6. disable -> enable must resync the runtime ----
        # If the registration never came up there is nothing to withdraw, so these
        # legs are reported as skipped instead of inventing a verdict.
        registration_live = bool(seen and "deepseek-flash" in seen)
        if registration_live:
            status, raw, _ = request(API + "/credentials",
                                     {"id": credential_id, "disabled": True})
            require(status == 200, "disable returned %s: %s" % (status, raw))
        else:
            status = 0
        if not registration_live:
            evidence["ui_flow"]["disable_enable_delete"] = {
                "status": "SKIPPED",
                "reason": "alias never became routable; see ui_flow_failures"}
        else:
            disabled_models = client_models(timeout=20, want=(),
                                            absent=("deepseek-flash",))
            evidence["ui_flow"]["after_disable"] = {
                "models": disabled_models,
                "alias_withdrawn": "deepseek-flash" not in (disabled_models or []),
            }
            if "deepseek-flash" in (disabled_models or []):
                stage_failures.append("disabled credential still advertises the "
                                      "alias: %s" % disabled_models)

        if registration_live:
            status, raw, _ = request(API + "/credentials",
                                     {"id": credential_id, "disabled": False})
            require(status == 200, "enable returned %s: %s" % (status, raw))
            seen = client_models()
            evidence["ui_flow"]["after_enable"] = seen
            if not seen or "deepseek-flash" not in seen:
                stage_failures.append(
                    "alias did not come back after re-enabling: %s" % seen)
            try:
                code_, body_, _ = request("/v1/chat/completions", {
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False})
            except urllib.error.HTTPError as exc:
                code_, body_ = exc.code, exc.read()
            evidence["ui_flow"]["after_enable_callable"] = code_ == 200
            if code_ != 200:
                stage_failures.append(
                    "after re-enable the alias is not callable: %s %s"
                    % (code_, body_.decode(errors="replace")[:160]))

        # ---- quota / billing API over the real host transport ----
        # Placed before the redirect probe and the delete: the credential must
        # still be live and the proxy allowlist still the steady-state set.
        evidence["host_quota"] = run_quota_live(
            request, origin, proxy, credential_id, client_models, work / "auths")

        origin.billing = official_billing_fixture()
        evidence["host_management_v03"] = run_management_v03(
            request, origin, credential_id, work)

        # ---- host HTTP redirect: is Authorization re-sent across origins? ----
        # Must run BEFORE the delete: a removed credential makes the
        # /upstream-models call fail locally, so the first hop would never reach
        # the fake origin and "not followed" would be a false conclusion.
        evidence["host_http_redirect"] = probe_redirect(
            request, origin, proxy, credential_id, proxy.allow_more,
            proxy.disallow)
        # The probe's throwaway host must be gone again: the steady-state
        # allowlist is exactly the two pinned OpenDesign origins.
        evidence["host_http_redirect"]["allowlist_restored"] = (
            set(proxy.allow) == set(BASE_CONNECT_ALLOW))
        if set(proxy.allow) != set(BASE_CONNECT_ALLOW):
            stage_failures.append(
                "proxy allowlist not restored after the redirect probe: %s"
                % sorted(proxy.allow))

        # ---- 6. request-scoped retry scheduling across two real accounts ----
        # The plugin emits a marker, CPA matches it against the credential's
        # rules and decides whether to stop or rotate and whether to cool the
        # failed account. Both accounts point at the same fake origin, so one
        # account fails with the production tier limit shape and the other one
        # succeeds: the client must still get 200 and the fake origin must show
        # exactly two attempts, on different bearer keys. Runs before the
        # credential is deleted because it needs a healthy primary account.
        # ---- 5b. per-account concurrency protection ----
        # Needs the healthy primary account too, and leaves the protection off
        # again for the retry-scheduling leg below.
        evidence["host_concurrency_protection"] = run_concurrency_protection(
            request, origin, credential_id)

        evidence["host_retry_scheduling"] = run_retry_scheduling(
            request, origin, credential_id)

        status, raw, _ = request(API + "/credentials?id=" + credential_id, method="DELETE")
        require(status == 200, "deleted credential returned %s: %s" % (status, raw))
        require(not list((work / "auths").glob("*.json")), "credential file survived delete")
        after_delete = client_models(timeout=20, want=(),
                                     absent=("deepseek-flash",))
        try:
            code_, body_, _ = request("/v1/chat/completions", {
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False})
        except urllib.error.HTTPError as exc:
            code_, body_ = exc.code, exc.read()
        unreachable = {"status": code_,
                       "body_head": body_.decode(errors="replace")[:120]}
        evidence["host_credential_delete"] = {
            "auth_dir_empty": True,
            "models_after_delete": after_delete,
            "alias_withdrawn": "deepseek-flash" not in (after_delete or []),
            "call_after_delete": unreachable,
        }
        if "deepseek-flash" in (after_delete or []):
            stage_failures.append(
                "delete_model_list: credential removed and no longer callable, but "
                "CPA still advertises the alias in /v1/models: %s" % after_delete)
        if unreachable["status"] == 200:
            stage_failures.append(
                "deleted credential is still callable: %s" % unreachable)

        # Quota state must not outlive the credential either.
        try:
            status, raw, _ = request(API + "/quota?credential_id=" + credential_id)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        evidence["host_credential_delete"]["quota_after_delete"] = {
            "status": status, "body_head": raw.decode(errors="replace")[:120]}
        if status != 404:
            stage_failures.append(
                "quota for a deleted credential returned %s, want 404" % status)
        if FIXTURE_CONTROL_KEY in raw.decode(errors="replace"):
            stage_failures.append("deleted-credential quota response leaked the control key")

        # ---- final verdict: a blocked or skipped leg can never become PASS ----
        blockers = sorted(name for name in (
            "host_upstream_models", "host_chat_completions", "host_chat_stream",
            "host_quota")
            if evidence.get(name, {}).get("status") == "FAIL")
        for code, case in (evidence.get("host_http_status") or {}).items():
            if case.get("status") != "PASS":
                blockers.append("host_http_status." + code)
        if evidence.get("host_http_redirect", {}).get("status") != "PASS":
            blockers.append("host_http_redirect")
        if evidence.get("host_retry_scheduling", {}).get("status") != "PASS":
            blockers.append("host_retry_scheduling")
        if evidence.get("host_concurrency_protection", {}).get("status") != "PASS":
            blockers.append("host_concurrency_protection")
        if evidence.get("host_quota_manual_disable", {}).get("status") != "PASS":
            blockers.append("host_quota_manual_disable")
        if evidence.get("host_quota_recovery", {}).get("status") != "PASS":
            blockers.append("host_quota_recovery")
        if evidence.get("host_quota_concurrent", {}).get("status") != "PASS":
            blockers.append("host_quota_concurrent")
        if evidence.get("host_quota_snapshot_replay", {}).get("status") != "PASS":
            blockers.append("host_quota_snapshot_replay")
        if not registration_live:
            blockers.append("ui_flow.registration")
        if stage_failures:
            evidence["ui_flow_failures"] = stage_failures
            blockers.append("ui_flow")
        require(not blockers, "live legs failed: %s" % blockers)
        evidence["status"] = "PASS"
        return evidence
    except AssertionError as exc:
        evidence.setdefault("status", "FAIL")
        evidence.setdefault("failure", str(exc)[:600])
        return evidence
    finally:
        final = locals().get("holder", {}).get("process")
        if final is not None and final.poll() is None:
            final.terminate()
            try:
                final.wait(timeout=20)
            except subprocess.TimeoutExpired:
                final.kill()
                final.wait(timeout=10)
        shutil.rmtree(work, ignore_errors=True)


# The scenarios in this file were written before the per-account concurrency
# protection existed: they count upstream attempts for a single account that is
# rate limited on purpose, which the protection would now answer by holding the
# account. They therefore turn it off explicitly and state so, and
# run_concurrency_protection turns it on again to prove the new behaviour.
CONCURRENCY_OFF = {"concurrency": {"enabled": False}}


def run_concurrency_protection(request, origin, primary_id):
    """The per-account concurrency protection, observed through the live host.

    Three things only the real host can show:

      1. An account at its limit refuses locally and the host just uses another
         account: the caller still gets 200, the busy account sees no further
         upstream request, and it is not cooled down afterwards.
      2. After an upstream 429 the host is told how long to stay away
         (retry_after_seconds). With the plugin's own hold switched off again,
         the host alone must still leave that account alone, well past the one
         second its own backoff would have used.
      3. After a request completed, the account rests. Its refusal carries the
         remaining rest as a cooldown, so the host skips it instead of offering
         it to every following request; when every account rests the caller
         gets a 429 with Retry-After, and after the rest the account serves.
    """
    result = {"status": "FAIL"}

    def call(path, body=None, method=None, timeout=90):
        try:
            return request(path, body=body, method=method, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers or {})

    def config(body=None):
        status, raw, _ = call(API + "/config", body)
        require(status == 200, "config returned %s: %s" % (status, raw[:300]))
        return json.loads(raw)["concurrency"]

    def chat(stream=False, timeout=120):
        return call("/v1/chat/completions", {
            "model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}],
            "stream": stream}, timeout=timeout)

    def attempts_since(mark):
        return [r["authorization"] for r in origin.requests[mark:]
                if r["path"].endswith("/chat/completions") and r.get("authorization")]

    first_key = "Bearer " + FIXTURE_KEY
    second_secret = FIXTURE_KEY + "-gate"
    second_key = "Bearer " + second_secret
    second_id = None
    parked = None
    try:
        status, raw, _ = call(API + "/credentials", {"label": "fixture-gate", "api_key": second_secret})
        require(status == 201, "second credential create returned %s: %s" % (status, raw[:200]))
        second_id = json.loads(raw)["id"]
        require(second_secret not in raw.decode(), "credential response leaked a key")

        defaults = config()
        assert_keys(defaults, ["enabled", "max_in_flight", "hold_seconds", "max_hold_seconds", "rest_seconds",
                               "owner", "limits", "stats"], "concurrency config")
        assert_keys(defaults["stats"], ["since", "held_now", "rejected_at_limit", "rejected_while_held",
                                        "rejected_at_rest", "upstream_rate_limited", "holds_started"],
                    "concurrency stats")
        require(defaults["owner"] == "plugin", defaults)
        # Parts 1 and 2 are about the limit and the hold, and send requests to
        # an account right after another one completed, so the rest is off.
        policy = config({"concurrency": {"enabled": True, "max_in_flight": 1, "rest_seconds": 0,
                                         "hold_seconds": 60, "max_hold_seconds": 300}})
        require(policy["enabled"] is True and policy["max_in_flight"] == 1 and policy["hold_seconds"] == 60
                and policy["rest_seconds"] == 0, policy)
        status, raw, _ = call(API + "/config", {"concurrency": {"rest_seconds": 3601}})
        require(status == 400, "an out-of-range rest was accepted: %s %s" % (status, raw[:200]))
        status, raw, _ = call(API + "/config", {"concurrency": {"max_in_flight": 0}})
        require(status == 400, "a zero limit was accepted: %s %s" % (status, raw[:200]))

        # Both accounts must be schedulable before anything is measured: a
        # freshly created credential reaches the host asynchronously.
        deadline = time.monotonic() + 60
        seen = set()
        while time.monotonic() < deadline and len(seen) < 2:
            mark = len(origin.requests)
            status, raw, _ = chat()
            require(status == 200, "warm-up request failed: %s %s" % (status, raw[:200]))
            seen.update(attempts_since(mark))
        require(seen == {first_key, second_key}, "both accounts never became schedulable: %s" % sorted(seen))

        # ---- 1. at the limit: rotate, do not cool down --------------------
        arrived, release = threading.Event(), threading.Event()
        holder = {"key": None}

        def park_first(key):
            if holder["key"] is None:
                holder["key"] = key
                arrived.set()
                return release
            return None

        origin.park_chat = park_first
        parked = {}

        def run_parked():
            parked["answer"] = chat(timeout=150)

        worker = threading.Thread(target=run_parked, daemon=True)
        worker.start()
        require(arrived.wait(30), "the parked request never reached the upstream")
        busy_key = holder["key"]
        free_key = second_key if busy_key == first_key else first_key
        before = config()["stats"]
        mark = len(origin.requests)
        for index in range(6):
            status, raw, _ = chat()
            require(status == 200, "request %d failed while one account was busy: %s %s"
                    % (index, status, raw[:300]))
        during = attempts_since(mark)
        require(during == [free_key] * 6,
                "with one account at its limit the upstream saw %s, want six on the free account"
                % during)
        after = config()["stats"]
        refused = after["rejected_at_limit"] - before["rejected_at_limit"]
        # Weighted round-robin must have offered the busy account at least once
        # in six requests; each such offer is a local refusal, not an upstream call.
        require(refused >= 1, "no request was refused at the limit: %s -> %s" % (before, after))
        require(after["upstream_rate_limited"] == before["upstream_rate_limited"]
                and after["holds_started"] == before["holds_started"], (before, after))
        result["refused_at_limit"] = refused
        status, raw, _ = call(API + "/runtime")
        require(status == 200, "runtime returned %s" % status)
        runtime = json.loads(raw)
        require(runtime["concurrency"] == {"enabled": True, "max_in_flight": 1, "rest_seconds": 0},
                runtime["concurrency"])
        rows = {row["id"]: row for row in runtime["credentials"]}
        for row in rows.values():
            assert_keys(row["concurrency"], ["in_flight", "peak_in_flight", "held_until", "resting_until",
                                             "probing", "consecutive_rejections"], "runtime concurrency row")
        busy_id = primary_id if busy_key == first_key else second_id
        require(rows[busy_id]["concurrency"]["in_flight"] == 1 and rows[busy_id]["concurrency"]["held_until"] is None,
                rows[busy_id]["concurrency"])
        # The refusals are counted, not listed in the request log.
        status, raw, _ = call(API + "/request-logs?limit=50")
        require(status == 200, "request-logs returned %s" % status)
        kinds = {entry.get("error_kind") for entry in json.loads(raw)["logs"]}
        require("account_busy" not in kinds and "account_held" not in kinds,
                "local refusals were written to the request log: %s" % sorted(k for k in kinds if k))
        release.set()
        worker.join(60)
        require(not worker.is_alive(), "the parked request never finished")
        require(parked["answer"][0] == 200, "the parked request failed: %s" % (parked["answer"][0],))
        origin.park_chat = None
        # Not cooled: the account that was only busy is used again right away.
        mark = len(origin.requests)
        for _ in range(6):
            status, raw, _ = chat()
            require(status == 200, "request after the busy period failed: %s %s" % (status, raw[:200]))
        again = attempts_since(mark)
        require(busy_key in again, "the account that was only busy was not used again: %s" % again)
        result["busy_account_not_cooled"] = True

        # ---- 2. upstream 429: hold, and tell the host how long ------------
        # Always the throwaway account: the host will stay away from the limited
        # account for a minute, and the scenario after this one needs the
        # primary account available. (Letting the host's rotation decide which
        # account met the 429 left the primary cooled in about half the runs.)
        failed = {"count": 0}

        def reject_second_once(key):
            if key == second_key and failed["count"] < 1:
                failed["count"] += 1
                return True
            return False

        origin.rate_limit = reject_second_once
        before = config()["stats"]
        held_key, other_key = second_key, first_key
        tried = None
        for _ in range(8):
            mark = len(origin.requests)
            status, raw, headers = chat()
            require(status == 200, "a request failed while one account was rate limited: %s %s"
                    % (status, raw[:300]))
            tried = attempts_since(mark)
            if failed["count"]:
                break
            # The rotation offered the primary first: a plain success, try again.
            require(tried == [first_key], "unexpected attempts before the 429: %s" % tried)
        require(failed["count"] == 1, "the host never offered the second account in eight requests")
        require(tried == [held_key, other_key], "expected the 429 then the other account, got %s" % tried)
        after = config()["stats"]
        require(after["upstream_rate_limited"] - before["upstream_rate_limited"] == 1
                and after["holds_started"] - before["holds_started"] == 1 and after["held_now"] == 1,
                "the 429 did not start exactly one hold: %s -> %s" % (before, after))
        status, raw, _ = call(API + "/runtime")
        rows = {row["id"]: row for row in json.loads(raw)["credentials"]}
        held_id = primary_id if held_key == first_key else second_id
        held_row = rows[held_id]["concurrency"]
        require(held_row["held_until"] and held_row["consecutive_rejections"] == 1, held_row)
        remaining = (parse_rfc3339(held_row["held_until"]) - dt.datetime.now(dt.timezone.utc)).total_seconds()
        require(40 < remaining <= 61, "the hold has %.1f s left, want about 60" % remaining)
        result["hold_seconds_left"] = round(remaining, 1)

        # Now take the plugin's own hold away. From here on only the host can be
        # keeping traffic off the held account. Its own backoff for a first 429
        # is one second; three seconds later it would be using the account again
        # unless it honoured the 61 seconds it was given.
        off = config({"concurrency": {"enabled": False}})
        require(off["enabled"] is False and off["stats"]["held_now"] == 0, off)
        origin.rate_limit = None
        time.sleep(3)
        mark = len(origin.requests)
        for index in range(8):
            status, raw, _ = chat()
            require(status == 200, "request %d after the 429 failed: %s %s" % (index, status, raw[:200]))
        later = attempts_since(mark)
        require(later == [other_key] * 8,
                "three seconds after the 429 the host used the limited account again (%s); "
                "it did not apply the cooldown it was given" % later)
        result["host_honoured_retry_after"] = True

        # ---- 3. the rest after a completed request ------------------------
        # A third account that nothing above has touched, so neither the host
        # nor the plugin holds any state for it. The two used so far are taken
        # out of rotation by their operator switch.
        for account in (primary_id, second_id):
            status, raw, _ = call(API + "/credentials", {"id": account, "disabled": True})
            require(status == 200, "disable returned %s: %s" % (status, raw[:200]))
        third_secret = FIXTURE_KEY + "-rest"
        third_key = "Bearer " + third_secret
        status, raw, _ = call(API + "/credentials", {"label": "fixture-rest", "api_key": third_secret})
        require(status == 201, "third credential create returned %s: %s" % (status, raw[:200]))
        third_id = json.loads(raw)["id"]
        rest_seconds = 14
        policy = config({"concurrency": {"enabled": True, "max_in_flight": 4, "rest_seconds": rest_seconds,
                                         "hold_seconds": 60, "max_hold_seconds": 300}})
        require(policy["rest_seconds"] == rest_seconds and policy["stats"]["held_now"] == 0, policy)
        # The first request to reach the new account completes and starts its rest.
        deadline = time.monotonic() + 60
        served = None
        while time.monotonic() < deadline and served is None:
            mark = len(origin.requests)
            status, raw, _ = chat()
            if status == 200 and attempts_since(mark) == [third_key]:
                served = time.monotonic()
            else:
                time.sleep(0.5)
        require(served is not None, "the third account never served a request")
        before = config()["stats"]
        mark = len(origin.requests)
        statuses, retry_after = [], []
        for _ in range(8):
            status, raw, headers = chat()
            statuses.append(status)
            retry_after.append(next((v for k, v in headers.items() if k.lower() == "retry-after"), None))
        after = config()["stats"]
        require(attempts_since(mark) == [], "a resting account reached the upstream: %s" % attempts_since(mark))
        require(statuses == [429] * 8, "requests to a resting account returned %s, want eight 429" % statuses)
        refused = after["rejected_at_rest"] - before["rejected_at_rest"]
        # The first refusal carries the remaining rest as a cooldown. If the host
        # honours it, the other seven requests are answered by the host itself
        # and never reach the plugin. Without it all eight would.
        require(1 <= refused <= 2,
                "eight requests to a resting account reached the plugin %d times; "
                "the host did not apply the cooldown it was given" % refused)
        waits = [int(v) for v in retry_after if v and v.isdigit()]
        require(waits and all(1 <= w <= rest_seconds for w in waits),
                "the 429s carry Retry-After %s, want values within the %d s rest" % (retry_after, rest_seconds))
        status, raw, _ = call(API + "/runtime")
        rows = {row["id"]: row for row in json.loads(raw)["credentials"]}
        resting = rows[third_id]["concurrency"]
        require(resting["resting_until"] and resting["held_until"] is None and resting["consecutive_rejections"] == 0,
                "the account is not reported as resting: %s" % resting)
        result["rest_refusals_for_eight_requests"] = refused
        result["rest_retry_after"] = sorted(set(waits))
        # After the rest the same account serves again, with no probe and no hold.
        time.sleep(max(0.0, rest_seconds + 2 - (time.monotonic() - served)))
        deadline = time.monotonic() + 30
        status = None
        while time.monotonic() < deadline:
            mark = len(origin.requests)
            status, raw, _ = chat()
            if status == 200:
                break
            time.sleep(0.5)
        require(status == 200 and attempts_since(mark) == [third_key],
                "after the rest the account did not serve: %s %s" % (status, attempts_since(mark)))
        final = config()["stats"]
        require(final["holds_started"] == after["holds_started"] and final["upstream_rate_limited"] == after["upstream_rate_limited"],
                "the rest scenario caused an upstream rejection: %s -> %s" % (after, final))
        result["served_again_after_rest"] = True
        call(API + "/credentials?id=" + third_id, method="DELETE")
        # Hand the primary account back the way it was found: enabled, the
        # protection off, and demonstrably serving. The second account stays
        # disabled; it is deleted below.
        status, raw, _ = call(API + "/credentials", {"id": primary_id, "disabled": False})
        require(status == 200, "re-enable returned %s: %s" % (status, raw[:200]))
        status, raw, _ = call(API + "/config", CONCURRENCY_OFF)
        require(status == 200, "could not switch the concurrency protection off: %s" % status)
        deadline = time.monotonic() + 60
        served = False
        while time.monotonic() < deadline and not served:
            mark = len(origin.requests)
            status, raw, _ = chat()
            served = status == 200 and attempts_since(mark) == [first_key]
            if not served:
                time.sleep(0.5)
        require(served, "the primary account did not serve again after the scenario: %s" % status)
        result["status"] = "PASS"
    except AssertionError as exc:
        result["failure"] = str(exc)[:400]
    finally:
        origin.park_chat = None
        origin.rate_limit = None
        try:
            release.set()
        except NameError:
            pass
        # Leave the instance as the following scenarios expect it.
        call(API + "/config", CONCURRENCY_OFF)
        if second_id:
            call(API + "/credentials?id=" + second_id, method="DELETE")
    return result


def run_retry_scheduling(request, origin, primary_id):
    """Two real accounts, one upstream failure, observed through the live host.

    The plugin only classifies the failure and stamps a stable marker; CPA owns
    the decision. A 400 with the production tier-limit body must therefore end
    as a 200 for the caller, because the matched rule tells CPA to continue with
    the next credential. The fake origin records the bearer key of every
    attempt, which is the evidence that two different accounts were used.
    """
    result = {"status": "FAIL"}

    def call(path, body=None, method=None, timeout=90):
        try:
            return request(path, body=body, method=method, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers or {})

    second_key = FIXTURE_KEY + "-second"
    status, raw, _ = call(API + "/credentials",
                          {"label": "fixture-second", "api_key": second_key})
    require(status == 201, "second credential create returned %s: %s" % (status, raw))
    second_id = json.loads(raw)["id"]
    require(FIXTURE_KEY not in raw.decode() and second_key not in raw.decode(),
            "credential response leaked a key")

    def inference_attempts():
        return [r for r in origin.requests
                if r["path"].endswith("/chat/completions") and r.get("authorization")]

    def rule_view():
        status, raw, _ = call(API + "/error-rules")
        require(status == 200, "error-rules returned %s: %s" % (status, raw[:200]))
        return json.loads(raw)

    try:
        # Both accounts must be schedulable before a failure is injected. The
        # host cools the account that fails for about a minute, longer than the
        # rounds below can wait, so a failure injected while the freshly created
        # second account is not registered yet can never recover: the first
        # account is cooled alone, then the second one is.
        deadline = time.monotonic() + 60
        ready = set()
        while time.monotonic() < deadline and len(ready) < 2:
            mark = len(inference_attempts())
            status, raw, _ = call("/v1/chat/completions", {
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False}, timeout=120)
            require(status == 200, "warm-up request failed: %s %s" % (status, raw[:200]))
            ready.update(a["authorization"] for a in inference_attempts()[mark:])
        require(ready == {"Bearer " + FIXTURE_KEY, "Bearer " + second_key},
                "both accounts never became schedulable: %s" % sorted(ready))

        # The production failure: 400 with a bracketed code in the message and a
        # generic type, exactly what OpenDesign returned for 11/10 concurrency.
        # Only the first attempt of a run fails, so a request that rotates
        # recovers and a request that stops does not.
        def failing_runs(rounds=40):
            """Wait until the failing account and its replacement are both usable.

            A freshly created credential reaches the host asynchronously, so the
            first attempt can legitimately fail with no second candidate. Each
            round fails the account that answers first, then reports what the
            host did: two attempts (rotated) or one (no eligible candidate yet).
            """
            for _ in range(rounds):
                attempts_before = len(inference_attempts())
                seen = {"failures": 0}
                first_key = {"key": None}

                def fail_first(key):
                    if first_key["key"] is None:
                        first_key["key"] = key
                    if key == first_key["key"] and seen["failures"] < 1:
                        seen["failures"] += 1
                        return True
                    return False

                origin.retry_fail = fail_first
                status, raw, _ = call("/v1/chat/completions", {
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False}, timeout=120)
                attempts = inference_attempts()[attempts_before:]
                keys = [a["authorization"] for a in attempts]
                if status == 200:
                    return attempts, keys, status, raw, first_key["key"]
                time.sleep(1)
            return attempts, keys, status, raw, first_key["key"]

        attempts, keys, status, raw, failing_key = failing_runs()
        result["attempts"] = len(attempts)
        result["distinct_keys"] = len(set(keys))
        result["surfaced_status"] = status
        require(status == 200, "the retry did not recover: %s %s" % (status, raw[:300]))
        require(len(attempts) == 2, "expected exactly two upstream attempts, got %d" % len(attempts))
        require(len(set(keys)) == 2, "both attempts used the same credential: %s" % keys)
        require(("Bearer " + FIXTURE_KEY) in keys and ("Bearer " + second_key) in keys,
                "unexpected credential set: %s" % keys)
        body = json.loads(raw)
        require(body["model"] == "deepseek-flash" and body["usage"]["total_tokens"] == 19, body)

        # Cooling: with a continue-and-cooldown rule the account that failed must
        # be skipped on the next request. Which of the two the host picked first
        # is not deterministic under weighted-round-robin, so the expectation is
        # expressed against the key that actually failed.
        view = rule_view()
        require(not view["sync"]["failed"], view["sync"])
        healthy_key = ("Bearer " + second_key) if failing_key == "Bearer " + FIXTURE_KEY \
            else "Bearer " + FIXTURE_KEY
        result["failing_key_was_primary"] = failing_key == "Bearer " + FIXTURE_KEY
        attempts_before = len(inference_attempts())
        status, raw, _ = call("/v1/chat/completions", {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False}, timeout=120)
        require(status == 200, "second call failed: %s %s" % (status, raw[:200]))
        after = inference_attempts()[attempts_before:]
        require(len(after) == 1 and after[0]["authorization"] == healthy_key,
                "the cooled account was used again: %s" % [a["authorization"] for a in after])
        require(all(a["authorization"] != failing_key for a in after),
                "the cooled account was retried: %s" % [a["authorization"] for a in after])
        result["cooled_account_skipped"] = True

        # An explicit stop rule must not rotate: the caller sees the failure.
        stop_rules = [{"status": 400, "match": ["[upstream:tier_limit_exceeded]"],
                       "action": "stop"}]
        status, raw, _ = call(API + "/error-rules", {"rules": stop_rules}, method="PUT")
        require(status == 200, "stop policy rejected: %s %s" % (status, raw[:200]))
        origin.retry_fail = lambda key: True
        attempts_before = len(inference_attempts())
        status, raw, _ = call("/v1/chat/completions", {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False}, timeout=120)
        stop_attempts = inference_attempts()[attempts_before:]
        require(status == 400, "a stop rule still rotated: %s %s" % (status, raw[:200]))
        require(len(stop_attempts) == 1, "a stop rule made %d attempts" % len(stop_attempts))
        result["stop_action_did_not_rotate"] = True
        require("[upstream:tier_limit_exceeded]" in raw.decode(errors="replace"),
                "the stop response lost the marker: %s" % raw[:200])

        # Restore the built-in policy and remove the extra account.
        status, raw, _ = call(API + "/error-rules/reset", {}, method="POST")
        require(status == 200, "reset failed: %s %s" % (status, raw[:200]))
        origin.retry_fail = None
        status, raw, _ = call(API + "/credentials?id=" + second_id, method="DELETE")
        require(status == 200, "second credential delete returned %s: %s" % (status, raw[:200]))
        result["status"] = "PASS"
    except AssertionError as exc:
        result["failure"] = str(exc)[:300]
    finally:
        origin.fail = {}
        if hasattr(origin, "retry_fail"):
            origin.retry_fail = None
    return result


def run_quota_live(request, origin, proxy, credential_id, client_models, auth_dir):
    """Optional billing/quota flow against the real host and the fake billing API.

    Every value here is a fixture. No production control key is read; the only
    control key that exists is FIXTURE_CONTROL_KEY, and it must never come back
    in a status/list/model/console/client/quota response, only as a boolean fact.

    Network expectations are asserted as deltas of requests that actually
    reached the fake amr-api origin, so "no network" is evidence, not a claim.
    """
    result = {"status": "FAIL"}
    fixture = official_billing_fixture()
    origin.billing = fixture

    def hits():
        return billing_hits(origin)

    def call(path, body=None, method=None, timeout=90):
        try:
            return request(path, body=body, method=method, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers or {})

    def no_control_key(raw, label):
        text = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
        require(FIXTURE_CONTROL_KEY not in text,
                "%s response leaked the control key" % label)

    def quota(query, label):
        status, raw, _ = call(API + "/quota?" + query)
        require(status == 200, "quota %s returned %s: %s" % (label, status, raw[:300]))
        no_control_key(raw, "quota " + label)
        body = json.loads(raw)
        assert_keys(body, ["credential_id", "billing_configured", "workspace_id",
                           "state", "fetched_at", "next_refresh_at", "wallet",
                           "funding"], "quota %s" % label)
        for part in ("wallet", "funding"):
            assert_keys(body[part], ["state", "fetched_at", "data", "error"],
                        "quota %s.%s" % (label, part))
        return body

    def no_billing_network(before, label):
        require(len(hits()) == before,
                "%s issued %d unexpected billing request(s): %r"
                % (label, len(hits()) - before,
                   [(h["host"], h["path"]) for h in hits()[before:]]))

    # ---- 1. legacy credential without a control key: never touches the wire ----
    before = len(hits())
    old = quota("credential_id=" + credential_id, "legacy")
    require(old["state"] == "not_configured", old)
    require(old["billing_configured"] is False, old)
    require(old["workspace_id"] == "", old)
    require(old["wallet"]["state"] == "not_configured", old["wallet"])
    require(old["funding"]["state"] == "not_configured", old["funding"])
    for part in ("wallet", "funding"):
        require(old[part]["data"] is None and old[part]["error"] is None, old[part])
        require(old[part]["fetched_at"] is None, old[part])
    require(old["fetched_at"] is None and old["next_refresh_at"] is None, old)
    old_refresh = quota("credential_id=%s&refresh=1" % credential_id, "legacy-refresh")
    require(old_refresh["state"] == "not_configured", old_refresh)
    no_billing_network(before, "unconfigured quota")
    require("amr-api.open-design.ai:443" not in proxy.connects,
            "a billing CONNECT happened without a configured control key")
    result["not_configured"] = {
        "state": old["state"], "billing_requests": 0,
        "connect_to_billing_origin": False}

    # ---- 2. empty label/api_key update must preserve both; then set billing ----
    status, raw, _ = call(API + "/credentials", method="POST",
                          body={"id": credential_id, "label": "", "api_key": ""})
    require(status == 200, "empty-label update returned %s: %s" % (status, raw[:300]))
    no_control_key(raw, "credential update")
    require(json.loads(raw)["label"] == "fixture", raw.decode()[:200])
    require(FIXTURE_KEY not in raw.decode(), "credential update leaked the api key")
    result["empty_update"] = {"status": 200, "label_preserved": True,
                              "api_key_echoed": False}

    status, raw, _ = call(API + "/credentials", method="POST", body={
        "id": credential_id, "label": "", "api_key": "",
        "control_key": FIXTURE_CONTROL_KEY, "workspace_id": FIXTURE_WORKSPACE_ID})
    require(status == 200, "billing configure returned %s: %s" % (status, raw[:300]))
    no_control_key(raw, "billing configure")
    configured = json.loads(raw)
    require(configured["billing_configured"] is True, configured)
    require(configured["workspace_id"] == FIXTURE_WORKSPACE_ID, configured)
    require(configured["label"] == "fixture", configured)

    # Secrets live only in the CPA auth-dir behind host.auth.save; nothing that
    # a browser or client can reach may carry them.
    stored = [f.read_text() for f in sorted(Path(auth_dir).glob("*.json"))]
    require(stored and any(FIXTURE_CONTROL_KEY in text for text in stored),
            "control key did not land in the CPA auth-dir")
    require(any(FIXTURE_KEY in text for text in stored),
            "empty api_key update dropped the inference key")
    for label, path in (("status", API + "/status"),
                        ("credentials", API + "/credentials"),
                        ("models", API + "/models"),
                        ("console", CONSOLE)):
        status, raw, _ = call(path)
        require(status == 200, "%s returned %s" % (label, status))
        no_control_key(raw, label)
    status, raw, _ = call("/v1/models")
    require(status == 200, "client model list returned %s" % status)
    no_control_key(raw, "client model list")

    # A newly configured credential is needs_refresh, not a guessed balance, and
    # an ordinary GET still must not open a connection.
    before = len(hits())
    pending = quota("credential_id=" + credential_id, "configured")
    require(pending["state"] == "needs_refresh", pending)
    require(pending["billing_configured"] is True, pending)
    require(pending["wallet"]["state"] == "needs_refresh", pending["wallet"])
    require(pending["funding"]["state"] == "needs_refresh", pending["funding"])
    require(pending["wallet"]["data"] is None, pending["wallet"])
    no_billing_network(before, "plain GET before refresh")
    result["configure"] = {"billing_configured": True, "workspace_id_set": True,
                           "control_key_in_auth_dir": True,
                           "control_key_in_responses": False,
                           "initial_state": pending["state"]}

    # ---- 3. first refresh=1 is the only place that hits the fake billing API --
    before = len(hits())
    first = quota("credential_id=%s&refresh=1" % credential_id, "first-refresh")
    require(first["state"] == "available", first)
    require(first["wallet"]["state"] == "available", first["wallet"])
    require(first["funding"]["state"] == "available", first["funding"])
    wallet = first["wallet"]["data"]
    assert_keys(wallet, ["balanceUsd", "updatedAt"], "wallet.data")
    require(wallet["balanceUsd"] == "12.345", wallet)
    require(wallet["updatedAt"] is None, wallet)
    funding = first["funding"]["data"]
    assert_keys(funding, ["balanceUsd", "funding", "modelCovered", "fundingCheck",
                          "codingPlan"], "funding.data")
    assert_keys(funding["codingPlan"], ["tier", "windows"], "funding.codingPlan")
    require(funding["balanceUsd"] == "12.345", funding)
    require(funding["funding"] == "coding_plan", funding)
    require(funding["modelCovered"] is None, funding)
    require(funding["fundingCheck"] == "available", funding)
    require(funding["codingPlan"]["tier"] == "plus", funding)
    windows = funding["codingPlan"]["windows"]
    require(len(windows) == 1, windows)
    window = windows[0]
    assert_keys(window, ["policyId", "durationSeconds", "resetMode", "usedCredits",
                         "limitCredits", "remainingCredits", "windowStart",
                         "resetsAt", "forecast"], "funding window")
    require(window["policyId"] == "test-5h", window)
    require(window["durationSeconds"] == 18000, window)
    require(window["resetMode"] == "anchored_recurring", window)
    require(window["usedCredits"] == "200", window)
    require(window["limitCredits"] == "1000", window)
    require(window["remainingCredits"] == "800", window)
    require(window["windowStart"] == "2026-11-02T00:00:00Z", window)
    require(window["resetsAt"] == "2026-11-02T05:00:00Z", window)
    assert_keys(window["forecast"], ["state"], "funding window forecast")
    require(window["forecast"]["state"] == "insufficient_samples", window["forecast"])
    require(first["fetched_at"] is not None and first["next_refresh_at"] is not None,
            first)
    require(parse_rfc3339(first["fetched_at"]) <= parse_rfc3339(first["next_refresh_at"]),
            first)
    require(first["wallet"]["fetched_at"] == first["fetched_at"], first)
    require(first["funding"]["fetched_at"] is not None, first["funding"])
    require(first["wallet"]["error"] is None and first["funding"]["error"] is None, first)
    # The refresh interval is the contract's 60 seconds. fetched_at is stamped
    # after the read, so only a bounded window can be asserted without sleeping.
    refresh_window = (parse_rfc3339(first["next_refresh_at"])
                      - parse_rfc3339(first["wallet"]["fetched_at"])).total_seconds()
    require(55 <= refresh_window <= 60,
            "next_refresh_at is %.1fs after fetched_at, want the 60s throttle window"
            % refresh_window)

    # A billing read that only half-succeeded would show up as a partial state.
    require(first["state"] == "available",
            "wallet+funding were both expected available, got %r" % first["state"])
    fresh = hits()[before:]
    require(len(fresh) == 2,
            "first refresh issued %d billing request(s), want 2: %r"
            % (len(fresh), [(h["host"], h["path"]) for h in fresh]))
    wallet_hits = [h for h in fresh if h["path"] == "/api/v1/wallet/balance"]
    funding_hits = [h for h in fresh
                    if h["path"] == "/api/v1/workspaces/%s/billing/funding-check"
                    % FIXTURE_WORKSPACE_ID]
    require(len(wallet_hits) == 1 and len(funding_hits) == 1, fresh)
    for hit in fresh:
        require(hit["host"].split(":", 1)[0] == "amr-api.open-design.ai", hit)
        require(hit["tls"], "billing request was not TLS: %r" % hit)
        require(hit["method"] == "GET", hit)
        require(hit["authorization"] == "Bearer " + FIXTURE_CONTROL_KEY,
                "billing request did not carry the control bearer (header redacted)")
        require("modelId=" not in hit["path"],
                "model-less funding read must not send modelId: %r" % hit["path"])
    require("amr-api.open-design.ai:443" in proxy.connects,
            "billing request did not go through the CONNECT proxy")
    result["first_refresh"] = {
        "state": first["state"], "wallet_balance": wallet["balanceUsd"],
        "updated_at_null": True, "tier": funding["codingPlan"]["tier"],
        "window_used": window["usedCredits"], "window_limit": window["limitCredits"],
        "window_remaining": window["remainingCredits"],
        "forecast": window["forecast"]["state"], "billing_requests": 2,
        "control_bearer": True, "via_connect": True, "tls": True,
        "model_id_param_sent": False}
    first_next = first["next_refresh_at"]
    first_fetched = first["fetched_at"]

    # ---- 4. plain GET and an immediate refresh are served from cache ----
    after_first = len(hits())
    cached = quota("credential_id=" + credential_id, "cached")
    require(cached["state"] == "available", cached)
    require(cached["fetched_at"] == first_fetched, cached)
    require(cached["wallet"]["data"] == wallet, cached["wallet"])
    throttled = quota("credential_id=%s&refresh=1" % credential_id, "throttled")
    require(throttled["state"] == "available", throttled)
    require(throttled["fetched_at"] == first_fetched, throttled)
    require(throttled["next_refresh_at"] == first_next, throttled)
    require(throttled["wallet"]["data"] == wallet, throttled["wallet"])
    require(throttled["funding"]["data"] == funding, throttled["funding"])
    no_billing_network(after_first, "cached/immediate refresh")
    result["cache"] = {"plain_get_requests": 0, "immediate_refresh_requests": 0,
                       "next_refresh_at_present": True, "state": throttled["state"]}

    # ---- 5. clear_billing drops the cache but never the inference key/alias ----
    before = len(hits())
    status, raw, _ = call(API + "/credentials", method="POST", body={
        "id": credential_id, "clear_billing": True})
    require(status == 200, "clear_billing returned %s: %s" % (status, raw[:300]))
    no_control_key(raw, "clear_billing")
    cleared = json.loads(raw)
    require(cleared["billing_configured"] is False, cleared)
    require(cleared["workspace_id"] == "", cleared)
    require(cleared["label"] == "fixture", cleared)
    for query in ("credential_id=" + credential_id,
                  "credential_id=%s&refresh=1" % credential_id):
        after_clear = quota(query, "after-clear")
        require(after_clear["state"] == "not_configured", after_clear)
        require(after_clear["billing_configured"] is False, after_clear)
        for part in ("wallet", "funding"):
            require(after_clear[part]["data"] is None, after_clear[part])
            require(after_clear[part]["fetched_at"] is None, after_clear[part])
        require(after_clear["fetched_at"] is None, after_clear)
        require("12.345" not in json.dumps(after_clear),
                "cleared quota still exposed cached billing data")
    no_billing_network(before, "clear_billing quota")
    stored = [f.read_text() for f in sorted(Path(auth_dir).glob("*.json"))]
    require(any(FIXTURE_KEY in text for text in stored),
            "clear_billing dropped the inference key")
    require(not any(FIXTURE_CONTROL_KEY in text for text in stored),
            "clear_billing left the control key in the auth-dir")
    seen_after_clear = client_models(want=("deepseek-flash",))
    require("deepseek-flash" in (seen_after_clear or []),
            "clear_billing withdrew the alias: %s" % seen_after_clear)
    try:
        code_, body_, _ = request("/v1/chat/completions", {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "after clear_billing"}],
            "stream": False})
    except urllib.error.HTTPError as exc:
        code_, body_ = exc.code, exc.read()
    require(code_ == 200,
            "inference stopped working after clear_billing: %s %s"
            % (code_, body_.decode(errors="replace")[:160]))
    require(json.loads(body_)["choices"][0]["message"]["content"] == "Hello",
            "inference after clear_billing returned an unexpected body")
    no_control_key(body_, "client chat completion after clear_billing")
    result["clear_billing"] = {
        "billing_configured": False, "cached_data_dropped": True,
        "billing_requests": 0, "inference_key_retained": True,
        "alias_retained": "deepseek-flash" in (seen_after_clear or []),
        "inference_after_clear": code_ == 200}

    # ---- 6. explicit upstream failures are classified, never accepted ----
    # Each case needs its own credential: a first failed attempt still starts the
    # 60s throttle, and the contract forbids treating a throttled read as a fresh
    # query. First-error shape (state=error, data/fetched_at null) is what the
    # live harness can prove without waiting; the stale-after-success transition
    # needs a clock, so it is covered by the Go fake-clock tests.
    defects = []

    def scratch_credential(suffix):
        status, raw, _ = call(API + "/credentials", method="POST",
                              body={"label": "err-" + suffix, "api_key": FIXTURE_KEY})
        require(status == 201, "scratch credential create returned %s" % status)
        created = json.loads(raw)["id"]
        control = FIXTURE_CONTROL_KEY + "-" + suffix
        defects.append(control)
        status, raw, _ = call(API + "/credentials", method="POST", body={
            "id": created, "control_key": control,
            "workspace_id": FIXTURE_WORKSPACE_ID})
        require(status == 200, "scratch billing configure returned %s" % status)
        return created

    failure_cases = [
        ("forbidden", {"funding_status": 403,
                       "funding_error": {"error": "forbidden"}}, "funding", "forbidden"),
        ("unauthorized", {"wallet_status": 401,
                          "wallet_error": {"error": "unauthorized"}}, "wallet", "unauthorized"),
        ("malformed", {"funding_body": {"schemaVersion": 1,
                                        "workspaceId": FIXTURE_WORKSPACE_ID}},
         "funding", "malformed"),
    ]
    error_evidence = {}
    for name, override, component, kind in failure_cases:
        scratch = scratch_credential(name)
        origin.billing = dict(official_billing_fixture(), **override)
        try:
            body = quota("credential_id=%s&refresh=1" % scratch, "error-" + name)
        finally:
            origin.billing = fixture
        part = body[component]
        require(part["state"] == "error",
                "%s did not surface as a component error: %s" % (name, part))
        require(part["data"] is None and part["fetched_at"] is None,
                "%s invented data/fetched_at on a first failure: %s" % (name, part))
        require(part["error"] and part["error"]["kind"] == kind,
                "%s error kind = %r, want %r" % (name, part["error"], kind))
        # The error shape stays closed. Since 0.5.0 a malformed failure also
        # names the check that rejected it, as one of a fixed set of plugin
        # codes; every other kind still carries exactly kind and message.
        if kind == "malformed":
            assert_keys(part["error"], ["kind", "message", "reason"], "%s error" % name)
            require(part["error"]["reason"] in MALFORMED_REASONS,
                    "%s malformed reason %r is not a known fixed code" % (name, part["error"]["reason"]))
        else:
            assert_keys(part["error"], ["kind", "message"], "%s error" % name)
        for secret in defects:
            require(secret not in json.dumps(body),
                    "%s quota leaked a control key" % name)
        require(body["state"] in ("partial", "error"),
                "%s top-level state = %r" % (name, body["state"]))
        error_evidence[name] = {"component": component, "kind": part["error"]["kind"],
                                "data_null": True, "state": body["state"]}
        status, raw, _ = call(API + "/credentials?id=" + scratch, method="DELETE")
        require(status == 200, "scratch credential delete returned %s" % status)
    remaining = list(Path(auth_dir).glob("*.json"))
    require(len(remaining) == 1,
            "scratch credentials left behind %r" % [f.name for f in remaining])
    result["error_classification"] = error_evidence

    result["status"] = "PASS"
    return result


def run_cpa_live_error(binary, artifact, code, version):
    """One upstream error status, in a throwaway CPA process.

    CPA cools a credential down after a real 401/429, so statuses cannot share a
    process. Each call boots its own host, credential and mapping, and asserts
    the request actually reached the fake upstream before judging the status.
    """
    return _live_case(binary, artifact, version, fail_status=code)


def _rewrite_fixture_block(path, *, due):
    """Age a fixture quota block while the CPA process is stopped.

    normalizeQuotaBlock clamps future timestamps and requires
    blocked_at <= observed_at <= retry_at, so all three are moved together and
    the revision is refreshed. This only edits the throwaway fixture file.
    """
    data = json.loads(Path(path).read_text())
    block = data.get("quota_block")
    require(isinstance(block, dict), "fixture has no quota block to age")
    now = dt.datetime.now(dt.timezone.utc)
    def stamp(delta):
        return (now - delta).strftime("%Y-%m-%dT%H:%M:%SZ")
    block["blocked_at"] = stamp(dt.timedelta(minutes=10))
    block["observed_at"] = stamp(dt.timedelta(minutes=5))
    block["retry_at"] = stamp(dt.timedelta(seconds=30)) if due else stamp(dt.timedelta(minutes=-30))
    data["quota_block"] = block
    data["quota_revision"] = "fixture-recovery-%d" % int(time.time() * 1000)
    Path(path).write_text(json.dumps(data, indent=2))
    return block


class _LiveQuotaSnapshotReplay:
    """Replay exact fixture files through the host watcher, not native write races.

    Distinct, harmless labels in the two captured files prove that the plugin's
    management state observed each replay. A host log event alone would not
    prove auth.parse ran, and a sleep alone could hide a coalesced watcher event.
    The internal quotaDiskStale marker is not exposed by the API; we only check
    observable convergence and make no claim about that private marker.
    """

    def __init__(self, request, boot, work, credential_id, version, ungated=False):
        require(re.fullmatch(r"[A-Za-z0-9_-]+", credential_id) is not None,
                "invalid fixture credential id")
        self.request, self.boot, self.work, self.id = request, boot, work, credential_id
        self.version, self.ungated = version, ungated
        self.path = work / "auths" / (credential_id + ".json")
        self.log = work / "cpa.log"
        self.before = None
        self.last = None
        self.log_offset = None
        self.result = {"status": "FAIL", "scenario": "ordered fixture file snapshots",
                       "replay_mode": "atomic ungated" if ungated else "fixture repair temporarily gated",
                       "native_concurrent_attribution": "not tested",
                       "internal_stale_marker": "not exposed by host API"}

    def _json_request(self, path, body=None):
        try:
            status, raw, _ = self.request(path, body, timeout=3)
        except urllib.error.HTTPError as exc:
            raise AssertionError("fixture management %s returned HTTP %d" % (path, exc.code)) from None
        require(status == 200, "fixture management %s returned HTTP %d" % (path, status))
        for secret in (FIXTURE_KEY, FIXTURE_CONTROL_KEY, "smoke-case-mgmt-key", "smoke-case-client-key"):
            require(secret.encode() not in raw, "fixture management response leaked a key")
        return json.loads(raw)

    def _sample(self):
        raw = self.path.read_bytes()
        stat = self.path.stat()
        disk = json.loads(raw)
        # Do not accidentally replay anything except the credential this case
        # created under mkdtemp. Neither body nor key is ever put in evidence.
        require(disk.get("id") == self.id and disk.get("api_key") == FIXTURE_KEY and
                not disk.get("control_key"), "auth file is not the isolated fixture")
        credentials = self._json_request(API + "/credentials").get("credentials", [])
        status_rows = self._json_request(API + "/status").get("credentials", [])
        pauses = self._json_request(API + "/quota-pause").get("pauses", [])
        rows = [r for r in credentials if r.get("id") == self.id]
        statuses = [r for r in status_rows if r.get("id") == self.id]
        if not rows or not statuses:
            raise ValueError("fixture not yet visible")
        require(len(rows) == 1 and len(statuses) == 1, "fixture duplicated in management list")
        row, status_row = rows[0], statuses[0]
        matching_pauses = [r for r in pauses if r.get("credential_id") == self.id]
        require(len(matching_pauses) <= 1, "fixture appears more than once in quota list")
        sample = {"raw": raw, "disk": disk, "row": row, "status_row": status_row,
                  "listed": bool(matching_pauses),
                  "stat": (stat.st_ino, stat.st_mtime_ns, stat.st_size)}
        self.last = {
            "credential_paused": row.get("quota_paused"),
            "status_paused": status_row.get("quota_paused"),
            "quota_listed": sample["listed"],
            "disk_has_block": bool(disk.get("quota_block")),
            "disk_has_revision": bool(disk.get("quota_revision")),
            "disabled": row.get("disabled"),
            "effective_disabled": row.get("effective_disabled"),
        }
        return sample

    def _wait(self, label, predicate, *, timeout=40, quiet=2, poll=0.2):
        deadline = time.monotonic() + timeout
        last_signature = stable_since = None
        while time.monotonic() < deadline:
            try:
                sample = self._sample()
                if predicate(sample):
                    if quiet == 0:
                        return sample
                    # Observe both API and the actual file without requiring that
                    # a conservative disabled flag be false during reconciliation.
                    signature = (sample["raw"], sample["stat"], sample["row"].get("label"),
                                 sample["row"].get("quota_paused"),
                                 sample["status_row"].get("quota_paused"), sample["listed"],
                                 self._watcher_events(self.log_offset) if self.log_offset is not None else 0)
                    now = time.monotonic()
                    if signature != last_signature:
                        last_signature, stable_since = signature, now
                    elif now - stable_since >= quiet:
                        return sample
                else:
                    last_signature = stable_since = None
            except (OSError, ValueError, urllib.error.URLError):
                last_signature = stable_since = None
            time.sleep(poll)
        raise AssertionError("timed out waiting for " + label)

    @staticmethod
    def _state(sample, label, paused):
        return ((label is None or (sample["row"].get("label") == label and
                                   sample["status_row"].get("label") == label)) and
                sample["row"].get("quota_paused") is paused and
                sample["status_row"].get("quota_paused") is paused and
                sample["listed"] is paused and
                bool(sample["disk"].get("quota_block")) is paused)

    def _label(self, label):
        self._json_request(API + "/credentials", {"id": self.id, "label": label})

    def _watcher_events(self, offset):
        try:
            with self.log.open("rb") as log:
                log.seek(offset)
                return sum(1 for line in log if b"auth file changed (" in line and
                           self.path.name.encode() in line and b"processing incrementally" in line)
        except OSError:
            return 0

    def _observe_replay(self, raw, label, name, offset):
        visible = lambda s: (self._watcher_events(offset) > 0 and s["row"].get("label") == label and
                             s["status_row"].get("label") == label)
        self._wait(name + " exact file and plugin label", lambda s: visible(s) and s["raw"] == raw,
                   timeout=12, quiet=0, poll=0.02)
        # In ungated mode a successful repair can legitimately change the file
        # after that observation; still debounce the watcher and management state.
        sample = self._wait(name + " watcher event quiet", visible, timeout=12, quiet=1)
        self.result[name] = {"exact_snapshot_written": True, "watcher_event_seen": True,
                             "plugin_label_and_exact_file_observed": True,
                             "fixture_repair_temporarily_gated": not self.ungated,
                             "incremental_events_before_quiet": self._watcher_events(offset)}
        return sample

    def _replay(self, raw, label, name):
        offset = self.log.stat().st_size
        self.log_offset = offset
        if self.ungated:
            # This variant exercises a normal atomic replacement without any
            # permission interference. An unobservably fast repair is not PASS.
            temp = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".snapshot-", suffix=".tmp",
                                                 delete=False) as stream:
                    temp = Path(stream.name)
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            return self._observe_replay(raw, label, name, offset)

        # Briefly gate repairs in the *fixture* auth-dir: otherwise a correct,
        # eager repair can replace the stale body before the test can observe the
        # watcher callback. The pre-opened descriptor can still replay the exact
        # bytes; the host can read but cannot create a repair file or overwrite
        # this read-only file. Permission failures/syncing during the gate are
        # expected, but convergence after restoring permissions is mandatory.
        # This is an ordered replay with an artificial I/O gate, not a native
        # concurrent-write or operator-disable attribution experiment.
        directory = self.path.parent
        dir_mode = directory.stat().st_mode & 0o777
        file_mode = self.path.stat().st_mode & 0o777
        fd = os.open(self.path, os.O_WRONLY)
        try:
            os.fchmod(fd, 0o400)
            directory.chmod(0o500)
            probe = directory / ".snapshot-write-probe"
            try:
                probe_fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except PermissionError:
                pass
            else:
                os.close(probe_fd)
                probe.unlink()
                raise AssertionError("fixture auth-dir repair gate is ineffective; injection inconclusive")
            os.ftruncate(fd, 0)
            remaining = memoryview(raw)
            while remaining:
                written = os.write(fd, remaining)
                require(written > 0, "fixture snapshot write made no progress")
                remaining = remaining[written:]
            os.fsync(fd)
            return self._observe_replay(raw, label, name, offset)
        finally:
            try:
                directory.chmod(dir_mode)
            finally:
                try:
                    os.fchmod(fd, file_mode)
                finally:
                    os.close(fd)

    def capture_before_pause(self):
        require(self._json_request(API + "/status").get("version") == self.version,
                "isolated host loaded an unexpected plugin version")
        sample = self._wait("unpaused pre-pause fixture", lambda s:
                            self._state(s, "fixture", False) and not s["disk"].get("quota_revision"))
        self.before = sample["raw"]
        self.result["pre_pause_snapshot"] = {"quota_block": False, "quota_revision_present": False}

    def after_pause(self):
        try:
            self._wait("structured 402 persisted pause", lambda s:
                       self._state(s, "fixture", True) and bool(s["disk"].get("quota_revision")))
            self._label("fixture-paused")
            sample = self._wait("paused fixture snapshot", lambda s:
                                self._state(s, "fixture-paused", True) and
                                bool(s["disk"].get("quota_revision")))
            paused = sample["raw"]
            self.result["paused_snapshot"] = {"quota_block": True, "quota_revision_present": True}

            self._json_request(API + "/quota-pause/resume", {"credential_id": self.id})
            self._wait("explicit resume", lambda s: self._state(s, "fixture-paused", False) and
                       bool(s["disk"].get("quota_revision")))
            self.result["explicit_resume"] = True
            # Separate labels make each callback visible even when the quota
            # implementation correctly ignores/reconciles the stale block.
            self._label("fixture-resumed")
            self._wait("post-resume fixture", lambda s: self._state(s, "fixture-resumed", False) and
                       bool(s["disk"].get("quota_revision")))

            self._replay(self.before, "fixture", "pre_pause_replay")
            self._wait("pre-pause replay consumed without a block", lambda s:
                       self._state(s, None, False))
            self.result["after_pre_pause_replay"] = dict(self.last)
            self._replay(paused, "fixture-paused", "paused_replay")
            self.result["after_paused_replay"] = dict(self.last)
            # Label acceptance was only a callback witness, not a requirement on
            # the repaired account; a fix may restore other non-quota metadata.
            # A temporary conservative disabled/syncing state is allowed here,
            # but a live or on-disk pause after an explicit resume is not.
            self._wait("stale paused body must not remain paused after explicit resume", lambda s:
                       self._state(s, None, False))
            self.result["final_before_restart"] = dict(self.last)
            self.boot()
            self._wait("unpaused state after host restart", lambda s:
                       self._state(s, None, False), timeout=60)
            self.result["restart_unpaused"] = True
            self.result["status"] = "PASS"
        except (AssertionError, OSError, ValueError, urllib.error.URLError) as exc:
            self.result["failure"] = (str(exc)[:300] if isinstance(exc, AssertionError) else
                                      "fixture I/O or management decoding failed (%s)" % type(exc).__name__)
            if "paused_replay" not in self.result:
                self.result["injection_verdict"] = "inconclusive: watcher/plugin delivery not fully demonstrated"
            if self.last is not None:
                self.result["last_observation"] = dict(self.last)
        return self.result


def _live_case(binary, artifact, version, fail_status=None, quota_manual=False, quota_recovery=False,
               quota_concurrent=False, quota_snapshot_replay=False, quota_snapshot_ungated=False):
    work = Path(tempfile.mkdtemp(prefix="opendesign-cpa-case-"))
    process = proxy = origin = log = None
    result = {"status": "FAIL"}
    try:
        ca_crt, leaf_crt, leaf_key = make_test_ca(work)
        origin = TlsFakeOrigin(leaf_crt, leaf_key)
        proxy = LocalProxy()
        origin.start()
        proxy.origin_port = origin.port
        proxy.start()
        if quota_manual or quota_recovery or quota_snapshot_replay:
            fail_status = 402
            origin.fail = (402, json.dumps({"error": {"code": "insufficient_balance",
                                                     "details": {"coding_plan_exhausted": True}}}))
        elif fail_status is not None:
            origin.fail = (fail_status, json.dumps(
                {"error": {"message": "denied %d" % fail_status,
                           "type": "auth_error" if fail_status == 401 else "rate_limit"}}))
        (work / "plugins/linux/amd64").mkdir(parents=True)
        shutil.copyfile(artifact, work / "plugins/linux/amd64/open-design.so")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        management_key, client_key = "smoke-case-mgmt-key", "smoke-case-client-key"
        (work / "config.yaml").write_text("\n".join([
            "config-version: 8", "server:", "  host: 127.0.0.1", "  port: %d" % port,
            "management:", "  secret-key: %s" % management_key,
            "  allow-remote: false", "  disable-control-panel: true",
            "  disable-auto-update-panel: true",
            "requests:", "  proxy-url: http://127.0.0.1:%d" % proxy.port,
            "access:", "  api-keys:", "    - %s" % client_key,
            "oauth:", "  auth-dir: %s" % (work / "auths"),
            "routing:", "  retry:", "    request-retry: 0",
            "plugins:", "  enabled: true", "  dir: %s" % (work / "plugins"),
            "  configs:", "    %s:" % PLUGIN_ID, "      enabled: true",
            "      data_dir: %s" % (work / "data"), ""]))
        (work / "config.yaml").chmod(0o600)
        env = {k: v for k, v in os.environ.items()
               if k.lower() not in ("http_proxy", "https_proxy", "all_proxy",
                                    "no_proxy", "ssl_cert_file", "ssl_cert_dir")}
        env["SSL_CERT_FILE"] = str(ca_crt)
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
        log = (work / "cpa.log").open("wb")
        holder = {"process": None}

        def stop():
            if holder["process"] is not None and holder["process"].poll() is None:
                holder["process"].terminate()
                try:
                    holder["process"].wait(timeout=20)
                except subprocess.TimeoutExpired:
                    holder["process"].kill()
                    holder["process"].wait(timeout=10)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(path, body=None, method=None, timeout=60):
            data = json.dumps(body).encode() if body is not None else None
            token = management_key if path.startswith("/v0/") else client_key
            req = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (port, path), data=data, method=method,
                headers={"Authorization": "Bearer " + token,
                         "Content-Type": "application/json"})
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers)

        def boot(timeout=60):
            """(Re)start the unmodified host against the same fixture directory."""
            stop()
            holder["process"] = process = subprocess.Popen(
                [str(binary), "-config", str(work / "config.yaml"), "-local-model"],
                cwd=str(work), stdout=log, stderr=log, start_new_session=True, env=env)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AssertionError("case CPA exited during registration")
                try:
                    status, raw, _ = request("/v0/management/plugins", timeout=5)
                    if status == 200 and any(x["id"] == PLUGIN_ID and x["registered"]
                                             for x in json.loads(raw)["plugins"]):
                        return
                except Exception:  # noqa: BLE001 - startup race
                    pass
                time.sleep(0.25)
            raise AssertionError("case CPA never registered the plugin")

        boot()

        if quota_snapshot_replay:
            require(set(proxy.allow) == set(BASE_CONNECT_ALLOW), "fixture proxy allowlist changed")
            probe_proxy_refusal(proxy)
        status, raw, _ = request(API + "/credentials",
                                 {"label": "fixture", "api_key": FIXTURE_KEY})
        require(status == 201, "case credential create %s" % status)
        if quota_snapshot_replay:
            require(FIXTURE_KEY.encode() not in raw, "credential create response leaked a key")
        credential_id = json.loads(raw)["id"]
        status, raw, _ = request(API + "/config", CONCURRENCY_OFF)
        require(status == 200 and json.loads(raw)["concurrency"]["enabled"] is False,
                "could not switch the concurrency protection off: %s %s" % (status, raw[:200]))
        mappings = [{"id": "deepseek-flash", "upstream_id": "deepseek-v4.1-flash"}]
        if quota_concurrent:
            # Two aliases on two upstream models so one inference key can have
            # two different models in flight at the same time.
            mappings.append({"id": "glm-flash", "upstream_id": "glm-5.3-flash"})
        status, raw, _ = request(API + "/models", {"models": mappings})
        require(status == 200, "case models POST %s" % status)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status, raw, _ = request("/v1/models", method="GET")
            if status == 200 and "deepseek-flash" in {
                    m["id"] for m in json.loads(raw).get("data", [])}:
                break
            time.sleep(0.25)

        if quota_manual or quota_recovery or quota_concurrent or quota_snapshot_replay:
            # The feature remains opt-in while its documented CPA-native
            # manual-disable limitation is under review; this is an isolated
            # fixture account and deliberately exercises the plugin UI path.
            status, _, _ = request(API + "/config", {"pause": {"enabled": True}})
            require(status == 200, "case could not enable experimental quota pause")
        if quota_recovery or quota_concurrent:
            # The official billing identity is a separate operator setting; the
            # fixture key/workspace pair is what the recovery preflight uses.
            status, raw, _ = request(API + "/credentials", {
                "id": credential_id, "control_key": FIXTURE_CONTROL_KEY,
                "workspace_id": FIXTURE_WORKSPACE_ID})
            require(status == 200, "case billing configure %s" % status)
        if quota_concurrent:
            return _live_quota_concurrent(boot, stop, request, origin, work, credential_id)
        if quota_snapshot_replay:
            replay = _LiveQuotaSnapshotReplay(request, boot, work, credential_id, version,
                                             ungated=quota_snapshot_ungated)
            replay.capture_before_pause()

        before = len(origin.requests)
        # Some CPA versions expose the alias in /v1/models just before its
        # executor is routable. Retry only this local model-not-found startup
        # race, and only while the fake upstream has not been contacted.
        ready_deadline = time.monotonic() + 10
        while True:
            try:
                status, raw, _ = request("/v1/chat/completions", {
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False})
                body = raw
            except urllib.error.HTTPError as exc:
                status, body = exc.code, exc.read()
            if not (status == 400 and b"model_not_found" in body and
                    len(origin.requests) == before and time.monotonic() < ready_deadline):
                break
            time.sleep(0.2)
        result = {
            "status": "PASS" if status == fail_status else "FAIL",
            "upstream_status": fail_status,
            "surfaced_status": status,
            "reached_upstream": len(origin.requests) > before,
            "isolated_process": True,
        }
        if not quota_snapshot_replay:
            result["body_head"] = body.decode(errors="replace")[:160]
        require(result["reached_upstream"],
                "%d was answered by the host, not upstream" % fail_status)
        require(status == fail_status,
                "upstream %d surfaced as %s" % (fail_status, status))
        if quota_snapshot_replay:
            require(FIXTURE_KEY.encode() not in body, "chat response leaked a key")
            chats = [r for r in origin.requests[before:]
                     if r["method"] == "POST" and r["path"].endswith("/chat/completions") and
                     r["host"] == "amr-link.open-design.ai" and r["tls"] and
                     r["authorization"] == "Bearer " + FIXTURE_KEY and
                     json.loads(r["body"]).get("model") == "deepseek-v4.1-flash"]
            require(len(chats) == 1 and "amr-link.open-design.ai:443" in proxy.connects,
                    "structured 402 did not traverse the loopback TLS fake with the fixture key")
            replay.result.update({"reached_upstream": True, "loopback_tls_chat_count": len(chats),
                                  "proxy_allowlist_refusal_proven": True,
                                  "surfaced_status": status, "isolated_process": True})
            return replay.after_pause()
        if quota_manual:
            path = work / "auths" / (credential_id + ".json")
            def disk_state():
                try:
                    return json.loads(path.read_text())
                except (OSError, ValueError):
                    return {}
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not disk_state().get("quota_block"):
                time.sleep(0.2)
            require(bool(disk_state().get("quota_block")), "quota block was lost after host writeback")
            # Restart the unmodified host with the same fixture data to verify
            # that the plugin did not only retain the pause in its own memory.
            boot()
            deadline = time.monotonic() + 60
            restored = False
            while time.monotonic() < deadline:
                try:
                    status, raw, _ = request(API + "/credentials", timeout=5)
                    accounts = json.loads(raw).get("credentials", [])
                    row = next((item for item in accounts if item.get("id") == credential_id), {})
                    restored = status == 200 and row.get("quota_paused") is True
                    if restored:
                        break
                except (OSError, ValueError, urllib.error.URLError):
                    pass
                time.sleep(0.2)
            require(restored, "quota pause was not restored after host restart")
            result["restart_keeps_pause"] = True
            # A client request while the only account is paused. Whether the
            # host still routes it to the plugin is the host's decision and is
            # recorded, not required. What must hold either way: the upstream
            # is not contacted, and a row the plugin does write for the refusal
            # names it quota_blocked instead of blaming the upstream.
            paused_before = len(origin.requests)
            try:
                paused_status, paused_raw, _ = request("/v1/chat/completions", {
                    "model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}], "stream": False})
            except urllib.error.HTTPError as exc:
                paused_status, paused_raw = exc.code, exc.read()
            require(len(origin.requests) == paused_before, "a paused account reached the upstream")
            require(FIXTURE_KEY.encode() not in paused_raw, "paused response leaked a key")
            status, raw, _ = request(API + "/request-logs?attempted=no&limit=20")
            require(status == 200, "request-logs for the paused request returned %s" % status)
            local_rows = json.loads(raw)["logs"]
            require(all(row.get("error_kind") == "quota_blocked" for row in local_rows),
                    "a local refusal of a paused account was logged as %r" % [row.get("error_kind") for row in local_rows])
            require(all(row.get("http_status") is None and row.get("upstream_attempted") is False for row in local_rows),
                    "a local refusal carried upstream data: %s" % local_rows)
            result["paused_request"] = {
                "surfaced_status": paused_status,
                "reached_upstream": False,
                "host_routed_to_plugin": bool(local_rows),
                "logged_kinds": sorted({row.get("error_kind") for row in local_rows}),
            }
            status, _, _ = request(API + "/credentials", {"id": credential_id, "disabled": True})
            require(status == 200, "plugin manual disable failed")
            status, _, _ = request(API + "/quota-pause/resume", {"credential_id": credential_id})
            require(status == 200, "plugin quota resume failed")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                stored = disk_state()
                if stored.get("disabled") is True and not stored.get("quota_block"):
                    break
                time.sleep(0.2)
            require(stored.get("disabled") is True and not stored.get("quota_block"),
                    "quota resume did not preserve plugin-controlled manual disable")
            status, raw, _ = request(API + "/credentials")
            accounts = json.loads(raw).get("credentials", [])
            row = next((item for item in accounts if item.get("id") == credential_id), {})
            require(status == 200 and row.get("disabled") is True and row.get("quota_paused") is False,
                    "plugin runtime did not retain manual disable after quota resume")
            result["manual_disable_preserved"] = True
        if quota_recovery:
            result.update(_live_quota_recovery(boot, stop, request, origin, work, credential_id))
        return result
    except (AssertionError, OSError, ValueError, urllib.error.URLError) as exc:
        if quota_snapshot_replay and "replay" in locals():
            result = replay.result
            result["injection_verdict"] = "inconclusive: replay preconditions not demonstrated"
        result["status"] = "FAIL"
        detail = (str(exc)[:300] if isinstance(exc, AssertionError) else
                  "fixture I/O or management decoding failed (%s)" % type(exc).__name__)
        result.setdefault("failure", detail)
        return result
    finally:
        final = locals().get("holder", {}).get("process")
        if final is not None and final.poll() is None:
            final.terminate()
            try:
                final.wait(timeout=20)
            except subprocess.TimeoutExpired:
                final.kill()
                final.wait(timeout=10)
        if log is not None:
            log.close()
        for server in (proxy, origin):
            if server is not None:
                server.stop()
        shutil.rmtree(work, ignore_errors=True)


def _live_quota_concurrent(boot, stop, request, origin, work, credential_id):
    """Two in-flight requests, two upstream models, one late structured 402.

    The fast request publishes the pause first; the slow one is still in flight
    afterwards. While it is running, the official billing fixture answers
    `available` for both models, but no official query may clear the pause:
    the recovery recheck must be refused on the in-flight fence before it makes
    any billing call. Only after the slow 402 lands may the pause be reviewed,
    and then only a fresh, available answer for *both* recorded models clears it.

    Every value is a fixture. No production key, host or endpoint is touched.
    """
    import threading

    result = {"status": "FAIL"}
    path = work / "auths" / (credential_id + ".json")
    quota_body = json.dumps({"error": {"code": "insufficient_balance",
                                       "details": {"coding_plan_exhausted": True}}})

    def disk_state():
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def pause_row():
        status, raw, _ = request(API + "/quota-pause", timeout=10)
        require(status == 200, "GET /quota-pause returned %s" % status)
        rows = json.loads(raw).get("pauses") or []
        row = next((item for item in rows if item.get("credential_id") == credential_id), None)
        return row

    def wait_for(condition, timeout, label):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if condition():
                    return True
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.1)
        return False

    def chat(alias, out):
        try:
            out["status"], out["body"], _ = request("/v1/chat/completions", {
                "model": alias,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False}, timeout=120)
        except urllib.error.HTTPError as exc:
            out["status"], out["body"] = exc.code, exc.read()
        except Exception as exc:  # noqa: BLE001 - surfaced as evidence
            out["status"], out["body"] = 0, str(exc).encode()

    def model_ids_on_disk():
        block = disk_state().get("quota_block") or {}
        return sorted(block.get("model_ids") or [])

    try:
        # The official API is available for both models the whole time. This is
        # the exact shape that must NOT be able to clear a pause while an
        # inference on the same key is still running.
        origin.billing = dict(official_billing_fixture(), stamp_funding_now=True,
                              funding_check_by_model={"deepseek-v4.1-flash": "available",
                                                      "glm-5.3-flash": "available"})
        slow = {"gate": threading.Event(), "arrived": threading.Event(),
                "status": 402, "body": quota_body}
        fast = {"gate": threading.Event(), "arrived": threading.Event(),
                "status": 402, "body": quota_body}
        fast["gate"].set()  # answers immediately after recording the request
        origin.hold_chat = {"glm-5.3-flash": slow, "deepseek-v4.1-flash": fast}

        slow_out, fast_out = {}, {}
        slow_thread = threading.Thread(target=chat, args=("glm-flash", slow_out), daemon=True)
        slow_thread.start()
        require(slow["arrived"].wait(60), "the slow glm request never reached the fake origin")
        fast_thread = threading.Thread(target=chat, args=("deepseek-flash", fast_out), daemon=True)
        fast_thread.start()
        fast_thread.join(90)
        require(fast_out.get("status") == 402,
                "fast request surfaced %r" % (fast_out.get("status"),))
        require(wait_for(lambda: pause_row() is not None, 30, "fast pause"),
                "the fast request did not publish a quota pause")
        fast_row = pause_row()
        require(fast_row is not None, "no pause row after the fast 402")
        require((fast_row.get("model_id") or "") == "deepseek-v4.1-flash",
                "first pause model = %r" % (fast_row.get("model_id"),))
        result["fast_request"] = {"upstream_model": "deepseek-v4.1-flash",
                                  "surfaced_status": fast_out["status"],
                                  "pause_published": True}

        # ---- in-flight window: an available official query must not clear it ----
        require(not slow["gate"].is_set() and slow_thread.is_alive(),
                "the slow request finished before the in-flight check")
        billing_before = len(billing_hits(origin))
        try:
            status, raw, _ = request(API + "/quota-pause/recheck",
                                     {"credential_id": credential_id}, timeout=60)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        text = raw.decode(errors="replace")
        require(status == 409,
                "recheck while in flight returned %s: %s" % (status, text[:200]))
        require("在途" in text, "the in-flight refusal lost its reason: %s" % text[:200])
        require(len(billing_hits(origin)) == billing_before,
                "the refused recheck still issued %d official query(ies)"
                % (len(billing_hits(origin)) - billing_before))
        still = pause_row()
        require(still is not None, "the pause disappeared during the in-flight window")
        result["inflight_window"] = {
            "recheck_status": status,
            "official_queries": 0,
            "pause_kept": True,
            "slow_request_still_running": True,
        }

        # ---- release the slow request: its late 402 must merge, not replace ----
        slow["gate"].set()
        slow_thread.join(120)
        require(slow_out.get("status") == 402,
                "slow request surfaced %r" % (slow_out.get("status"),))
        require(wait_for(lambda: model_ids_on_disk() == ["deepseek-v4.1-flash",
                                                          "glm-5.3-flash"],
                         30, "merged model set"),
                "the pause model set is %r, want both upstream models"
                % (model_ids_on_disk(),))
        merged = pause_row()
        require(merged is not None and merged.get("multiple_models") is True,
                "the merged pause lost its multiple-model marker: %r" % (merged,))
        result["late_402"] = {
            "surfaced_status": slow_out["status"],
            "model_ids": model_ids_on_disk(),
            "multiple_models": True,
        }

        # quotaRecoveryProven requires evidence generated more than 5s after the
        # observation, so wait out that boundary instead of loosening it. The
        # late 402 just refreshed observed_at, and a failed round never moves it
        # again, so one wait covers both remaining steps.
        observed = parse_rfc3339(disk_state()["quota_block"]["observed_at"])
        while (dt.datetime.now(dt.timezone.utc) - observed).total_seconds() < 6:
            time.sleep(0.5)

        # ---- one model's `available` is not a recovery proof ----
        origin.billing = dict(official_billing_fixture(), stamp_funding_now=True,
                              funding_check_by_model={"deepseek-v4.1-flash": "available",
                                                      "glm-5.3-flash": "insufficient"})
        billing_before = len(billing_hits(origin))
        try:
            status, raw, _ = request(API + "/quota-pause/recheck",
                                     {"credential_id": credential_id}, timeout=90)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        text = raw.decode(errors="replace")
        queried = sorted({urllib.parse.parse_qs(urllib.parse.urlsplit(hit["path"]).query)["modelId"][0]
                          for hit in billing_hits(origin)[billing_before:]
                          if urllib.parse.parse_qs(urllib.parse.urlsplit(hit["path"]).query).get("modelId")})
        require(status == 409,
                "a mixed official answer returned %s: %s" % (status, text[:200]))
        require(queried == ["deepseek-v4.1-flash", "glm-5.3-flash"],
                "the recheck only queried %r" % (queried,))
        require(pause_row() is not None, "a mixed official answer cleared the pause")
        result["mixed_answer"] = {"recheck_status": status,
                                  "queried_models": queried, "pause_kept": True}

        # ---- both fresh available answers do clear it ----
        origin.billing = dict(official_billing_fixture(), stamp_funding_now=True,
                              funding_check_by_model={"deepseek-v4.1-flash": "available",
                                                      "glm-5.3-flash": "available"})
        billing_before = len(billing_hits(origin))
        status, raw, _ = request(API + "/quota-pause/recheck",
                                 {"credential_id": credential_id}, timeout=120)
        queried = sorted({urllib.parse.parse_qs(urllib.parse.urlsplit(hit["path"]).query)["modelId"][0]
                          for hit in billing_hits(origin)[billing_before:]
                          if urllib.parse.parse_qs(urllib.parse.urlsplit(hit["path"]).query).get("modelId")})
        require(status == 200, "a fresh two-model answer returned %s: %s"
                % (status, raw.decode(errors="replace")[:200]))
        require(queried == ["deepseek-v4.1-flash", "glm-5.3-flash"],
                "the successful recheck only queried %r" % (queried,))
        require(wait_for(lambda: pause_row() is None, 30, "pause cleared"),
                "the pause survived a fresh two-model available answer")
        require(wait_for(lambda: not disk_state().get("quota_block"), 30, "disk cleared"),
                "the on-disk quota block survived the recovery")
        result["recovered"] = {"recheck_status": 200,
                               "queried_models": queried,
                               "pause_cleared": True}
        result["status"] = "PASS"
        return result
    except AssertionError as exc:
        result["failure"] = str(exc)[:400]
        return result
    finally:
        origin.hold_chat = None
        for entry in (locals().get("slow"), locals().get("fast")):
            if isinstance(entry, dict) and "gate" in entry:
                entry["gate"].set()


def _live_quota_recovery(boot, stop, request, origin, work, credential_id):
    """Automatic recovery against the unmodified host and the fake official API.

    The pause is a persisted plugin block, so the case ages it while the host is
    stopped and lets the plugin's own worker run the preflight. A failing
    official answer must keep the pause; a fresh available answer must clear it
    while preserving the operator's plugin-console disable choice.

    This is an isolated fixture account. It does not cover a CPA-native
    re-disable (the plugin cannot attribute that), and it is not production
    acceptance.
    """
    result = {"status": "FAIL"}
    path = work / "auths" / (credential_id + ".json")

    def disk_state():
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def account_row():
        status, raw, _ = request(API + "/credentials", timeout=5)
        accounts = json.loads(raw).get("credentials", [])
        return next((item for item in accounts if item.get("id") == credential_id), {})

    def wait_for(condition, timeout, label):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if condition():
                    return True
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.25)
        return False

    try:
        # The plugin pauses the account in memory at once; the host writes the
        # auth file a few tens of milliseconds later. Reading the file right
        # after the 402 returned raced that write (2 of 6 runs failed, on the
        # 0.5.0 artifact and script as well), so wait for it, bounded.
        require(wait_for(lambda: bool(disk_state().get("quota_block")), 10, "persisted quota block"),
                "recovery case started without a persisted quota block")
        status, _, _ = request(API + "/credentials", {"id": credential_id, "disabled": True})
        require(status == 200, "plugin manual disable before recovery failed")

        # 1. Due pause + failing official check -> still paused.
        stop()
        _rewrite_fixture_block(path, due=True)
        origin.billing = dict(official_billing_fixture(), stamp_funding_now=True,
                              funding=dict(official_billing_fixture()["funding"], fundingCheck="insufficient"))
        # Sample the counter before the boot: the worker may run its first
        # sweep as soon as the plugin registers, and a failed round is then
        # deliberately backed off, so a later baseline could miss it.
        before = len(billing_hits(origin))
        boot()
        saw_check = wait_for(lambda: len(billing_hits(origin)) > before, 90, "automatic funding-check")
        require(saw_check, "the plugin never ran an automatic funding-check after the pause became due")
        # Give the worker a moment to finish the attempt before judging the state.
        require(wait_for(lambda: (account_row().get("quota_pause") or {}).get("recheck_status"), 30,
                         "recheck status"),
                "a failing official check produced no recheck status")
        row = account_row()
        require(row.get("quota_paused") is True, "a failing official check cleared the pause")
        require(row.get("disabled") is True, "a failing official check changed the manual disable")
        require(bool(disk_state().get("quota_block")), "a failing official check removed the on-disk block")
        result["failed_check_kept_pause"] = True
        result["failed_check_status"] = (row.get("quota_pause") or {}).get("recheck_status")

        # 2. Due pause + fresh available official check -> cleared, manual disable kept.
        stop()
        _rewrite_fixture_block(path, due=True)
        origin.billing = dict(official_billing_fixture(), stamp_funding_now=True)
        boot()
        cleared = wait_for(lambda: account_row().get("quota_paused") is False, 120, "automatic recovery")
        require(cleared, "a fresh available official check did not clear the pause")
        row = account_row()
        require(row.get("disabled") is True, "automatic recovery dropped the operator's manual disable")
        require(wait_for(lambda: not disk_state().get("quota_block"), 30, "on-disk recovery"),
                "automatic recovery left the on-disk quota block")
        require(disk_state().get("disabled") is True, "automatic recovery enabled a manually disabled account")
        result["fresh_available_cleared_pause"] = True
        result["manual_disable_preserved"] = True
        result["status"] = "PASS"
        return result
    except AssertionError as exc:
        result["failure"] = str(exc)[:300]
        return result


def probe_redirect(request, origin, proxy, credential_id, allow_redirect_host, disallow_host=None):
    """Ask the real host to follow a 307 to a *different* origin and see whether
    the bearer key is re-sent. Both hosts reach the same loopback fake origin
    through the same CONNECT proxy, so nothing can leave the box.

    The first hop is a hard precondition: if the fake origin never received the
    307 request with the bearer token, the probe FAILS. It must never be reported
    as "the host refused to follow the redirect", which is what a locally
    rejected call (e.g. a deleted credential) would otherwise look like.

    The probe host is allow-listed only for the duration of this call, so the
    proxy's steady-state allowlist stays the two pinned OpenDesign origins.
    """
    target = "https://redirect-probe.example.test/v1/models"
    allow_redirect_host("redirect-probe.example.test:443")
    origin.redirect_to = target
    try:
        before = len(origin.requests)
        try:
            status, raw, _ = request(API + "/upstream-models?credential_id=" + credential_id)
        except urllib.error.HTTPError as exc:
            status = exc.code
        hops = origin.requests[before:]
        first = [h for h in hops if h["host"] == "amr-link.open-design.ai"]
        second = [h for h in hops if (h.get("host") or "").startswith("redirect-probe")]
        first_hop = {
            "host": first[0]["host"] if first else None,
            "authorization_present": bool(first and first[0]["authorization"]),
        }
        result = {
            "status_surfaced": status,
            "first_hop": first_hop,
            "redirected_hop": {
                "reached": bool(second),
                "host": second[0]["host"] if second else None,
                "authorization_present": bool(second and second[0]["authorization"]),
            },
            "via_connect_proxy": "redirect-probe.example.test:443" in proxy.connects,
        }
        # Precondition: the 307 request itself must have reached the fake origin
        # with the bearer token, otherwise nothing about redirect policy is proven.
        if not first or not first_hop["authorization_present"]:
            result["status"] = "FAIL"
            result["failure"] = (
                "first hop never reached the fake origin with a bearer token "
                "(status_surfaced=%s, host=%r); cannot judge redirect policy"
                % (status, first_hop["host"]))
            return result
        if second:
            forwarded = second[0]["authorization"]
            result["status"] = "PASS"
            result["verdict"] = ("Authorization forwarded across origin"
                                 if forwarded
                                 else "Authorization stripped across origin")
        else:
            # The first hop provably reached upstream, so "not followed" is a real
            # observation about the host's cross-origin redirect policy.
            result["status"] = "PASS"
            result["verdict"] = "cross-origin 307 not followed by the host"
        return result
    finally:
        origin.redirect_to = None
        if disallow_host is not None:
            disallow_host("redirect-probe.example.test:443")


def _dechunk(raw):
    out = b""
    while raw:
        line, _, rest = raw.partition(b"\r\n")
        try:
            size = int(line.split(b";")[0], 16)
        except ValueError:
            return out
        if size == 0:
            return out
        out += rest[:size]
        raw = rest[size + 2:]
    return out


class Plugin:
    def __init__(self, path):
        self.library = ctypes.CDLL(str(path))
        init = self.library.cliproxy_plugin_init
        init.argtypes = [ctypes.c_void_p, ctypes.POINTER(PluginAPI)]
        init.restype = ctypes.c_int
        self.api = PluginAPI()
        require(init(None, ctypes.byref(self.api)) == 0, "cliproxy_plugin_init failed")
        require(self.api.abi_version == 1, "abi_version != 1")

    def raw_call(self, method, request):
        raw = json.dumps(request).encode()
        payload = (ctypes.c_uint8 * len(raw)).from_buffer_copy(raw)
        out = Buffer()
        code = self.api.call(method.encode(), payload, len(raw), ctypes.byref(out))
        if not out.ptr:
            raise RuntimeError("%s: empty payload (code=%d)" % (method, code))
        try:
            envelope = json.loads(ctypes.string_at(out.ptr, out.length))
        finally:
            self.api.free_buffer(out.ptr, out.length)
        return code, envelope

    def call(self, method, request):
        code, envelope = self.raw_call(method, request)
        if not envelope.get("ok") or code:
            raise RuntimeError("%s failed: code=%d envelope=%s" % (method, code, envelope))
        return envelope.get("result", {})

    def management(self, path, method="GET", query=None, body=None):
        request = {"Method": method, "Path": path, "Query": query or {},
                   "Headers": {}, "host_callback_id": "mgmt-cb"}
        if body is not None:
            request["Body"] = base64.b64encode(json.dumps(body).encode()).decode()
        result = self.call("management.handle", request)
        status = result.get("StatusCode")
        raw = base64.b64decode(result.get("Body") or b"")
        return status, raw, result.get("Headers", {})

    def shutdown(self):
        self.api.shutdown()


# --------------------------------------------------------------------- scenario
def run(artifact, version):
    upstream = FakeUpstream()
    upstream.billing = official_billing_fixture()
    upstream.start()
    work = Path(tempfile.mkdtemp(prefix="opendesign-abi-"))
    evidence = {}
    plugin = None
    try:
        host = FakeHost(upstream, work / "auths")

        class HostAPI(ctypes.Structure):
            _fields_ = [("abi_version", ctypes.c_uint32), ("host_ctx", ctypes.c_void_p),
                        ("call", HostCallFn), ("free_buffer", FreeFn)]

        host_api = HostAPI()
        host_api.abi_version = 1
        host_api.host_ctx = None
        host_api.call = HostCallFn(host.callback)
        host_api.free_buffer = FreeFn(lambda ptr, length: None)

        # Exactly what CPA's loader_unix.go does: dlopen, then dlsym the single
        # cliproxy_plugin_init export and hand it the host function table.
        lib = ctypes.CDLL(str(artifact))
        init = lib.cliproxy_plugin_init
        init.argtypes = [ctypes.POINTER(HostAPI), ctypes.POINTER(PluginAPI)]
        init.restype = ctypes.c_int
        api = PluginAPI()
        require(init(ctypes.byref(host_api), ctypes.byref(api)) == 0,
                "cliproxy_plugin_init(host) failed")
        require(api.abi_version == 1, "abi_version != 1")
        plugin = Plugin.__new__(Plugin)
        plugin.library, plugin.api = lib, api

        config = {"enabled": True, "data_dir": str(work / "data"), "base_url":
                  "https://amr-link.open-design.ai/v1"}
        yaml = "".join("%s: %s\n" % (k, json.dumps(v) if isinstance(v, str) else v)
                       for k, v in config.items())
        registration = plugin.call("plugin.register", {
            "schema_version": 6, "config_yaml": base64.b64encode(yaml.encode()).decode()})
        require(registration["schema_version"] == 6, registration)
        require(registration["metadata"]["Version"] == version, registration["metadata"])
        evidence["registration"] = {"name": registration["metadata"]["Name"],
                                    "version": registration["metadata"]["Version"],
                                    "capabilities": sorted(registration["capabilities"])}

        registered = plugin.call("management.register", {})
        evidence["routes"] = sorted(r["Path"] for r in registered["routes"])

        status, raw, _ = plugin.management(API + "/status")
        require(status == 200, "status route returned %s" % status)
        body = json.loads(raw)
        require(body["version"] == version, body)
        require(body["base_url"] == "https://amr-link.open-design.ai/v1", body)
        require(body["models"] == [] and body["credentials"] == [], body)
        evidence["status_before"] = body

        status, raw, _ = plugin.management(API + "/credentials", method="POST",
                                           body={"label": "fixture", "api_key": FIXTURE_KEY})
        require(status == 201, "credential create returned %s" % status)
        created = json.loads(raw)
        require("api_key" not in raw.decode(), "credential response echoed the key")
        require(FIXTURE_KEY not in raw.decode(), "credential response leaked the key")
        evidence["credential"] = created
        credential_id = created["id"]
        status, raw, _ = plugin.management(API + "/config", method="POST", body=CONCURRENCY_OFF)
        require(status == 200 and json.loads(raw)["concurrency"]["enabled"] is False,
                "could not switch the concurrency protection off: %s %s" % (status, raw[:200]))

        # P3: key never leaves through status either.
        status, raw, _ = plugin.management(API + "/status")
        require(FIXTURE_KEY not in raw.decode(), "status leaked the api key")
        require(json.loads(raw)["credentials"][0]["id"] == credential_id, raw)

        # Fake upstream must have seen the saved key through host.auth.save.
        saved = [v for v in host.auth_files.values()]
        require(any(d.get("api_key") == FIXTURE_KEY for d in saved), saved)

        status, raw, _ = plugin.management(API + "/upstream-models",
                                           query={"credential_id": [credential_id]})
        require(status == 200, "upstream-models returned %s: %s" % (status, raw[:400]))
        models = json.loads(raw)["data"]
        evidence["upstream_models"] = [m["id"] for m in models]
        require([m["id"] for m in models] == ["deepseek-v4.1-flash", "glm-5.3-flash"], models)
        models_get = [r for r in upstream.requests if r["path"].endswith("/models")]
        require(models_get, "plugin never issued GET /models")
        require(models_get[-1]["authorization"] == "Bearer " + FIXTURE_KEY,
                "GET /models must carry the stored bearer key")

        status, raw, _ = plugin.management(
            API + "/models", method="POST",
            body={"models": [{"id": "deepseek-flash", "upstream_id": "deepseek-v4.1-flash"}]})
        require(status == 200, "model import returned %s: %s" % (status, raw))
        evidence["models"] = json.loads(raw)["models"]

        auth_parse = plugin.call("auth.parse", {
            "Provider": PLUGIN_ID, "FileName": credential_id + ".json",
            "RawJSON": base64.b64encode(json.dumps(
                host.auth_files[credential_id + ".json"]).encode()).decode(),
            "Host": {"AuthDir": str(host.auth_dir)}})
        require(auth_parse.get("Handled") is True, auth_parse)
        require(FIXTURE_KEY not in json.dumps(auth_parse), "auth.parse echoed the key")
        evidence["auth_parse"] = {"handled": True,
                                  "auth_id": auth_parse["Auth"]["ID"]}

        model_reg = plugin.call("model.for_auth", {"Provider": PLUGIN_ID})
        require(model_reg["Provider"] == PLUGIN_ID, model_reg)
        require([m["ID"] for m in model_reg["Models"]] == ["deepseek-flash"], model_reg)
        evidence["model_registration"] = model_reg["Models"]

        storage = base64.b64encode(json.dumps(
            host.auth_files[credential_id + ".json"]).encode()).decode()

        # ---- executor.execute (buffered, JSON tools + usage) ----
        result = plugin.call("executor.execute", {
            "AuthID": credential_id, "AuthProvider": PLUGIN_ID,
            "Model": "deepseek-flash", "Format": "chat-completions",
            "Stream": False, "Payload": base64.b64encode(json.dumps({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {
                    "name": "lookup", "parameters": {"type": "object"}}}],
            }).encode()).decode(),
            "StorageJSON": storage, "host_callback_id": "exec-cb"})
        payload = json.loads(base64.b64decode(result["Payload"]))
        require(payload["model"] == "deepseek-flash", "alias not restored: %s" % payload)
        require(payload["usage"]["total_tokens"] == 19, payload["usage"])
        require(payload["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "lookup",
                payload["choices"])
        chat_posts = [r for r in upstream.requests if r["path"].endswith("/chat/completions")]
        require(chat_posts, "plugin never issued POST /chat/completions")
        sent = json.loads(chat_posts[-1]["body"])
        require(sent["model"] == "deepseek-v4.1-flash", "model mapping not applied: %s" % sent)
        require(chat_posts[-1]["authorization"] == "Bearer " + FIXTURE_KEY,
                "POST /chat/completions must carry the stored bearer key")
        require("tools" in sent, "tools were dropped: %s" % sent)
        evidence["execute"] = {"upstream_model": sent["model"],
                               "alias": payload["model"],
                               "usage": payload["usage"],
                               "upstream_path": chat_posts[-1]["path"]}

        # ---- executor.execute_stream (multi chunk, JSON framing) ----
        result = plugin.call("executor.execute_stream", {
            "AuthID": credential_id, "AuthProvider": PLUGIN_ID,
            "Model": "deepseek-flash", "Format": "chat-completions",
            "Stream": True, "stream_id": "client-1", "host_callback_id": "stream-cb",
            "Payload": base64.b64encode(json.dumps({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }).encode()).decode(),
            "StorageJSON": storage, "Metadata": {"request_path": "/v1/chat/completions"}})
        require("Headers" in result, result)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not host.closed_clients:
            time.sleep(0.02)
        require(host.closed_clients, "plugin never closed the client stream")
        emitted = host.client_streams.get("client-1", [])
        frames = [json.loads(f) for f in emitted]
        require(len(frames) == 4, "expected 4 upstream frames, got %d" % len(frames))
        require(frames[0]["choices"][0]["delta"]["role"] == "assistant", frames[0])
        require(frames[1]["choices"][0]["delta"]["content"] == "Hello", frames[1])
        require(frames[-1]["choices"][0]["finish_reason"] == "stop", frames[-1])
        require(frames[-1]["usage"]["total_tokens"] == 26, frames[-1]["usage"])
        require(all(f["model"] == "deepseek-flash" for f in frames),
                "stream did not restore the client alias: %s" % frames)
        # CPA chat-completions framing: raw JSON frames, no `data:` prefix.
        require(all(not f.startswith(b"data:") for f in emitted),
                "chat-completions frames must not be SSE-wrapped: %r" % emitted[:1])
        close = host.closed_clients[-1]
        require(close["error"] is None, "clean stream closed with error: %s" % close)
        require(host.closed_upstreams, "upstream host stream was never closed")
        evidence["execute_stream"] = {"frames": len(frames),
                                      "framing": "raw-json",
                                      "closed_cleanly": True,
                                      "upstream_closed": host.closed_upstreams[-1]}

        # ---- /v1/messages framing branch: SSE wrapped payloads ----
        before = len(host.client_streams.get("client-2", []))
        result = plugin.call("executor.execute_stream", {
            "AuthID": credential_id, "AuthProvider": PLUGIN_ID,
            "Model": "deepseek-flash", "Format": "claude",
            "Stream": True, "stream_id": "client-2", "host_callback_id": "stream-cb-2",
            "Payload": base64.b64encode(json.dumps({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }).encode()).decode(),
            "StorageJSON": storage, "Metadata": {"request_path": "/v1/messages"}})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(host.closed_clients) < 2:
            time.sleep(0.02)
        messages_frames = host.client_streams.get("client-2", [])[before:]
        require(messages_frames, "no /v1/messages frames emitted")
        require(all(f.startswith(b"data: ") and f.endswith(b"\n\n") for f in messages_frames),
                "/v1/messages frames must be SSE-wrapped: %r" % messages_frames[:1])
        evidence["messages_framing"] = {"frames": len(messages_frames),
                                        "framing": "sse-wrapped"}

        # ---- HTTP 401 / 429 pass-through status ----
        statuses = {}
        for code in (401, 429):
            upstream.fail["/chat/completions"] = (
                code, json.dumps({"error": {"message": "denied %d" % code,
                                            "type": "auth_error"}}))
            rc, envelope = plugin.raw_call("executor.execute", {
                "AuthID": credential_id, "AuthProvider": PLUGIN_ID,
                "Model": "deepseek-flash", "Format": "chat-completions",
                "Payload": base64.b64encode(json.dumps({
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode()).decode(),
                "StorageJSON": storage, "host_callback_id": "fail-cb"})
            require(not envelope.get("ok"), "%d did not surface as an RPC error" % code)
            detail = envelope.get("error") or {}
            require(detail.get("http_status") == code,
                    "%d lost its upstream status: %s" % (code, detail))
            require(FIXTURE_KEY not in env_text(envelope),
                    "error envelope leaked the api key")
            statuses[str(code)] = {"http_status": detail["http_status"],
                                   "code": detail.get("code")}
        upstream.fail.clear()
        evidence["http_status"] = statuses
        # With the protection off (as above) a 429 without Retry-After carries no cooldown.
        require("retry_after_seconds" not in (envelope.get("error") or {}),
                "a 429 carries a cooldown although the protection is off: %s" % envelope.get("error"))

        # With the protection off, 503 upstream_rate_limited forwards upstream Retry-After.
        upstream.fail["/chat/completions"] = (
            503,
            json.dumps({
                "error": {
                    "code": "upstream_rate_limited",
                    "message": "[code=upstream_rate_limited] The service is temporarily busy. Please retry later.",
                    "type": "upstream_rate_limited",
                }
            }),
            {"Retry-After": "174"},
        )
        rc, envelope = plugin.raw_call("executor.execute", {
            "AuthID": credential_id, "AuthProvider": PLUGIN_ID,
            "Model": "deepseek-flash", "Format": "chat-completions",
            "Payload": base64.b64encode(json.dumps({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
            }).encode()).decode(),
            "StorageJSON": storage, "host_callback_id": "fail-cb-503"})
        upstream.fail.clear()
        wire503 = envelope.get("error") or {}
        require(not envelope.get("ok") and wire503.get("http_status") == 503
                and wire503.get("code") == "upstream_rate_limited",
                "unexpected 503 upstream_rate_limited envelope: %s" % wire503)
        require("[upstream:upstream_rate_limited]" in wire503.get("message", "")
                and "server misbehaving" not in wire503.get("message", ""),
                "unexpected 503 message: %s" % wire503)
        require(wire503.get("retry_after_seconds") == 174,
                "503 upstream_rate_limited retry_after_seconds=%r, want 174" % wire503.get("retry_after_seconds"))
        evidence["http_status"]["503_upstream_rate_limited"] = {
            "http_status": wire503["http_status"],
            "code": wire503["code"],
            "retry_after_seconds": wire503["retry_after_seconds"],
        }

        # ---- the cooldown the host is given, on the wire ----
        # retry_after_seconds is an optional field of the public plugin ABI. It is
        # set in the cgo shell, which no Go test reaches, so it is asserted here
        # against the built library.
        def gate_execute():
            return plugin.raw_call("executor.execute", {
                "AuthID": credential_id, "AuthProvider": PLUGIN_ID,
                "Model": "deepseek-flash", "Format": "chat-completions",
                "Payload": base64.b64encode(json.dumps({
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode()).decode(),
                "StorageJSON": storage, "host_callback_id": "gate-cb"})

        status, raw, _ = plugin.management(API + "/config", method="POST", body={"concurrency": {
            "enabled": True, "max_in_flight": 4, "hold_seconds": 60, "max_hold_seconds": 300, "rest_seconds": 0}})
        require(status == 200, "could not switch the concurrency protection on: %s" % status)
        upstream.fail["/chat/completions"] = (
            429, json.dumps({"error": {"code": "rate_limit_exceeded", "message": "slow down"}}))
        sent_before = len(upstream.requests)
        _, envelope = gate_execute()
        wire = envelope.get("error") or {}
        require(not envelope.get("ok") and wire.get("http_status") == 429
                and wire.get("code") == "rate_limit_exceeded", "unexpected 429 envelope: %s" % wire)
        require("[upstream:rate_limit_exceeded]" in wire.get("message", ""), wire)
        require(wire.get("retry_after_seconds") == 61,
                "the 429 envelope carries retry_after_seconds=%r, want 61" % wire.get("retry_after_seconds"))
        upstream.fail.clear()
        # The account is now held: the next request is refused inside the
        # library and never reaches the upstream.
        _, envelope = gate_execute()
        refused = envelope.get("error") or {}
        require(not envelope.get("ok") and refused.get("http_status") == 429
                and refused.get("code") == "account_held"
                and "[upstream:account_wait]" in refused.get("message", ""),
                "a held account was not refused locally: %s" % refused)
        # The hold has about 60 s left, so the refusal carries it as the cooldown,
        # under the wait marker (rule: continue-and-cooldown).
        require(refused.get("retry_after_seconds") in (59, 60),
                "a held account's refusal carries retry_after_seconds=%r, want what is left of the hold"
                % refused.get("retry_after_seconds"))
        require(len(upstream.requests) == sent_before + 1,
                "a held account reached the upstream: %d requests" % (len(upstream.requests) - sent_before))
        evidence["concurrency_wire"] = {"retry_after_seconds": wire["retry_after_seconds"],
                                        "held_refusal_code": refused["code"],
                                        "held_refusal_retry_after_seconds": refused["retry_after_seconds"]}
        status, raw, _ = plugin.management(API + "/config", method="POST", body=CONCURRENCY_OFF)
        require(status == 200 and json.loads(raw)["concurrency"]["stats"]["held_now"] == 0,
                "could not switch the concurrency protection off again: %s" % status)
        _, envelope = gate_execute()
        require(envelope.get("ok"), "the account stayed shut after the protection was switched off: %s"
                % envelope.get("error"))
        # The rest, on the wire: that request just completed, so with the rest
        # on the next one is refused inside the library and carries the rest.
        status, raw, _ = plugin.management(API + "/config", method="POST", body={"concurrency": {
            "enabled": True, "rest_seconds": 65}})
        require(status == 200, "could not switch the rest on: %s" % status)
        sent_before = len(upstream.requests)
        _, envelope = gate_execute()
        resting = envelope.get("error") or {}
        require(not envelope.get("ok") and resting.get("http_status") == 429
                and resting.get("code") == "account_resting"
                and "[upstream:account_wait]" in resting.get("message", "")
                and resting.get("retry_after_seconds") in (64, 65),
                "a resting account was not refused with its cooldown: %s" % resting)
        require(len(upstream.requests) == sent_before, "a resting account reached the upstream")
        evidence["concurrency_wire"]["resting_refusal"] = {"code": resting["code"],
                                                           "retry_after_seconds": resting["retry_after_seconds"]}
        status, raw, _ = plugin.management(API + "/config", method="POST", body=CONCURRENCY_OFF)
        require(status == 200, "could not switch the concurrency protection off again: %s" % status)

        # ---- management quota through the fake ctypes host ----
        evidence["quota_host"] = run_quota_ctypes(plugin, host, upstream, credential_id)

        def management_call(path, body=None, method=None):
            parsed = urllib.parse.urlsplit(path)
            return plugin.management(parsed.path, method=method or ("POST" if body is not None else "GET"),
                                     query=urllib.parse.parse_qs(parsed.query), body=body)

        evidence["management_v03"] = run_management_v03(management_call, upstream, credential_id)

        # Quiesce gates every dynamic route while retaining static resources.
        plugin.call("plugin.quiesce", {})
        for route in registered["routes"]:
            if route["Path"].endswith("/console.html"):
                continue
            status, _, _ = plugin.management(route["Path"], method=route["Method"])
            require(status == 503, "shutdown did not gate %s %s: %s" % (
                route["Method"], route["Path"], status))
        persisted = json.loads((work / "data/request-logs.snapshot.json").read_text())
        require(persisted["logs"] == [], "shutdown did not persist the explicit clear")
        evidence["management_v03"]["shutdown_flush_and_routes"] = True
        plugin.shutdown()
        rc, envelope = plugin.raw_call("management.handle", {"Method": "GET", "Path": API + "/status"})
        require(rc != 0 and envelope.get("error", {}).get("http_status") == 503,
                "callback after ABI shutdown must fail safely, never panic")
        plugin.shutdown()
        plugin = None
        evidence["shutdown"] = {"host_streams_closed": bool(host.closed_upstreams)}
        require(not host.callback_failures,
                "fake host callback raised: %s" % host.callback_failures)
        evidence["callback_failures"] = host.callback_failures
        evidence["status"] = "PASS"
        return evidence
    finally:
        if plugin is not None:
            try:
                plugin.shutdown()
            except Exception:  # noqa: BLE001 - best effort
                pass
        upstream.stop()
        shutil.rmtree(work, ignore_errors=True)


def run_management_v03(request, origin, credential_id, work=None):
    """Same management contract through ctypes and the unmodified CPA host.

    All traffic is loopback-fixture traffic. Counts come from the fake origin,
    not the HTTP status of a local route or an inferred token estimate. When
    work is supplied (the real-host run) the persisted policy and the auth file
    the host loads are inspected on disk as well.
    """
    def call(suffix, body=None, method=None, expected=200):
        try:
            status, raw, _ = request(API + suffix, body=body, method=method)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        require(status == expected, "%s returned %s, expected %s" % (suffix, status, expected))
        text = raw.decode()
        require(FIXTURE_KEY not in text and FIXTURE_CONTROL_KEY not in text,
                "%s leaked a fixture key" % suffix)
        return json.loads(raw)

    config = call("/config")
    require(config["logs"]["enabled"] is True, config)
    require(config["logs"]["retention_days"] == 7 and config["logs"]["max_entries"] == 500, config)
    require(config["upstream"]["fixed"] and config["proxy"]["read_only"] and
            config["routing"]["owner"] == "CPA", config)
    call("/config", {"proxy": "must-not-be-accepted"}, expected=400)
    updated = call("/config", {"logs": {"retention_days": 8}})
    require(updated["logs"]["retention_days"] == 8, updated)
    call("/config", {"logs": {"retention_days": 7}})

    before = len(origin.requests)
    runtime = call("/runtime")
    require(runtime["loaded"] and not runtime["stopped"] and runtime["host"]["available"], runtime)
    require(any(row["id"] == credential_id for row in runtime["credentials"]), runtime)
    for suffix in ("/logs?limit=1", "/logs/stats", "/request-logs?limit=1", "/request-stats"):
        call(suffix)
    require(len(origin.requests) == before, "metadata GETs generated upstream traffic")

    # Explicit official model-level coverage is separate from shared quota.
    call("/credentials", {"id": credential_id, "control_key": FIXTURE_CONTROL_KEY,
                           "workspace_id": FIXTURE_WORKSPACE_ID})
    query = urllib.parse.urlencode({"credential_id": credential_id, "model_id": "deepseek-v4.1-flash"})
    before = len(origin.requests)
    require(call("/model-coverage?" + query)["state"] == "needs_refresh", "coverage read auto-fetched")
    require(len(origin.requests) == before, "coverage GET generated upstream traffic")
    coverage = call("/model-coverage?" + query + "&refresh=1")
    require(coverage["state"] == "available" and coverage["model_covered"] is True, coverage)
    hits = origin.requests[before:]
    require(len(hits) == 1 and urllib.parse.parse_qs(urllib.parse.urlsplit(
        hits[0]["path"]).query) == {"modelId": ["deepseek-v4.1-flash"]}, "coverage lost the real modelId")
    require(hits[0]["authorization"] == "Bearer " + FIXTURE_CONTROL_KEY, "coverage used the inference key")
    call("/model-coverage?" + query + "&refresh=1")
    require(len(origin.requests) == before + 1, "coverage refresh bypassed the 60-second cache")
    require(call("/quota?credential_id=" + credential_id)["state"] == "needs_refresh",
            "coverage populated shared quota")

    before = len(origin.requests)
    prompt = "fixture-sensitive-prompt-never-return-or-persist"
    test = call("/model-test", {"credential_id": credential_id, "model_id": "deepseek-flash", "prompt": prompt})
    require(len(origin.requests) == before + 1, "model-test must send exactly once")
    sent = json.loads(origin.requests[-1]["body"])
    require(sent["model"] == "deepseek-v4.1-flash" and sent.get("stream", False) is False and
            sent["max_tokens"] == 16, "model-test was not a bounded buffered inference")
    assert_keys(test, ["credential_id", "model_id", "upstream_model", "status", "http_status",
                       "duration_ms", "usage", "real_inference", "upstream_attempted", "streaming", "request_kind"], "model-test")
    require(test["status"] == "success" and test["http_status"] == 200 and test["upstream_attempted"], test)
    require(test["usage"] == {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}, test)
    call("/model-test", {"credential_id": credential_id, "model_id": "not-enabled"}, expected=400)
    require(len(origin.requests) == before + 1, "local model-test validation contacted upstream")
    runtime = call("/runtime")
    row = next(row for row in runtime["credentials"] if row["id"] == credential_id)
    require(row["last_test"]["model_id"] == "deepseek-flash" and not row["testing"], row)
    page = call("/request-logs?limit=200&attempted=yes")
    require(page["total"] >= 1 and page["logs"], page)
    metadata_keys = {"id", "started_at", "finished_at", "duration_ms", "model", "upstream_model",
                     "credential_id", "stream", "status", "http_status", "error_kind", "input_tokens",
                     "output_tokens", "total_tokens", "request_id", "upstream_attempted",
                     "reasoning_effort", "reasoning_mapping",
                     # Optional numeric diagnostics: time to first output, the
                     # upstream's usage details and the derived output rate.
                     "first_token_ms", "cached_tokens", "reasoning_tokens",
                     "output_tokens_per_second"}
    numeric_diagnostics = ("first_token_ms", "cached_tokens", "reasoning_tokens", "output_tokens_per_second")
    reasoning_sources = {"unset", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
    for entry in page["logs"]:
        require(set(entry).issubset(metadata_keys), "request log grew non-metadata fields")
        require("output_tokens_per_second" in entry, "request log row lost its derived output rate")
        for field in numeric_diagnostics:
            value = entry.get(field)
            require(value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0),
                    "request log diagnostic %s is not a non-negative number: %r" % (field, value))
        if entry.get("cached_tokens") is not None:
            require(entry["input_tokens"] is not None and entry["cached_tokens"] <= entry["input_tokens"],
                    "cached tokens exceed the input they are part of")
        if entry.get("first_token_ms") is not None:
            require(entry["stream"] and entry["first_token_ms"] <= entry["duration_ms"],
                    "time to first output is inconsistent with the row")
        if entry.get("reasoning_effort"):
            require(entry["reasoning_effort"] in reasoning_sources, "unsafe reasoning effort in request log")
        if entry.get("reasoning_mapping"):
            mapping = entry["reasoning_mapping"]
            require(set(mapping) == {"from", "to"} and mapping["from"] in reasoning_sources and
                    mapping["to"] in reasoning_sources - {"ultra"}, "unsafe reasoning mapping in request log")
        if entry["status"] != "success":
            require(entry["total_tokens"] is None, "missing usage became zero")
    for document in (page, runtime, test):
        text = json.dumps(document)
        require(FIXTURE_WORKSPACE_ID not in text and prompt not in text and "Hello" not in text,
                "management metadata exposed workspace, prompt or completion")
    stats = call("/request-stats")
    require(stats["total"] == page["total"] and stats["tokens"]["input"] >= 12 and
            stats["tokens"]["output"] >= 7 and stats["models"], stats)
    require(stats["range"] == {"since": None, "until": None}, "unbounded statistics echoed a range")
    for field in ("output_tokens_per_second", "output_rate_samples", "first_token_ms", "first_token_samples"):
        require(field in stats, "statistics lost %s" % field)
    for field in ("cached", "reasoning", "cache_rate", "cache_samples"):
        require(field in stats["tokens"], "statistics tokens lost %s" % field)
    future = call("/request-stats?since=2999-01-01T00:00:00Z")
    require(future["total"] == 0 and future["retention"]["entries"] == stats["retention"]["entries"],
            "a future statistics range still counted rows or changed the retention view")
    call("/request-stats?since=not-a-time", expected=400)
    call("/request-logs", method="DELETE")
    require(call("/request-logs")["logs"] == [], "clear left visible entries")
    empty = call("/request-stats")
    require(empty["total"] == 0 and empty["tokens"]["total"] is None, empty)

    # Request-scoped retry-scheduling policy: it must be readable, validated,
    # persisted, and pushed into the credential the host actually loaded.
    rules = call("/error-rules")
    require(rules["rules"] and rules["defaults"] == rules["rules"] and not rules["inherits_cpa"], rules)
    require(rules["sync"]["total"] >= 1 and not rules["sync"]["failed"], rules)
    marker = "[upstream:tier_limit_exceeded]"
    require(any(rule["status"] == 400 and marker in rule.get("match", []) and
                rule["action"] == "continue-and-cooldown" for rule in rules["rules"]),
            "the built-in policy lost the production tier limit rule")
    before = len(origin.requests)
    call("/error-rules", {"rules": [{"status": 400, "action": "stop"}]}, method="PUT", expected=400)
    # A substring condition is literal, so the invalid pattern must go in
    # match-regexr; putting it in match would be a valid literal.
    call("/error-rules", {"rules": [{"status": 400, "match-regexr": ["("], "action": "stop"}]},
         method="PUT", expected=400)
    call("/error-rules", {"rules": [{"status": 400, "match": ["x"], "action": "stop", "extra": 1}]},
         method="PUT", expected=400)
    require(len(origin.requests) == before, "error-rule validation contacted upstream")
    custom = [{"status": 400, "match": [marker], "action": "continue-and-cooldown"},
              {"status": 502, "match-regexr": ["^\\[upstream:upstream_"], "action": "stop"}]
    saved = call("/error-rules", {"rules": custom}, method="PUT")
    require(saved["rules"] == custom and saved["sync"]["succeeded"] == saved["sync"]["total"] and
            not saved["sync"]["failed"], saved)
    # The policy is persisted for a restart, not just held in memory.
    if work is not None:
        on_disk = json.loads((work / "data/error-rules.json").read_text())
        require(on_disk["rules"] == custom, on_disk)
        # The auth file CPA reads carries the same rules under the metadata key.
        auth_file = json.loads((work / "auths" / (credential_id + ".json")).read_text())
        require(auth_file.get("request_scoped_errors") == custom, auth_file)
    resynced = call("/error-rules/sync", {}, method="POST")
    require(resynced["rules"] == custom and not resynced["sync"]["failed"], resynced)
    reset = call("/error-rules/reset", {}, method="POST")
    require(reset["rules"] == rules["rules"] and not reset["sync"]["failed"], reset)
    if work is not None:
        auth_file = json.loads((work / "auths" / (credential_id + ".json")).read_text())
        require(auth_file.get("request_scoped_errors") == rules["rules"], auth_file)
    require(len(origin.requests) == before, "error-rule routes generated upstream traffic")

    call("/credentials", {"id": credential_id, "clear_billing": True})
    return {"status": "PASS", "config_roundtrip": True, "runtime": True,
            "model_test_single_buffered_request": True, "metadata_allowlist": True,
            "coverage_modelId_and_cache": True, "stats_and_clear": True,
            "error_rules_roundtrip_and_sync": True}


def run_quota_ctypes(plugin, host, upstream, credential_id):
    """Quota management routes against the ctypes fake host.

    This is the engine-independent half of the quota verification: a single fake
    credential JSON is read through host.auth.save/list, so no key ever needs to
    reach a real account. Network effects are asserted as deltas of the requests
    that actually reached the loopback fake origin, which mirrors CPA's
    host.http.do schema (StatusCode/Headers/Body, base64 body).
    """
    result = {"status": "FAIL"}
    ledger = []

    def count():
        return len(ledger)

    # Wrap dispatch so billing requests are visible regardless of host schema.
    original_dispatch = host.dispatch

    def dispatch(name, payload):
        before = len(upstream.requests)
        try:
            return original_dispatch(name, payload)
        finally:
            if name in ("host.http.do", "host.http.do_stream"):
                # Only billing traffic counts; inference calls share this fake.
                ledger.extend(r for r in upstream.requests[before:]
                              if (r.get("host") or "").split(":", 1)[0]
                              == "amr-api.open-design.ai")

    host.dispatch = dispatch
    try:
        def quota(query, label, want_state):
            # CPA dispatches by exact PATH and carries parameters separately, so
            # the query goes through the request's Query map, not the path.
            status, raw, _ = plugin.management(
                API + "/quota", query={k: [v] for k, v in
                                       urllib.parse.parse_qsl(query)})
            require(status == 200,
                    "quota %s returned %s: %s" % (label, status, raw[:300]))
            text = raw.decode()
            require(FIXTURE_CONTROL_KEY not in text,
                    "quota %s leaked the control key" % label)
            body = json.loads(raw)
            assert_keys(body, ["credential_id", "billing_configured", "workspace_id",
                               "state", "fetched_at", "next_refresh_at", "wallet",
                               "funding"], "quota %s" % label)
            for part in ("wallet", "funding"):
                assert_keys(body[part], ["state", "fetched_at", "data", "error"],
                            "quota %s.%s" % (label, part))
            require(body["state"] == want_state,
                    "quota %s state = %r, want %r: %s"
                    % (label, body["state"], want_state, raw[:300]))
            return body

        # 1. not configured: no network at all, on GET and on refresh=1.
        base = count()
        legacy = quota("credential_id=" + credential_id, "legacy", "not_configured")
        require(legacy["billing_configured"] is False, legacy)
        require(legacy["wallet"]["state"] == "not_configured", legacy["wallet"])
        require(legacy["funding"]["state"] == "not_configured", legacy["funding"])
        require(legacy["wallet"]["data"] is None and legacy["funding"]["data"] is None,
                legacy)
        quota("credential_id=%s&refresh=1" % credential_id, "legacy-refresh",
              "not_configured")
        require(count() == base,
                "unconfigured quota reached the upstream: %r"
                % [(r["path"], r["authorization"]) for r in ledger[base:]])

        # 2. configure billing; a plain GET must not fetch.
        status, raw, _ = plugin.management(API + "/credentials", method="POST", body={
            "id": credential_id, "label": "", "api_key": "",
            "control_key": FIXTURE_CONTROL_KEY, "workspace_id": FIXTURE_WORKSPACE_ID})
        require(status == 200, "ctypes billing configure returned %s: %s"
                % (status, raw[:300]))
        require(FIXTURE_CONTROL_KEY not in raw.decode(), "configure leaked the control key")
        configured = json.loads(raw)
        require(configured["billing_configured"] is True, configured)
        require(json.loads(plugin.management(API + "/status")[1])
                ["credentials"][0]["billing_configured"] is True,
                "status did not report billing_configured")
        pending = quota("credential_id=" + credential_id, "needs_refresh", "needs_refresh")
        require(pending["wallet"]["state"] == "needs_refresh", pending["wallet"])
        require(count() == base, "plain GET fetched quota without refresh=1")

        # 3. refresh=1 asks wallet + funding on the pinned billing origin only.
        first = quota("credential_id=%s&refresh=1" % credential_id, "first", "available")
        fresh = ledger[base:]
        require(len(fresh) == 2, "expected wallet+funding, got %r"
                % [(r["path"], r["authorization"]) for r in fresh])
        require(sum(1 for r in fresh if r["path"] == "/api/v1/wallet/balance") == 1, fresh)
        require(sum(1 for r in fresh
                    if r["path"].endswith("/billing/funding-check")) == 1, fresh)
        for request_ in fresh:
            require(request_["authorization"] == "Bearer " + FIXTURE_CONTROL_KEY,
                    "billing request lost the control bearer")
            require(not request_.get("body"),
                    "billing GET unexpectedly carried a request body")
        wallet = first["wallet"]["data"]
        require(wallet["balanceUsd"] == "12.345" and wallet["updatedAt"] is None, wallet)
        funding = first["funding"]["data"]
        require(funding["codingPlan"]["tier"] == "plus", funding)
        require(funding["modelCovered"] is None and funding["fundingCheck"] == "available",
                funding)
        window = funding["codingPlan"]["windows"][0]
        require(window["forecast"] == {"state": "insufficient_samples"}, window)

        # 4. cached GET and an immediate refresh are served without the wire.
        after = count()
        cache = quota("credential_id=" + credential_id, "cached", "available")
        throttled = quota("credential_id=%s&refresh=1" % credential_id,
                          "throttled", "available")
        require(cache["fetched_at"] == first["fetched_at"], cache)
        require(throttled["fetched_at"] == first["fetched_at"], throttled)
        require(throttled["next_refresh_at"] == first["next_refresh_at"], throttled)
        require(count() == after, "cached/throttled quota touched the upstream")

        # 5. clear_billing drops cache, keeps the inference key.
        status, raw, _ = plugin.management(API + "/credentials", method="POST", body={
            "id": credential_id, "clear_billing": True})
        require(status == 200, "clear_billing returned %s: %s" % (status, raw[:300]))
        require(json.loads(raw)["billing_configured"] is False, raw.decode()[:200])
        after = count()
        cleared = quota("credential_id=" + credential_id, "cleared", "not_configured")
        require("12.345" not in json.dumps(cleared), "cleared quota kept cached data")
        quota("credential_id=%s&refresh=1" % credential_id, "cleared-refresh",
              "not_configured")
        require(count() == after, "cleared quota touched the upstream")
        stored = host.auth_files[credential_id + ".json"]
        require(stored.get("api_key") == FIXTURE_KEY, "clear_billing dropped the api key")
        require("control_key" not in stored, "clear_billing kept the control key")
        require(upstream.requests and any(
            r["path"].endswith("/chat/completions") for r in upstream.requests),
            "inference traffic vanished before the clear_billing check")

        result.update({
            "status": "PASS",
            "not_configured_no_network": True,
            "callback_failures": list(host.callback_failures),
            "configured_visibility": {"billing_configured": True,
                                      "workspace_id_set": True,
                                      "control_key_in_responses": False},
            "first_refresh": {
                "wallet_balance": wallet["balanceUsd"], "updated_at_null": True,
                "tier": funding["codingPlan"]["tier"],
                "forecast": window["forecast"]["state"],
                "billing_requests": 2, "control_bearer": True},
            "cache": {"plain_get_requests": 0, "immediate_refresh_requests": 0,
                      "next_refresh_at_present": True},
            "clear_billing": {"cached_data_dropped": True, "billing_requests": 0,
                              "inference_key_retained": True},
        })
        require(not host.callback_failures,
                "fake host callback raised during quota: %s" % host.callback_failures)
        return result
    except AssertionError as exc:
        result["failure"] = str(exc)[:400]
        return result
    finally:
        host.dispatch = original_dispatch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", help="path to dist/open-design.so")
    parser.add_argument("--json-report", default=None)
    parser.add_argument("--cpa-binary", nargs="?", const=CPA_DEFAULT, default=None,
                        help="also boot a real local CPA host (offline routes only) "
                             "from this binary; defaults to %s" % CPA_DEFAULT)
    parser.add_argument("--cpa-live", nargs="?", const=CPA_DEFAULT, default=None,
                        help="boot a real local CPA host wired to a loopback CONNECT "
                             "proxy + private-CA TLS fake origin, so upstream-models "
                             "and chat completions run end-to-end offline; defaults "
                             "to the same binary as --cpa-binary")
    parser.add_argument("--cpa-quota-snapshot", nargs="?", const=CPA_DEFAULT, default=None,
                        help="run only the isolated real-host quota file-snapshot replay")
    parser.add_argument("--cpa-snapshot-ungated", action="store_true",
                        help="use atomic replacements without the fixture repair gate; "
                             "requires --cpa-quota-snapshot")
    args = parser.parse_args()
    if args.cpa_snapshot_ungated and not args.cpa_quota_snapshot:
        parser.error("--cpa-snapshot-ungated requires --cpa-quota-snapshot")
    artifact = Path(args.artifact).resolve()
    require(artifact.is_file(), "artifact not found: %s" % artifact)
    try:
        version = expected_version()
    except (AssertionError, OSError) as exc:
        print("FAIL: cannot determine the expected plugin version: %s" % exc)
        return 1
    if args.cpa_quota_snapshot:
        if args.cpa_binary or args.cpa_live:
            parser.error("--cpa-quota-snapshot is a standalone mode")
        binary = Path(args.cpa_quota_snapshot).resolve()
        if not binary.is_file():
            parser.error("CPA binary not found: %s" % binary)
        evidence = {"host_quota_snapshot_replay": _live_case(
            binary, artifact, version, quota_snapshot_replay=True,
            quota_snapshot_ungated=args.cpa_snapshot_ungated)}
        if args.json_report:
            Path(args.json_report).write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps(evidence, indent=2))
        return 0 if evidence["host_quota_snapshot_replay"]["status"] == "PASS" else 1
    evidence = {}
    failure = None
    try:
        evidence = run(artifact, version)
    except AssertionError as exc:
        failure = str(exc)
        evidence = {"ctypes": {"status": "FAIL", "failure": failure[:600]}}
    if args.cpa_binary:
        evidence["cpa_host"] = run_cpa(artifact, args.cpa_binary, version)
    if args.cpa_live:
        evidence["cpa_live"] = run_cpa_live(artifact, args.cpa_live, version)
    if args.json_report:
        Path(args.json_report).write_text(json.dumps(evidence, indent=2) + "\n")
    if failure:
        print("FAIL:", failure)
        blocked_now = [k for k, v in evidence.items()
                       if isinstance(v, dict) and v.get("status") == "FAIL"]
        print("failing legs:", ", ".join(blocked_now) or "ctypes")
        return 1
    print(json.dumps(evidence, indent=2))
    blocked = [name for name, value in evidence.items()
               if isinstance(value, dict) and value.get("status") == "FAIL"]
    for name, value in evidence.items():
        if isinstance(value, dict) and value.get("status") == "FAIL":
            blocked += ["%s.%s" % (name, leg) for leg in value.get("core_blocked_legs", [])]
    if blocked:
        print("\nsmoke-abi: FAIL (see %s)" % ", ".join(blocked))
        return 1
    print("\nsmoke-abi: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
