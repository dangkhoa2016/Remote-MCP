"""Responsive login/devices UI and username handling regression tests."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from gateway.ui_theme import normalize_username
from test_local_auth import begin, load_auth
from test_web_pairing import login_form, pairing


def test_whitespace_username_normalization():
    assert normalize_username(" \n lo\tcal \r user ") == "localuser"
    assert normalize_username("l o c a l u s e r") == "localuser"
    assert normalize_username("\u00a0local\u2003user\u00a0") == "localuser"
    assert normalize_username(" localuser ") == "localuser"
    assert normalize_username(" \t \r\n ") == ""


def test_oauth_login_normalizes_username_and_keeps_oauth_controls(monkeypatch, tmp_path):
    a, _, password = load_auth(monkeypatch, tmp_path)
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        page, _, nonce = begin(a, client)
        assert page.status_code == 200
        assert 'class="auth"' in page.text
        assert 'name="username"' in page.text
        assert 'name="password"' in page.text
        assert "form-action 'self' https://chatgpt.com" in page.headers["content-security-policy"]
        script = client.get("/login-guard.js")
        assert r"replace(/\s+/g" in script.text
        login = client.post("/authorize", data={
            "nonce": nonce, "username": " \n local \t user \r ", "password": password,
        }, follow_redirects=False)
        assert login.status_code == 303


def test_password_whitespace_is_never_normalized(monkeypatch, tmp_path):
    a, _, password = load_auth(monkeypatch, tmp_path)
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        _, _, nonce = begin(a, client)
        login = client.post("/authorize", data={
            "nonce": nonce, "username": " localuser ",
            "password": " " + password + " ",
        }, follow_redirects=False)
        assert login.status_code == 401


def test_devices_page_and_username_normalization(pairing):
    a, password, _ = pairing
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        login_page = client.get("/devices")
        assert login_page.status_code == 200
        assert 'class="auth"' in login_page.text
        assert "script-src 'self'" in login_page.headers["content-security-policy"]
        login = client.post("/devices/login", data=login_form(
            client, username=" local \n user ", password=password
        ), follow_redirects=False)
        assert login.status_code == 303
        dashboard = client.get("/devices")
        assert dashboard.status_code == 200
        assert "<h1>Devices</h1>" in dashboard.text
        assert 'class="stats"' in dashboard.text
        assert "Enrolled devices" in dashboard.text
        assert "form-action 'self'" in dashboard.headers["content-security-policy"]
        assert re.search(r'name="csrf" value="[a-f0-9]{64}"', dashboard.text)


def test_devices_password_is_not_trimmed(pairing):
    a, password, _ = pairing
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        login = client.post("/devices/login", data=login_form(
            client, username="localuser", password=password + "\n",
        ), follow_redirects=False)
        assert login.status_code == 401


def test_bulk_select_all_script_and_markup(pairing):
    import secrets
    from gateway.device_enrollment import pairing_code
    a, password, state = pairing
    for name in ("select-a", "select-b"):
        token = secrets.token_urlsafe(32)
        pending = state.enrollments.enroll(type("Device", (), {"device_id": name,
            "hostname": name, "platform": "Linux", "workspace": "project"})(), token)
        state.enrollments.approve(name, pairing_code(token, pending["challenge"]))
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        assert client.post("/devices/login", data=login_form(client, password=password),
                           follow_redirects=False).status_code == 303
        page = client.get("/devices")
        assert 'id="select-all-devices"' in page.text
        assert page.text.count('form="bulk-remove" name="device_ids"') == 2
        assert 'name="confirm" value="yes" required' in page.text
        assert 'src="/devices-selection.js"' in page.text
        js = client.get("/devices-selection.js")
        assert js.status_code == 200
        assert "master.indeterminate" in js.text and "confirm.checked = false" in js.text
        assert "selected > 100" in js.text
        assert "script-src 'self'" in page.headers['content-security-policy']


def test_bulk_selection_javascript_behavior(pairing):
    """Execute the actual served JavaScript in a minimal DOM event fixture."""
    import json
    import shutil
    import subprocess
    import pytest
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the JavaScript behavior fixture")
    a, _, _ = pairing
    with TestClient(a.app, base_url="https://tunnel.test") as client:
        response = client.get("/devices-selection.js")
        assert response.status_code == 200
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
let checks = 0;
function check(value) { assert.ok(value); checks++; }
function run(n) {
  function el() {
    return {checked:false, disabled:false, indeterminate:false,
      textContent:'', handlers:{},
      addEventListener(type, f) { this.handlers[type]=f; },
      fire(type) { let stopped=false;
        this.handlers[type]({preventDefault(){stopped=true;}});
        return stopped;
      }};
  }
  const boxes=Array.from({length:n},el);
  const master=el(), confirm=el(), button=el(), count=el(), form=el();
  form.querySelector=s=>s.includes('confirm')?confirm:button;
  const document={getElementById:id=>({'select-all-devices':master,
    'bulk-remove':form,'selected-device-count':count})[id],
    querySelectorAll:()=>boxes};
  vm.runInNewContext(source,{document});
  check(button.disabled && count.textContent.startsWith('0 / '+n+' selected'));
  check(master.disabled === (n===0));
  check(form.fire('submit'));
  if (!n) return;
  master.checked=true; master.fire('change');
  check(boxes.every(b=>b.checked) && master.checked && !master.indeterminate);
  check(count.textContent.startsWith(n+' / '+n+' selected'));
  check(button.disabled && !confirm.checked);
  confirm.checked=true; confirm.fire('change');
  check(button.disabled === (n>100));
  check(form.fire('submit') === (n>100));
  master.checked=false; master.fire('change');
  check(boxes.every(b=>!b.checked) && !confirm.checked && button.disabled);
  boxes[0].checked=true; boxes[0].fire('change');
  check(master.indeterminate === (n>1));
  check(master.checked === (n===1));
  confirm.checked=true; confirm.fire('change');
  check(!button.disabled && !form.fire('submit'));
  if(n>1) {
    boxes[1].checked=true; boxes[1].fire('change');
    check(!confirm.checked && button.disabled && form.fire('submit'));
  }
}
for (const n of [0,1,2,99,100,101,256]) run(n);
vm.runInNewContext(source,{document:{getElementById:()=>null}});
console.log('JS_SELECTION_CHECKS='+checks);
"""
    result = subprocess.run([node, "-e", harness], input=json.dumps(response.text),
                            text=True, capture_output=True, timeout=10, check=True)
    assert "JS_SELECTION_CHECKS=80" in result.stdout, result.stdout


