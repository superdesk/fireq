import fcntl
import os
import signal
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
    handlers = [(s, signal.getsignal(s)) for s in (signal.SIGINT, signal.SIGTERM)]
    yield
    for s, handler in handlers:
        signal.signal(s, handler)
    cli._terminating.clear()
    cli._jobs.clear()


# The shell exits on SIGTERM, its child ignores it and writes its pid to `%s`.
STUBBORN_CHILD = "sh -c 'echo $$ > %s; trap \"\" TERM; exec sleep 30' & wait"


def read_pid(path):
    for _ in range(50):
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.1)
    raise AssertionError('job did not start')


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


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


def test_timed_out_job_child_that_ignores_sigterm_is_killed(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, 'sp', sp)
    kill_job = cli.kill_job
    monkeypatch.setattr(cli, 'kill_job', lambda proc: kill_job(proc, timeout=1))
    pid_file = tmp_path / 'pid'

    code = cli.sh(STUBBORN_CHILD % pid_file, exit=False, quiet=True, isolate=True, timeout=0.5)

    assert code == cli.TIMED_OUT
    assert gone(read_pid(pid_file))
    assert not cli._jobs


def test_stop_jobs_kills_a_child_that_outlives_the_job_shell(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, 'sp', sp)
    pid_file = tmp_path / 'pid'
    cmd = STUBBORN_CHILD % pid_file

    thread = threading.Thread(target=lambda: cli.sh(cmd, exit=False, quiet=True, isolate=True))
    thread.start()
    child = read_pid(pid_file)

    # As a signal handler does: the job returns before `stop_jobs` runs.
    cli.signal_jobs()
    thread.join(5)
    assert not thread.is_alive()
    assert not gone(child)

    cli.stop_jobs(timeout=1)

    assert gone(child)
    assert not cli._jobs


def test_terminated_run_keeps_its_slot_until_its_job_is_gone(monkeypatch, tmp_path, gh_call):
    monkeypatch.setattr(cli, 'sp', sp)
    # `conftest` replaces the lock module with a mock.
    monkeypatch.setattr(cli, 'lock', sys.modules['fireq.lock'])
    monkeypatch.setattr(cli, 'uses_superdesk_stack', lambda ref: True)
    monkeypatch.setattr(cli.gh, 'clean_pending_statuses', lambda *a: None)
    for key, value in {
        'tmp_root': str(tmp_path), 'log_root': str(tmp_path / 'logs'),
        'max_runs': 1, 'no_statuses': True,
    }.items():
        monkeypatch.setitem(cli.conf, key, value)
    stop_jobs = cli.stop_jobs
    monkeypatch.setattr(cli, 'stop_jobs', lambda: stop_jobs(timeout=2))

    # The whole job ignores SIGTERM.
    pid_file = tmp_path / 'pid'
    job = "echo $$ > %s; trap '' TERM; sleep 30" % pid_file
    monkeypatch.setattr(
        cli, 'run_job',
        lambda *a, **kw: cli.sh(job, exit=False, quiet=True, isolate=True)
    )

    def slot_is_free():
        fd = os.open(str(tmp_path / 'slots' / '0'), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        finally:
            os.close(fd)
        return True

    seen = {}

    def terminate():
        seen['pid'] = read_pid(pid_file)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(1)
        seen['while stopping'] = (gone(seen['pid']), slot_is_free())

    thread = threading.Thread(target=terminate)
    thread.start()
    with pytest.raises(SystemExit):
        cli.run_jobs(cli.Ref('lb', 'heads/master'), None, True)
    thread.join(10)

    assert seen['while stopping'] == (False, False)
    assert gone(seen['pid'])
    assert slot_is_free()
    assert not cli._jobs
