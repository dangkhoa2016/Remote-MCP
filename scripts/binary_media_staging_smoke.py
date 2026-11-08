"""Isolated localhost media acceptance (no production access).

Run from the repository root: python -m scripts.binary_media_staging_smoke
Requires requirements-dev.txt and unused loopback ports 8765–8767.
"""
import argparse, asyncio, base64, hashlib, os, secrets, socket, subprocess, sys, tempfile, threading, time, zipfile
from pathlib import Path
import httpx, httpx2, uvicorn
from PIL import Image
from pytest import MonkeyPatch
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.transport_security import TransportSecuritySettings
from gateway.relay import State, create_app

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/'tests'))
from test_local_auth import load_auth, authenticate, token_form

def sha(data): return hashlib.sha256(data).hexdigest()

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--large-file-mib", type=int, choices=(5, 63), default=5)
args = parser.parse_args()

with tempfile.TemporaryDirectory(prefix='krw-media-live-') as name, MonkeyPatch.context() as mp:
    root=Path(name)
    workspace=root/'workspace'; workspace.mkdir()
    raw=os.urandom(1200*900*3)
    Image.frombytes('RGB',(1200,900),raw).save(workspace/'sheet.png')
    png=(workspace/'sheet.png').read_bytes()
    assert 2*1024*1024 < len(png) < 4*1024*1024
    for filename,size in [('small.zip',1300000),('large.zip',args.large_file_mib*1024*1024)]:
        with zipfile.ZipFile(workspace/filename,'w',compression=zipfile.ZIP_STORED) as z:
            z.writestr('fixture.bin',os.urandom(size))
    control=secrets.token_urlsafe(40); token=secrets.token_urlsafe(32)
    mp.setenv('KRW_CONTROL_TOKEN',control)
    mp.setenv('KRW_OAUTH_ENABLED','1')
    mp.setenv('KRW_MCP_TOOLS_ENABLED','1')
    mp.setenv('KRW_DEVICE_ENROLLMENT_ENABLED','1')
    mp.setenv('KRW_DEVICE_ADMIN_TOOLS_ENABLED','1')
    mp.setenv('KRW_RELAY_URL','http://127.0.0.1:8766')
    auth,_,password=load_auth(mp,root)
    from gateway import server
    state=State({'fixture':token},control,enrollment_enabled=True,enrollment_db_path=str(root/'devices.sqlite'))
    apps=[(8766,create_app(state)),(8767,server.mcp.streamable_http_app(stateless_http=True,json_response=True,transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,allowed_hosts=['127.0.0.1:*'],allowed_origins=[]))),(8765,auth.app)]
    sockets=[]
    servers=[]
    proc=None
    try:
        # Reserve local ports without touching existing services.
        for port,_ in apps:
            sock=socket.socket();sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);sock.bind(('127.0.0.1',port));sock.listen();sockets.append(sock)
        for (port,app),sock in zip(apps,sockets):
            srv=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error',access_log=False))
            thread=threading.Thread(target=lambda s=srv,k=sock:s.run(sockets=[k]),daemon=True)
            thread.start();servers.append((srv,thread))
        deadline=time.monotonic()+10
        while not all(s.started for s,_ in servers):
            assert time.monotonic()<deadline,'localhost services failed to start'
            time.sleep(.1)
        env={k:v for k,v in os.environ.items() if not k.startswith('KRW_')}
        env.update(KRW_DEVICE_ID='fixture',KRW_AGENT_TOKEN=token,KRW_RELAY_URL='http://127.0.0.1:8765',KRW_WORKSPACE_ROOT=str(workspace),KRW_AUTO_ENROLL='0',KRW_AGENT_CONCURRENCY='4')
        with (root/'agent.log').open('w') as log:
            proc=subprocess.Popen([sys.executable,'-m','agent.agent'],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
            with httpx.Client(base_url='http://127.0.0.1:8766',timeout=10,trust_env=False) as c:
                until=time.monotonic()+12
                while not c.get('/v1/control/devices',headers={'X-Control-Token':control}).json()['devices']:
                    assert time.monotonic()<until,'Agent not registered'
                    time.sleep(.1)
            print('LIVE AGENT via public ingress: registered',flush=True)
            with httpx.Client(base_url='http://127.0.0.1:8765',timeout=20,trust_env=False) as c:
                verifier,code=authenticate(c,auth,password)
                response=c.post('/token',data=token_form(auth,verifier,code))
                assert response.status_code==200,'OAuth token exchange failed'
                access=response.json()['access_token']
            print('LIVE OAuth authorization + PKCE + token exchange: PASS',flush=True)
            async def run_mcp():
                async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+access},timeout=45,trust_env=False) as client:
                    async with streamable_http_client('http://127.0.0.1:8765/mcp',http_client=client) as (read,write):
                        async with ClientSession(read,write,read_timeout_seconds=50) as session:
                            await session.initialize()
                            tools=await session.list_tools()
                            assert {'read_image','download_file','read_binary_file'}<={t.name for t in tools.tools}
                            print('LIVE MCP discovery: 3 media tools found',flush=True)
                            r=await session.call_tool('read_image',{'device_id':'fixture','path':'sheet.png'})
                            assert not r.is_error, 'image tool failed'
                            image=next(c for c in r.content if c.type=='image')
                            assert image.mime_type=='image/png' and base64.b64decode(image.data)==png
                            print(f'LIVE native ImageContent: {len(png)} bytes, SHA-256={sha(png)}, exact original pixels',flush=True)
                            r=await session.call_tool('download_file',{'device_id':'fixture','path':'small.zip'})
                            assert not r.is_error,'ZIP resource failed'
                            resource=next(c.resource for c in r.content if c.type=='resource')
                            z=(workspace/'small.zip').read_bytes()
                            assert base64.b64decode(resource.blob)==z and resource.mime_type=='application/zip'
                            print(f'LIVE EmbeddedResource ZIP: {len(z)} bytes, SHA-256={sha(z)}',flush=True)
                            r=await session.call_tool('download_file',{'device_id':'fixture','path':'large.zip'})
                            assert r.is_error,'native limit not enforced'
                            print('LIVE native limit: oversized ZIP denied',flush=True)
            asyncio.run(run_mcp())
            # Browser owner session cookie is Secure. On this local HTTP-only
            # fixture manually forward the cookie to emulate the TLS browser hop.
            import re
            with httpx.Client(base_url='http://127.0.0.1:8765',timeout=50,trust_env=False) as c:
                page=c.get('/devices')
                nonce=re.search(r'name="nonce" value="([^"]+)"',page.text).group(1)
                login=c.post('/devices/login',data={'nonce':nonce,'username':'localuser','password':password})
                assert login.status_code==303
                cookie=login.cookies.get('__Secure-krw-admin')
                headers={'Cookie':'__Secure-krw-admin='+cookie}
                page=c.get('/devices',headers=headers)
                csrf=re.search(r'name="csrf" value="([a-f0-9]{64})"',page.text).group(1)
                params={'csrf':csrf,'device_id':'fixture','workspace_id':'default','path':'large.zip'}
                started=time.monotonic()
                res=c.post('/devices/download',headers=headers,data=params)
                print(f'LIVE owner transfer status={res.status_code} elapsed={time.monotonic()-started:.2f}s',flush=True)
                z=(workspace/'large.zip').read_bytes()
                assert res.status_code==200 and res.content==z and res.headers['x-content-sha256']==sha(z)
                assert zipfile.ZipFile(__import__('io').BytesIO(res.content)).testzip() is None
                print(f'LIVE owner browser ZIP download: {len(z)} bytes, SHA-256={sha(z)}, exact archive',flush=True)
            print('BINARY_MEDIA_LIVE_E2E_PASS',flush=True)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=10)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()
        for srv,_ in servers:srv.should_exit=True
        for srv,thread in servers:thread.join(timeout=8)
        for sock in sockets:sock.close()