def test_owner_bulk_remove_form_boundary_and_security(pairing):
    from urllib.parse import urlencode
    import secrets
    from gateway.device_enrollment import pairing_code
    a, password, state = pairing
    ids = [f"bulk-fixture-{i:03}" for i in range(101)]
    for name in ids:
        token = secrets.token_urlsafe(32)
        pending = state.enrollments.enroll(type("Device", (), {"device_id":name,
            "hostname":name,"platform":"Linux","workspace":"fixture"})(), token)
        state.enrollments.approve(name, pairing_code(token, pending["challenge"]))
    url = "/devices/remove-many"
    def payload(csrf, selected, confirmed="yes"):
        return urlencode([("csrf",csrf),("confirm",confirmed)] +
                         [("device_ids",name) for name in selected])
    headers={"Content-Type":"application/x-www-form-urlencoded"}
    with TestClient(a.app,base_url="https://tunnel.test") as client:
        assert client.post(url,content=payload("bad",ids),headers=headers).status_code==401
        assert client.post("/devices/login",data=login_form(client,password=password),
                           follow_redirects=False).status_code==303
        page=client.get("/devices")
        csrf=re.search(r'name="csrf" value="([a-f0-9]{64})"',page.text).group(1)
        assert page.text.count('form="bulk-remove" name="device_ids"')==101
        assert client.post(url,content=payload("bad",ids[:1]),headers=headers).status_code==403
        assert client.post(url,content=payload(csrf,ids[:1]),
                           headers={**headers,"Origin":"https://foreign.test"}).status_code==403
        for selected,confirmed in [(ids,"yes"),([], "yes"),([ids[0],ids[0]],"yes"),(ids[:1],"no")]:
            assert client.post(url,content=payload(csrf,selected,confirmed),
                               headers=headers).status_code==400
        assert client.post(url,content=payload(csrf,[ids[0],"unknown-fixture"]),
                           headers=headers).status_code==404
        assert len(state.enrollments.registered())==101
        result=client.post(url,content=payload(csrf,ids[:100]),headers=headers,
                           follow_redirects=False)
        assert result.status_code==303
        assert [row["device_id"] for row in state.enrollments.registered()]==ids[100:]


def test_bounded_form_reader_stops_consuming_oversized_stream():
    import asyncio
    from fastapi import Request
    from gateway.request_body import read_bounded_body
    async def run(limit):
        reads=0
        async def receive():
            nonlocal reads
            reads+=1
            return {"type":"http.request","body":b"x"*4096,"more_body":True}
        request=Request({"type":"http","method":"POST","path":"/fixture","headers":[]},receive)
        assert await read_bounded_body(request,limit) is None
        assert reads==limit//4096+1
    for limit in (8192,16384):
        asyncio.run(run(limit))


def test_shared_theme_supports_browser_preference_and_manual_choice():
    from gateway.ui_theme import STYLES, THEME_CONTROL, THEME_SCRIPT

    assert "prefers-color-scheme:dark" in STYLES
    assert '[data-theme="dark"]' in STYLES
    assert 'value="auto"' in THEME_CONTROL
    assert 'value="light"' in THEME_CONTROL
    assert 'value="dark"' in THEME_CONTROL
    assert "localStorage" in THEME_SCRIPT
    assert "delete document.documentElement.dataset.theme" in THEME_SCRIPT
