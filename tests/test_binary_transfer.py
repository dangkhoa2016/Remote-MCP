"""Binary media, authenticated relay, MCP content and owner download regressions."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import io
import os
import re
import sys
import zipfile

from contextlib import asynccontextmanager
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from agent.worker import Worker, WorkspaceError, MAX_BINARY_CHUNK
from agent.workspace_routes import WorkspaceRouter
from gateway.binary_transfer import BinaryTransfer, TransferError, CHUNK_BYTES, NATIVE_BYTES
from gateway.relay import State, create_app
from test_local_auth import load_auth
from test_web_pairing import pairing, login_form


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def make_zip(path, size=1_300_000):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as z:
        z.writestr("fixture.bin", os.urandom(size))
    return path.read_bytes()


def make_image(path, fmt="PNG", size=(800, 600)):
    im = Image.frombytes("RGB", size, os.urandom(size[0]*size[1]*3))
    im.save(path, format=fmt)
    return path.read_bytes()


def envelope(worker, args):
    try:
        return {"ok": True, "data": worker.dispatch("read_binary_file", args)}
    except WorkspaceError:
        return {"ok": False, "error": "File unavailable"}


@pytest.mark.parametrize("name,fmt,mime", [
    ("sheet.png", "PNG", "image/png"),
    ("sheet.jpg", "JPEG", "image/jpeg"),
    ("sheet.webp", "WEBP", "image/webp"),
])
def test_exact_image_chunks(tmp_path, name, fmt, mime):
    raw = make_image(tmp_path / name, fmt)
    with io.BytesIO() as sink:
        transfer = BinaryTransfer(name, sink, NATIVE_BYTES, image_only=True)
        worker = Worker(tmp_path)
        while not transfer.done:
            transfer.accept(envelope(worker, transfer.arguments("default")))
        assert sink.getvalue() == raw
        assert transfer.metadata()["sha256"] == digest(raw)
        assert transfer.metadata()["mime_type"] == mime


def test_zip_paginated_and_exact_sha(tmp_path):
    raw = make_zip(tmp_path / "review.zip")
    worker = Worker(tmp_path)
    first = worker.read_binary_file({"path":"review.zip"})
    assert first["bytes_read"] == MAX_BINARY_CHUNK == CHUNK_BYTES
    assert first["sha256"] == digest(raw)
    assert first["eof"] is False
    assert len(base64.b64decode(first["data_base64"])) == CHUNK_BYTES
    with io.BytesIO() as sink:
        transfer = BinaryTransfer("review.zip", sink, 64*1024*1024)
        while not transfer.done:
            transfer.accept(envelope(worker, transfer.arguments("default")))
        assert sink.getvalue() == raw
        assert zipfile.ZipFile(io.BytesIO(sink.getvalue())).testzip() is None
    with pytest.raises(WorkspaceError, match="UTF-8"):
        worker.read_file({"path": "review.zip"})


@pytest.mark.parametrize("bad", [
    {"offset": -1}, {"offset": True}, {"offset": 1},
    {"max_bytes": 0}, {"max_bytes": 524289}, {"max_bytes": True},
    {"expected_version": "bad"}, {"expected_version": True},
])
def test_binary_pagination_validation(tmp_path, bad):
    make_zip(tmp_path / "file.zip", 10)
    with pytest.raises(WorkspaceError):
        Worker(tmp_path).read_binary_file({"path": "file.zip", **bad})


def test_binary_denies_secrets_symlinks_and_nonmedia(tmp_path):
    make_zip(tmp_path / "good.zip", 10)
    (tmp_path / "credentials.zip").write_bytes((tmp_path / "good.zip").read_bytes())
    (tmp_path / "link.zip").symlink_to(tmp_path / "good.zip")
    (tmp_path / "wrong.png").write_bytes(b"not an image")
    (tmp_path / "file.bin").write_bytes(b"PK\x03\x04")
    (tmp_path / "nested").mkdir()
    (tmp_path / "dir-link").symlink_to(tmp_path / "nested", target_is_directory=True)
    (tmp_path / "nested" / "good.zip").write_bytes((tmp_path / "good.zip").read_bytes())
    for name in ("credentials.zip", "link.zip", "wrong.png", "file.bin",
                 "dir-link/good.zip", "../good.zip", str(tmp_path/"good.zip"), "bad\n.zip"):
        with pytest.raises(WorkspaceError):
            Worker(tmp_path).read_binary_file({"path":name})


def test_binary_rejects_fifo_empty_and_oversized(tmp_path):
    (tmp_path / "empty.zip").touch()
    with open(tmp_path / "large.zip", "wb") as f:
        f.write(b"PK\x03\x04")
        f.truncate(64*1024*1024+1)
    names = ["empty.zip", "large.zip"]
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "fifo.zip")
        names.append("fifo.zip")
    for name in names:
        with pytest.raises(WorkspaceError):
            Worker(tmp_path).read_binary_file({"path":name})


def test_changed_file_and_workspace_isolation(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir(); right.mkdir()
    make_zip(left / "file.zip")
    router = WorkspaceRouter(left, {"right":str(right)})
    try:
        first = router.dispatch("read_binary_file", {"path":"file.zip"})
        with pytest.raises(WorkspaceError):
            router.dispatch("read_binary_file", {"path":"file.zip", "workspace_id":"right"})
        with (left / "file.zip").open("ab") as f:
            f.write(b"change")
        with pytest.raises(WorkspaceError, match="changed"):
            router.dispatch("read_binary_file", {"path":"file.zip", "offset":first["next_offset"],
                            "expected_version":first["version"]})
    finally:
        router.shutdown()


@pytest.mark.parametrize("field,value", [
    ("chunk_sha256","0"*64), ("sha256","0"*64), ("eof",False),
    ("data_base64","!!!"), ("next_offset",99999), ("size_bytes",64*1024*1024+1),
    ("version", "invalid"), ("bytes_read", True),
])
def test_reassembler_fails_closed(tmp_path, field, value):
    make_zip(tmp_path / "file.zip", 100)
    result = envelope(Worker(tmp_path), {"path":"file.zip"})
    result["data"][field] = value
    with io.BytesIO() as sink, pytest.raises(TransferError):
        BinaryTransfer("file.zip", sink, NATIVE_BYTES).accept(result)


@pytest.fixture
def media_server(monkeypatch, tmp_path):
    load_auth(monkeypatch, tmp_path)
    monkeypatch.setenv("KRW_OAUTH_ENABLED", "1")
    monkeypatch.setenv("KRW_MCP_TOOLS_ENABLED", "1")
    monkeypatch.setenv("KRW_CONTROL_TOKEN", "x"*48)
    sys.modules.pop("gateway.server", None)
    server = importlib.import_module("gateway.server")
    worker = Worker(tmp_path)
    calls = []
    def dispatch(device, op, args, **kwargs):
        assert device == "fixture" and op == "read_binary_file"
        calls.append(args.copy())
        return envelope(worker, args)
    monkeypatch.setattr(server, "dispatch", dispatch)
    yield server, calls
    sys.modules.pop("gateway.server", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fmt,mime", [("sheet.png","PNG","image/png"), ("sheet.jpg","JPEG","image/jpeg"), ("sheet.webp","WEBP","image/webp")])
async def test_mcp_native_image_protocol_result(media_server, tmp_path, name, fmt, mime):
    server, calls = media_server
    raw = make_image(tmp_path / name, fmt, size=(1200, 900))
    tools = {t.name:t for t in await server.mcp.list_tools()}
    assert {"read_image","read_binary_file","download_file"} <= tools.keys()
    result = await server.mcp.call_tool("read_image", {"device_id":"fixture","path":name})
    wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert not result.is_error
    assert wire["content"][1]["type"] == "image"
    assert wire["content"][1]["mimeType"] == mime
    assert base64.b64decode(wire["content"][1]["data"]) == raw
    assert digest(raw) in wire["content"][0]["text"]
    assert len(calls) >= 1 and calls[0]["expected_version"] is None
    assert all(c["expected_version"] for c in calls[1:])


@pytest.mark.asyncio
async def test_mcp_native_zip_and_image_rejections(media_server, tmp_path):
    server, calls = media_server
    raw = make_zip(tmp_path / "review.zip")
    result = await server.mcp.call_tool("download_file", {"device_id":"fixture","path":"review.zip"})
    wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert not result.is_error
    resource = wire["content"][1]["resource"]
    assert resource["mimeType"] == "application/zip"
    assert base64.b64decode(resource["blob"]) == raw
    assert resource["uri"] == "remote-mcp://file/" + digest(raw)
    wrong = await server.mcp.call_tool("read_image", {"device_id":"fixture","path":"review.zip"})
    assert wrong.is_error
    (tmp_path / "broken.png").write_bytes(b"\x89PNG\r\n\x1a\ninvalid")
    broken = await server.mcp.call_tool("read_image", {"device_id":"fixture","path":"broken.png"})
    assert broken.is_error
    make_zip(tmp_path / "large.zip", NATIVE_BYTES)
    oversized = await server.mcp.call_tool("download_file", {"device_id":"fixture","path":"large.zip"})
    assert oversized.is_error


@pytest.mark.asyncio
async def test_authenticated_relay_carries_max_binary_chunk(tmp_path):
    raw = make_zip(tmp_path / "file.zip")
    worker = Worker(tmp_path)
    token, control = "a"*48, "b"*48
    state = State({"fixture":token}, control)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(state)), base_url="http://test") as client:
        agent = {"Authorization":"Bearer "+token}
        owner = {"X-Control-Token":control}
        assert (await client.post("/v1/agent/register", headers=agent, json={
            "device_id":"fixture", "hostname":"fixture", "platform":"Linux", "workspace":"test"})).status_code == 200
        request = {"device_id":"fixture","operation":"read_binary_file","arguments":{"path":"file.zip"}}
        assert (await client.post("/v1/control/dispatch",json=request)).status_code == 401
        task = asyncio.create_task(client.post("/v1/control/dispatch",headers=owner,json=request))
        await asyncio.sleep(0)
        job = (await client.post("/v1/agent/poll",headers=agent,json={"device_id":"fixture"})).json()["job"]
        data = worker.dispatch(job["operation"],job["arguments"])
        result = {"device_id":"fixture","job_id":job["job_id"],"ok":True,"data":data}
        assert (await client.post("/v1/agent/result",headers=agent,json=result)).status_code == 200
        returned = (await task).json()["data"]
        assert base64.b64decode(returned["data_base64"]) == raw[:CHUNK_BYTES]
        caps = (await client.get("/v1/control/capabilities",headers=owner)).json()
        assert caps["binary_read"] and "read_image" in caps["available_tools"]


def test_owner_download_exact_zip_and_auth(pairing, monkeypatch, tmp_path):
    a, password, state = pairing
    monkeypatch.setenv("KRW_MCP_TOOLS_ENABLED", "1")
    raw = make_zip(tmp_path / "review.zip", 5*1024*1024)
    worker = Worker(tmp_path)
    calls = []
    async def submit(req):
        assert req.operation == "read_binary_file"
        calls.append(req.arguments.copy())
        return envelope(worker, req.arguments)
    monkeypatch.setattr(state,"submit",submit)
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        form = {"device_id":"fixture","workspace_id":"default","path":"review.zip","csrf":"wrong"}
        assert client.get("/devices/download").status_code == 405
        assert client.post("/devices/download",data=form).status_code == 401
        assert client.post("/devices/login",data=login_form(client,password=password),follow_redirects=False).status_code == 303
        assert client.post("/devices/download",data=form).status_code == 403
        page = client.get("/devices")
        assert 'action="/devices/download"' in page.text
        form["csrf"] = re.search(r'name="csrf" value="([a-f0-9]{64})"',page.text).group(1)
        assert client.post("/devices/download",data=form,headers={"Origin":"https://evil.test"}).status_code == 403
        assert not calls
        result = client.post("/devices/download",data=form)
        assert result.status_code == 200
        assert result.content == raw
        assert result.headers["x-content-sha256"] == digest(raw)
        assert result.headers["content-disposition"].startswith("attachment;")
        assert result.headers["cache-control"] == "no-store"
        assert len(calls) > 1
        form["path"] = "../review.zip"
        assert client.post("/devices/download",data=form).status_code == 502
        monkeypatch.setenv("KRW_MCP_TOOLS_ENABLED","0")
        assert client.post("/devices/download",data=form).status_code == 404


@pytest.mark.asyncio
async def test_ingress_accepts_binary_result_only(monkeypatch):
    from gateway import agent_ingress as ingress
    real_client = httpx.AsyncClient
    forwarded = []
    class StubRelay:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, url, content, headers):
            forwarded.append((url, content, headers))
            return httpx.Response(200, json={"status":"accepted"})
    monkeypatch.setattr(ingress.httpx,"AsyncClient",StubRelay)
    async with real_client(transport=httpx.ASGITransport(app=ingress.app),base_url="http://test") as client:
        body = b"x" * 700_000
        auth = {"Authorization":"Bearer fixture"}
        assert (await client.post("/v1/agent/result",content=body,headers=auth)).status_code == 200
        assert forwarded[0][1] == body
        assert forwarded[0][2]["Authorization"] == auth["Authorization"]
        assert (await client.post("/v1/agent/result",content=b"x"*800_001,headers=auth)).status_code == 413
        for endpoint in ("register","poll","enroll"):
            assert (await client.post("/v1/agent/"+endpoint,content=b"x"*48_001,headers=auth)).status_code == 413
        assert len(forwarded) == 1


def test_proxy_does_not_truncate_native_media(monkeypatch,tmp_path):
    a, _, _ = load_auth(monkeypatch,tmp_path)
    body = b'{"jsonrpc":"2.0","result":{"data":"' + b"a"*(5*1024*1024) + b'"},"id":1}'
    class Backend:
        def __init__(self,*args,**kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        @asynccontextmanager
        async def stream(self,*args,**kwargs): yield httpx.Response(200,content=body,headers={"content-type":"application/json"})
    monkeypatch.setattr(a.httpx,"AsyncClient",Backend)
    with TestClient(a.app,base_url="https://tunnel.test") as client:
        request = {"jsonrpc":"2.0","id":1,"method":"tools/call"}
        reply = client.post("/mcp",json=request)
        assert reply.status_code == 200 and reply.content == body
        body = b"x"*(8*1024*1024+1)
        reply = client.post("/mcp",json=request)
        assert reply.status_code == 502 and len(reply.content) < 1024


def test_reassembler_rejects_short_chunk_and_mime_lie(tmp_path):
    make_zip(tmp_path / "file.zip", 600000)
    result = envelope(Worker(tmp_path), {"path": "file.zip", "max_bytes": 64})
    with io.BytesIO() as sink, pytest.raises(TransferError, match="chunk integrity"):
        BinaryTransfer("file.zip", sink, NATIVE_BYTES).accept(result)
    result = envelope(Worker(tmp_path), {"path": "file.zip"})
    result["data"]["mime_type"] = "image/png"
    with io.BytesIO() as sink, pytest.raises(TransferError, match="signature"):
        BinaryTransfer("file.zip", sink, NATIVE_BYTES).accept(result)


def test_native_media_capacity_rejects_before_dispatch(media_server):
    server, calls = media_server
    assert server._NATIVE_MEDIA_SLOTS.acquire(blocking=False)
    assert server._NATIVE_MEDIA_SLOTS.acquire(blocking=False)
    try:
        result = server.read_image("fixture", "sheet.png")
        assert result.is_error and not calls
    finally:
        server._NATIVE_MEDIA_SLOTS.release()
        server._NATIVE_MEDIA_SLOTS.release()


def test_proxy_stream_stops_reading_at_limit(monkeypatch, tmp_path):
    a, _, _ = load_auth(monkeypatch, tmp_path)
    consumed = []
    class Source(httpx.AsyncByteStream):
        async def __aiter__(self):
            for n in range(256):
                consumed.append(n)
                yield b"x" * 65536
        async def aclose(self):
            consumed.append("closed")
    class Backend:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @asynccontextmanager
        async def stream(self, *args, **kwargs):
            response = httpx.Response(200, stream=Source(),
                                      request=httpx.Request("POST", "http://localhost/mcp"))
            try:
                yield response
            finally:
                await response.aclose()
    monkeypatch.setattr(a.httpx, "AsyncClient", Backend)
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        reply = client.post("/mcp", json={"method": "tools/call"})
        assert reply.status_code == 502
        assert consumed == list(range(129)) + ["closed"]
        reply = client.post("/mcp", content=b"x" * (1024*1024+1))
        assert reply.status_code == 413
        assert consumed == list(range(129)) + ["closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["headers", "body", "assembly"])
async def test_owner_download_disconnect_releases_slot_and_storage(pairing, monkeypatch, tmp_path, phase):
    from urllib.parse import urlencode
    from gateway import device_admin_ui as ui
    from starlette.requests import ClientDisconnect
    import tempfile
    a, password, state = pairing
    monkeypatch.setenv("KRW_MCP_TOOLS_ENABLED", "1")
    raw = make_zip(tmp_path / "disconnect.zip", 2*1024*1024)
    worker = Worker(tmp_path)
    assembly_started = asyncio.Event()
    relay_cancelled = asyncio.Event()
    block_assembly = phase == "assembly"
    async def submit(req):
        if block_assembly:
            assembly_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                relay_cancelled.set()
        return envelope(worker, req.arguments)
    monkeypatch.setattr(state, "submit", submit)
    sinks = []
    original = tempfile.SpooledTemporaryFile
    def tracked(*args, **kwargs):
        sink = original(*args, **kwargs)
        sinks.append(sink)
        return sink
    monkeypatch.setattr(ui.tempfile, "SpooledTemporaryFile", tracked)
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        assert client.post("/devices/login", data=login_form(client,password=password),
                           follow_redirects=False).status_code == 303
        page = client.get("/devices")
        csrf = re.search(r'name="csrf" value="([a-f0-9]{64})"', page.text).group(1)
        cookie = client.cookies.get(ui.SESSION_COOKIE)
    body = urlencode({"device_id":"fixture","workspace_id":"default",
                      "path":"disconnect.zip","csrf":csrf}).encode()
    scope = {"type":"http","asgi":{"version":"3.0","spec_version":"2.4"},
             "http_version":"1.1","method":"POST","scheme":"https",
             "path":"/devices/download","raw_path":b"/devices/download","query_string":b"",
             "root_path":"","headers":[(b"host",b"tunnel.test"),
             (b"content-type",b"application/x-www-form-urlencoded"),
             (b"cookie",f"{ui.SESSION_COOKIE}={cookie}".encode()),
             (b"origin",b"https://tunnel.test")],"client":("127.0.0.1",1),"server":("tunnel.test",443)}
    async def attempt(fail):
        first=True
        events=[]
        async def receive():
            nonlocal first
            if first:
                first=False
                return {"type":"http.request","body":body,"more_body":False}
            if fail and phase == "assembly":
                await assembly_started.wait()
                return {"type":"http.disconnect"}
            await asyncio.Event().wait()
        async def send(message):
            if fail and ((phase=="headers" and message["type"]=="http.response.start") or
                         (phase=="body" and message["type"]=="http.response.body")):
                raise OSError("fixture client disconnected")
            events.append(message)
        if fail and phase in ("headers","body"):
            with pytest.raises((ClientDisconnect, OSError)):
                await a.app(dict(scope), receive, send)
        else:
            await a.app(dict(scope), receive, send)
        return events
    events=await asyncio.wait_for(attempt(True),timeout=5)
    assert len(sinks)==1 and sinks[-1].closed
    if phase=="assembly":
        assert relay_cancelled.is_set()
        assert events[0]["status"]==499
    block_assembly=False
    # Two concurrent successful follow-ups prove both semaphore slots are reusable.
    replies=await asyncio.wait_for(asyncio.gather(attempt(False),attempt(False)),timeout=10)
    for messages in replies:
        assert messages[0]["status"]==200
        assert b"".join(m.get("body",b"") for m in messages[1:])==raw
    assert len(sinks)==3 and all(s.closed for s in sinks)


@pytest.mark.asyncio
async def test_owner_download_third_concurrent_request_rejected(pairing, monkeypatch, tmp_path):
    from httpx._client import AsyncClient as RealAsyncClient
    a, password, state = pairing
    monkeypatch.setenv("KRW_MCP_TOOLS_ENABLED", "1")
    raw = make_zip(tmp_path / "parallel.zip", 1024*1024)
    worker = Worker(tmp_path)
    started = 0
    both_started = asyncio.Event()
    release = asyncio.Event()
    async def submit(req):
        nonlocal started
        if req.arguments["offset"] == 0:
            started += 1
            if started == 2:
                both_started.set()
            await release.wait()
        return envelope(worker, req.arguments)
    monkeypatch.setattr(state, "submit", submit)
    with TestClient(a.app, base_url="https://tunnel.test") as login:
        assert login.post("/devices/login", data=login_form(login,password=password),
                          follow_redirects=False).status_code == 303
        csrf = re.search(r'name="csrf" value="([a-f0-9]{64})"', login.get("/devices").text).group(1)
        cookies = dict(login.cookies)
    form = {"device_id":"fixture","workspace_id":"default","path":"parallel.zip","csrf":csrf}
    async with RealAsyncClient(transport=httpx.ASGITransport(app=a.app),
                               base_url="https://tunnel.test",cookies=cookies) as client:
        requests = [asyncio.create_task(client.post("/devices/download",data=form)) for _ in range(2)]
        try:
            await asyncio.wait_for(both_started.wait(),timeout=5)
            third = await asyncio.wait_for(client.post("/devices/download",data=form),timeout=5)
            assert third.status_code == 429
            assert started == 2
        finally:
            release.set()
            results = await asyncio.gather(*requests)
        assert all(r.status_code==200 and r.content==raw for r in results)
        again = await client.post("/devices/download",data=form)
        assert again.status_code==200 and again.content==raw
