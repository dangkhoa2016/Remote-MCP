"""Isolated live Agent/Relay CLI acceptance (no production access).

Run from repository root with development dependencies:
    python -m scripts.cli_runtime_staging_smoke
Includes an actual 305-second job; do not run against production.
"""
import os, sys, time, secrets, socket, tempfile, threading, subprocess, pathlib
import httpx, uvicorn
from gateway.relay import State, create_app
ROOT=pathlib.Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory(prefix='krw-cli-acceptance-') as td:
    root=pathlib.Path(td); workspace=root/'workspace';workspace.mkdir()
    token=secrets.token_urlsafe(32); control=secrets.token_urlsafe(40)
    state=State({'cli-fixture':token},control,cli_enabled=True)
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen()
    port=sock.getsockname()[1]
    srv=uvicorn.Server(uvicorn.Config(create_app(state),log_level='error',access_log=False))
    thread=threading.Thread(target=lambda:srv.run(sockets=[sock]),daemon=True);thread.start()
    base=f'http://127.0.0.1:{port}'
    proc=None
    log=root/'agent.log'
    try:
        end=time.monotonic()+10
        while not srv.started:
            assert time.monotonic()<end;time.sleep(.1)
        env={k:v for k,v in os.environ.items() if not k.startswith('KRW_')}
        env.update(KRW_DEVICE_ID='cli-fixture',KRW_AGENT_TOKEN=token,KRW_RELAY_URL=base,KRW_WORKSPACE_ROOT=str(workspace),KRW_ALLOW_CLI='1',KRW_AGENT_CONCURRENCY='1',KRW_CLI_TIMEOUT_SECONDS='360',KRW_LOG_COMMAND_OUTPUT='1',KRW_COMMAND_HISTORY_ENABLED='1',KRW_COMMAND_HISTORY_DB=str(root/'history.sqlite'))
        with log.open('w') as out:
            proc=subprocess.Popen([sys.executable,'-m','agent.agent'],cwd=ROOT,env=env,stdout=out,stderr=subprocess.STDOUT)
            with httpx.Client(base_url=base,headers={'X-Control-Token':control},timeout=27,trust_env=False) as c:
                def call(op,**args):
                    r=c.post('/v1/control/dispatch',json={'device_id':'cli-fixture','operation':op,'arguments':args})
                    assert r.status_code==200,(op,r.status_code)
                    j=r.json();assert j['ok'],(op,j.get('error'));return j['data']
                def wait_for(check,seconds=10):
                    end=time.monotonic()+seconds
                    while time.monotonic()<end:
                        result=check()
                        if result:return result
                        time.sleep(.2)
                    raise AssertionError('fixture deadline exceeded')
                def status(j):return call('get_cli_job',job_id=j)
                def online():return any(x['device_id']=='cli-fixture' and x['online'] for x in c.get('/v1/control/devices').json()['devices'])
                wait_for(online)
                assert call('get_device_info')['cli_timeout_seconds']==360
                print('EFFECTIVE_AGENT_CAP_360_PASS',flush=True)
                # First run tests process-group cancellation and output on both streams.
                script="import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']); print('CHILD_PID='+str(p.pid),flush=True); print('STDERR_FIXTURE',file=sys.stderr,flush=True);time.sleep(120)"
                j=call('run_cli',argv=[sys.executable,'-c',script],timeout_seconds=150)['job_id']
                def child_ready():
                    import re
                    m=re.search(r'CHILD_PID=(\d+)',log.read_text())
                    return int(m.group(1)) if m and 'STDERR_FIXTURE' in log.read_text() else None
                child=wait_for(child_ready)
                assert status(j)['state']=='running'
                print('LIVE_STDOUT_STDERR_BEFORE_COMPLETION_PASS',flush=True)
                call('cancel_cli_job',job_id=j)
                wait_for(lambda:status(j)['state']=='cancelled')
                def child_stopped():
                    p=pathlib.Path(f'/proc/{child}/stat')
                    try:return p.read_text().split(') ',1)[1][0]=='Z'
                    except FileNotFoundError:return True
                wait_for(child_stopped)
                print('PROCESS_GROUP_CANCEL_PASS (child absent or zombie, not executing)',flush=True)
                # Exact elapsed wall time >300 seconds; no time mocking.
                start=time.monotonic()
                script="import time,sys; print('EXTENDED_START',flush=True); print('EXTENDED_STDERR',file=sys.stderr,flush=True);time.sleep(305);print('EXTENDED_DONE',flush=True)"
                j=call('run_cli',argv=[sys.executable,'-c',script],timeout_seconds=340)['job_id']
                assert status(j)['timeout_seconds']==340
                wait_for(lambda:'EXTENDED_START' in log.read_text())
                print('LONG_CLI_STARTED timeout=340 sleep=305',flush=True)
                last=0
                while True:
                    elapsed=time.monotonic()-start
                    st=status(j)
                    assert online() and proc.poll() is None
                    if elapsed-last>=30:
                        print(f'LONG_CLI_PROGRESS elapsed={elapsed:.1f}s state={st["state"]}',flush=True);last=elapsed
                    if st['state'] not in ('queued','running'):
                        assert st['state']=='succeeded' and st['exit_code']==0 and elapsed>=305,(st,elapsed)
                        break
                    assert elapsed<355
                    time.sleep(2)
                assert 'EXTENDED_DONE' in log.read_text()
                result=call('read_cli_log',job_id=j,offset=0,max_bytes=4096)
                assert all(s in result['text'] for s in ('EXTENDED_START','EXTENDED_STDERR','EXTENDED_DONE'))
                print(f'LONG_CLI_OVER_300_PASS elapsed={elapsed:.2f}s exit=0',flush=True)
                print('EXTENDED_CLI_LIVE_E2E_PASS',flush=True)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=10)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()
        srv.should_exit=True;thread.join(timeout=10);sock.close()
