from pathlib import Path
import time

import pytest

from agent.command_history import decode_log_page
from agent.workspace_routes import WorkspaceRouter


@pytest.mark.parametrize('char', ['é', 'ệ', '😀'])
@pytest.mark.parametrize('split', [1, 2, 3])
def test_utf8_page_boundary(char, split):
    encoded = char.encode()
    if split >= len(encoded):
        pytest.skip('not an interior byte boundary')
    raw = b'A' * (4096 - split) + encoded + b'Z'
    first, offset = decode_log_page(raw, 0, 4096)
    assert offset == 4096 - split
    second, end = decode_log_page(raw, offset, 4096)
    assert end == len(raw)
    assert (first + second).encode() == raw


def test_live_partial_utf8():
    raw = b'A' + '😀'.encode()[:2]
    assert decode_log_page(raw, 0, 8, complete=False) == ('A', 1)
    assert decode_log_page(raw, 1, 8, complete=False) == ('', 1)
    assert decode_log_page(b'A' + '😀'.encode(), 1, 8) == ('😀', 5)


def test_malformed_terminal_bytes():
    assert decode_log_page(b'A\xff\xe1', 0, 8) == ('A\ufffd\ufffd', 3)
    with pytest.raises(ValueError, match='max_bytes too small'):
        decode_log_page('😀X'.encode(), 0, 1)


def test_cli_and_history_multilingual_pagination(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    router = WorkspaceRouter(workspace, cli_enabled=True,
                             history_path=str(tmp_path / 'protected' / 'history.sqlite'))
    expected = 'A' * 4095 + 'ệ tiếng Việt 😀\n'
    try:
        job = router.dispatch('run_cli', {'argv': ['python', '-c', "import sys;sys.stdout.write('A'*4095+'\\u1ec7 ti\\u1ebfng Vi\\u1ec7t \\U0001f600\\n')"]})['job_id']
        for _ in range(100):
            status = router.dispatch('get_cli_job', {'job_id': job})
            if status['state'] not in ('queued', 'running'):
                break
            time.sleep(.04)
        assert status['state'] == 'succeeded'
        for name in ('read_cli_log', 'read_command_history_log'):
            first = router.dispatch(name, {'job_id': job, 'offset': 0, 'max_bytes': 4096})
            assert first['next_offset'] == 4095
            second = router.dispatch(name, {'job_id': job, 'offset': first['next_offset'], 'max_bytes': 4096})
            assert first['text'] + second['text'] == expected
            assert second['next_offset'] == len(expected.encode())
    finally:
        router.shutdown()


def test_history_live_snapshot_and_storage_boundary(tmp_path):
    from types import SimpleNamespace
    from agent.command_history import CommandHistory, MAX_OUTPUT

    history = CommandHistory(tmp_path / 'history.sqlite')
    job = SimpleNamespace(job_id='a' * 32, workspace_id='default', task_id='cli',
                          argv=['python'], state='running', created_at=time.time(),
                          started_at=time.time(), finished_at=None, exit_code=None,
                          output_limit_hit=False, log=bytearray(b'A' + '😀'.encode()[:2]))
    history.record(job)
    first = history.log('default', job.job_id)
    assert (first['text'], first['next_offset']) == ('A', 1)
    job.log.extend('😀'.encode()[2:])
    history.record(job)
    second = history.log('default', job.job_id, first['next_offset'])
    assert (second['text'], second['next_offset']) == ('😀', 5)

    # Replacement of malformed bytes expands the encoded output; no partial
    # character may remain in the persisted output at the storage cap.
    job.state = 'succeeded'
    job.log = bytearray(b'A' * (MAX_OUTPUT - 2) + b'\xffX')
    history.record(job)
    tail = history.log('default', job.job_id, MAX_OUTPUT - 4)
    assert tail['text'] == 'AA'
    assert tail['total_bytes'] == MAX_OUTPUT - 2

    # A genuine incomplete terminal suffix below the cap is still replaced.
    job.log = bytearray(b'A\xf0\x9f')
    history.record(job)
    assert history.log('default', job.job_id)['text'] == 'A\ufffd'
