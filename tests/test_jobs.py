import os
import subprocess as sp
import sys
import threading
import time

import pytest

from fireq import cli
from fireq.lock import wait_exit


@pytest.fixture(autouse=True)
def reset_terminating(monkeypatch):
    # A `--dry-run` test that ran earlier leaves the flag set, and then no job starts.
    monkeypatch.setattr(cli, 'dry_run', False)
    cli._terminating.clear()
    yield
    cli._terminating.clear()


def op(status, *paths):
    return {'status': status, 'resources': {'instances': list(paths)}}


def test_lxd_busy_matches_the_instance_and_its_suffixed_containers():
    volume = '/1.0/storage-pools/default/volumes/container/lbpr-1482--build?project=default'
    ops = [
        op('Running', '/1.0/instances/lbpr-1482--www'),
        op('Running', volume),
        op('Running', '/1.0/instances/lbpr-1482'),
    ]

    assert cli.lxd_busy(ops, 'lbpr-1482') == {'lbpr-1482--www', 'lbpr-1482--build', 'lbpr-1482'}


def test_lxd_busy_ignores_other_instances_and_finished_operations():
    ops = [
        op('Success', '/1.0/instances/lbpr-1482--www'),
        op('Running', '/1.0/instances/lbpr-14820--www'),
        op('Running', '/1.0/instances/lbpr-148'),
        {'status': 'Running', 'resources': None},
    ]

    assert cli.lxd_busy(ops, 'lbpr-1482') == set()


def test_stop_jobs_kills_the_whole_job_group(monkeypatch):
    # The autouse `setup` fixture mocks `cli.sp`; this test needs real processes.
    monkeypatch.setattr(cli, 'sp', sp)
    result = {}

    def job():
        result['code'] = cli.sh('sleep 30 & wait', exit=False, quiet=True, isolate=True)

    thread = threading.Thread(target=job)
    thread.start()
    for _ in range(50):
        with cli._jobs_lock:
            pids = list(cli._jobs)
        if pids:
            break
        time.sleep(0.1)
    assert pids, 'job did not start'

    started = time.time()
    cli.stop_jobs(timeout=5)
    thread.join(5)

    assert not thread.is_alive()
    assert time.time() - started < 5
    assert result['code'] != 0
    # The backgrounded sleep shares the job's process group and must be gone too.
    with pytest.raises(ProcessLookupError):
        os.killpg(pids[0], 0)
    assert not cli._jobs


def test_stop_jobs_without_running_jobs_is_a_no_op():
    cli.stop_jobs(timeout=1)

    assert not cli._jobs


def test_wait_exit_returns_once_the_process_is_gone():
    proc = sp.Popen(['sleep', '0.2'])
    reaper = threading.Thread(target=proc.wait)
    reaper.start()

    assert wait_exit(proc.pid, timeout=5)
    reaper.join()


def test_wait_exit_times_out_for_a_live_process():
    proc = sp.Popen(['sleep', '5'])
    try:
        assert not wait_exit(proc.pid, timeout=1)
    finally:
        proc.kill()
        proc.wait()


def test_run_slot_takes_a_free_slot_and_frees_it(tmp_path):
    from fireq.lock import run_slot

    with run_slot(tmp_path, 2):
        with run_slot(tmp_path, 2):
            pass
    with run_slot(tmp_path, 1):
        pass


def test_run_slot_waits_until_a_slot_is_free(tmp_path):
    from fireq.lock import run_slot

    events = []
    release = threading.Event()

    def first():
        with run_slot(tmp_path, 1):
            events.append('first in')
            release.wait(10)
            events.append('first out')

    thread = threading.Thread(target=first)
    thread.start()
    while not events:
        time.sleep(0.01)

    def waiting():
        events.append('second waits')
        release.set()

    with run_slot(tmp_path, 1, waiting=waiting, poll=0.05):
        events.append('second in')
    thread.join(10)

    assert events == ['first in', 'second waits', 'first out', 'second in']


def test_run_slot_is_freed_when_its_process_is_killed(tmp_path):
    from fireq.lock import run_slot

    code = (
        'import sys, time; from pathlib import Path; from fireq.lock import run_slot\n'
        'with run_slot(Path(sys.argv[1]), 1):\n'
        '    print("in", flush=True); time.sleep(30)'
    )
    proc = sp.Popen([sys.executable, '-c', code, str(tmp_path)], stdout=sp.PIPE)
    assert proc.stdout.readline().strip() == b'in'

    waited = []
    with run_slot(tmp_path, 1, waiting=lambda: (waited.append(1), proc.kill()), poll=0.05):
        pass
    proc.wait(10)

    assert waited == [1]


def test_job_is_stopped_with_its_children_after_the_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, 'sp', sp)
    marker = tmp_path / 'still-running'
    started = time.time()

    cmd = '(sleep 2; touch %s) & wait' % marker
    code = cli.sh(cmd, exit=False, quiet=True, isolate=True, timeout=0.5)

    assert code == cli.TIMED_OUT
    assert time.time() - started < 2
    assert not cli._jobs
    time.sleep(2)
    assert not marker.exists()


def test_job_within_its_timeout_keeps_its_exit_code(monkeypatch):
    monkeypatch.setattr(cli, 'sp', sp)

    assert cli.sh('exit 3', exit=False, quiet=True, isolate=True, timeout=5) == 3
