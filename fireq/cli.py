"""Command line interface

It uses `mustache`__ templates from `tpl` directory to generate
straightforward bash scripts.

__ https://mustache.github.io/mustache.5.html
"""
import argparse
import datetime as dt
import json
import os
import random
import re
import signal
import subprocess as sp
import threading
import time
import tempfile
import urllib.request
import base64
from concurrent import futures
from collections import namedtuple, OrderedDict
from pathlib import Path

from pystache import Renderer

from . import log, conf, pretty_json, gh, lock

dry_run = False
ssh_opts = (
    '-o StrictHostKeyChecking=no '
    '-o UserKnownHostsFile=/dev/null '
    '-o LogLevel=Error'
)

Scope = namedtuple('Scope', 'name, tpldir, repo')
scopes = [
    Scope('sd', 'superdesk', 'superdesk/superdesk'),
    #Scope('sds', 'superdesk-server', 'superdesk/superdesk-core'),
    #Scope('sdc', 'superdesk-client', 'superdesk/superdesk-client-core'),
    #Scope('sdp', 'superdesk-planning', 'superdesk/superdesk-planning'),
    Scope('sda', 'superdesk-analytics', 'superdesk/superdesk-analytics'),
    Scope('fil', 'superdesk-fidelity', 'superdesk/superdesk-fi'),
    Scope('stt', 'superdesk-stt', 'superdesk/superdesk-stt'),
    Scope('lb', 'liveblog', 'liveblog/liveblog'),
    Scope('nr', 'newsroom', 'superdesk/newsroom'),
    Scope('bel', 'superdesk-belga', 'superdesk/superdesk-belga'),
    #Scope('anp', 'superdesk', 'superdesk/superdesk-anp'),
    #Scope('scl', 'superdesk', 'superdesk/superdesk-cp-lji'),
    #Scope('ncl', 'newsroom-app', 'superdesk/newsroom-app-cp-lji'),
    Scope('scp', 'superdesk', 'superdesk/superdesk-cp'),
    Scope('ncp', 'newsroom-app', 'superdesk/newsroom-app-cp'),
    #Scope('tlp', 'superdesk-tlp', 'superdesk/superdesk-tlp'),
    #Scope('sdpriv', 'superdesk-private', 'superdesk/superdesk-private'),
    Scope('nra', 'newsroom-app', 'superdesk/newsroom-app'),
    #Scope('tgas', 'superdesk', 'superdesk/superdesk-tga'),
    #Scope('tgan', 'newsroom-app', 'superdesk/newsroom-app-tga'),
    Scope('sttn', 'newsroom-app', 'superdesk/newsroom-app-stt'),
    Scope('sdansa', 'superdesk', 'superdesk/superdesk-ansa'),
    Scope('aaps', 'superdesk', 'superdesk/superdesk-aap'),
    Scope('sdewtn', 'superdesk', 'superdesk/superdesk-ewtn'),
    Scope('sdnepali', 'superdesk', 'superdesk/superdesk-nepali'),
    Scope('sdsp', 'superdesk', 'superdesk/superdesk-sp'),
    #Scope('sdinsr', 'superdesk', 'superdesk/superdesk-insajder'),
    Scope('bor', 'superdesk', 'superdesk/superdesk-borsen'),
    Scope('etv', 'superdesk', 'superdesk/superdesk-etv'),
    Scope('aapn', 'newsroom-app', 'superdesk/newsroom-aap'),
    Scope('dna', 'superdesk', 'superdesk/superdesk-dna'),
    Scope('pesacheck', 'superdesk', 'superdesk/superdesk-pesacheck'),
    Scope('spm', 'superdesk', 'superdesk/superdesk-publisher-mode'),
    Scope('ilglobo', 'superdesk', 'superdesk/superdesk-ilglobo'),
    Scope('sfw', 'superdesk', 'superdesk/superdesk-sfw'),
    Scope('ef', 'superdesk', 'superdesk/superdesk-ef'),
]
scopes = namedtuple('Scopes', [i[0] for i in scopes])(*[i for i in scopes])
checks = {
    # this checks are trigerred from superdesk-core using travis job
    # keeping it commented here for now
    # scopes.sd.name: ('npmtest', 'flake8'),
    # scopes.sdc.name: ('npmtest', 'e2e'),
    # scopes.sds.name: ('flake8', 'nose', 'behave', 'docs'),
    # scopes.bel.name: ('pytest',),
    # scopes.tlp.name: ('pytest',),
}


class Ref(namedtuple('Ref', 'scope, val, uid, sha')):
    __slots__ = ()

    def __new__(cls, scope, ref, sha=None):
        scope = getattr(scopes, scope)
        if ref.startswith('pull/'):
            uid = ('pr', re.sub('[^0-9]', '', ref))
        elif ref.startswith('tags/'):
            uid = ('tag', re.sub('^tags/', '', ref))
        else:
            ref = re.sub('^heads/', '', ref)
            uid = ('', ref)
            ref = 'heads/' + ref

        name_cleaned = re.sub('[^a-z0-9]', '', uid[1].lower())
        uid = '%s%s-%s' % (scope.name, uid[0], name_cleaned)
        ref = super().__new__(cls, scope, ref, uid, sha)
        if not sha:
            sha = gh.get_sha(ref)
            ref = ref._replace(sha=sha)
        return ref

    def __str__(self):
        return 'Ref(uid=%s ref=%r sha=%s)' % (self.uid, self.val, self.sha)

    def __repr__(self):
        return str(self)

    @property
    def is_pr(self):
        return re.match('^pull/\d*$', self.val)


class Logs(namedtuple('Logs', 'path, www')):
    __slots__ = ()

    def __new__(cls, uid):
        root = Path(conf['log_root'])
        path = (
            'all/{time:%Y%m%d-%H%M%S}-{rand:02d}-{uid}/'
            .format(
                uid=uid,
                time=dt.datetime.now(),
                rand=random.randint(0, 99)
            )
        )
        current = root / path
        current.mkdir(parents=True, exist_ok=True)
        previous = current / 'previous'

        latest = root / 'latest' / uid
        latest.parent.mkdir(parents=True, exist_ok=True)
        if latest.exists():
            previous.exists() or previous.symlink_to(latest.resolve())
            latest.unlink()
        latest.symlink_to(current)

        return super().__new__(cls, path, str(root / 'www' / uid))

    def file(self, target):
        return Path(conf['log_root']) / self.path / target

    def url(self, target=''):
        return conf['log_url'] + self.path + target


def render_tpl(tpl, ctx=None, search_dirs=None):
    if search_dirs is None:
        search_dirs = 'tpl'
    kw = {
        'file_extension': False,
        'search_dirs': search_dirs,
        'missing_tags': 'strict'
    }
    renderer = Renderer(**kw)
    return renderer.render(tpl, ctx)


def endpoint(tpl, scope=None, *, tpldir=None, expand=None, header=True):
    def val(name, default=None):
        if name in expand:
            return expand.pop(name)
        return default

    def get_ctx():
        # TODO: move superdesk based logic to separate file
        name = val('name', 'superdesk')
        scope = val('scope', scopes.sd.name)
        repo = '/opt/%s' % name
        repo_env = '%s/env' % repo
        repo_ref = val('repo_ref') or 'heads/master'
        repo_sha = val('repo_sha', '')
        repo_remote = val('repo_remote') or (
            'git@github.com:superdesk/superdesk.git'
        )
        repo_server = val('repo_server', '%s/server' % repo)
        repo_client = val('repo_client', '%s/client' % repo)

        fireq_json = val('fireq_json', '/opt/superdesk/env/src/superdesk-core/.fireq.json')

        develop = val('develop', False) and 1 or ''
        testing = val('testing') and 1 or ''
        host = val('host', 'localhost')
        host_ssl = 1
        host_url = 'http%s://%s/' % (host_ssl and 's', host)
        db_host = val('db_host', 'localhost')
        db_name = name
        db_local = db_host == 'localhost'
        test_data = val('test_data', develop) and 1 or ''
        superdesk_stack = val('superdesk_stack') and 1 or ''
        pkg_upgrade = val('pkg_upgrade', False) and 1 or ''
        ssh = 'ssh %s' % ssh_opts

        is_pr = re.match('^pull/\d*$', repo_ref)
        is_superdesk = name == 'superdesk'
        logs = '/var/log/%s' % name
        config = '%s/env.sh' % repo
        activate = '%s/activate.sh' % repo

        try:
            env = conf['env'][scope] or {}
        except (KeyError, TypeError):
            env = {}
        env_string = '\n'.join([
            '{key}={val}'.format(key=key, val=val) for key, val in env.items()
        ])

        return locals()

    expand = dict(expand or {})
    scope = scope or expand.get('scope')
    scope = getattr(scopes, scope) if scope else scopes[0]

    tpldir = tpldir or ('tpl/' + scope.tpldir)
    search_dirs = ['tpl/' + scopes[0].tpldir, 'tpl']
    if tpldir != scopes[0].tpldir:
        search_dirs.insert(0, tpldir)

    # TODO: move superdesk based logic to separate file
    expand.update({
        'scope': scope.name,
        # Authenticated by the git extraheader from build-init.sh, so the token
        # stays out of build logs and the instance's .git/config.
        'repo_remote': 'https://github.com/{repo}.git'.format(repo=scope.repo),
        'github_basic_credentials': base64.b64encode("{}:{}".format(
            "petrjasek",
            conf["github_access_token"],
        ).encode()).decode(),  # used to authenticate private repos
    })

    if scope == scopes.sd:
        pass
    #elif scope == scopes.sds:
        #expand.update({
            #'repo_server': '/opt/superdesk/server-core',
            #'fireq_json': '/opt/superdesk/server-core/.fireq.json',
        #})
    #elif scope == scopes.sdc:
        #expand.update({
            #'repo_client': '/opt/superdesk/client-core/e2e/client',
        #})
    elif scope == scopes.lb:
        expand.update({
            'name': 'liveblog',
        })
    elif scope == scopes.nr:
        expand.update({
            'name': 'newsroom',
            'fireq_json': '/opt/newsroom/.fireq.json',
        })
    elif scope.tpldir == scopes.nra.tpldir:
        # Check to see if this scope uses the ``newsroom-app`` template directory
        # This is so customer repos such as ``newsroom-app-stt`` or ``newsroom-app-tga``
        # will use these config changes as well as the ``newsroom-app`` test app
        expand.update({
            'name': 'newsroom',
            'fireq_json': '/opt/newsroom/.fireq.json',
        })
    elif scope == scopes.bel:
        expand.update({
            'prod_api_path': '/opt/superdesk/env/src/superdesk-core/prod_api',
            'fireq_json': '/opt/superdesk/.fireq.json',
        })
    else:
        expand.update({
            'test_data': 0
        })

    ctx = get_ctx()
    if expand:
        ctx.update(expand)
    if header:
        tpl = '{{>header.sh}}\n' + tpl

    return render_tpl(tpl, ctx, search_dirs)


# Job shells started by `run_job`. Each runs in its own process group so that a
# terminated `fire ci` can stop a job and everything it spawned before the
# per-instance lock is released. Otherwise the job keeps running as an orphan
# and overlaps with the next run on the same containers (see `stop_jobs`).
_jobs = {}
_jobs_lock = threading.Lock()
_terminating = threading.Event()


# Exit code of a job stopped for running longer than its timeout, the same
# code the `timeout` command uses.
TIMED_OUT = 124


def _call(cmd, isolate=False, timeout=None, **kw):
    if not isolate:
        return sp.call(cmd, **kw)

    proc = sp.Popen(cmd, start_new_session=True, **kw)
    with _jobs_lock:
        _jobs[proc.pid] = proc
    try:
        code = proc.wait(timeout)
    except sp.TimeoutExpired:
        kill_job(proc)
        code = TIMED_OUT

    # A job of a run that is being terminated stays tracked for `stop_jobs`.
    if not (_terminating.is_set() and job_alive(proc)):
        with _jobs_lock:
            _jobs.pop(proc.pid, None)
    return code


def job_alive(proc):
    """True while the process group of a job shell has a member left."""
    # An exited shell counts as a member until it is waited for.
    proc.poll()
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def wait_jobs(procs, timeout):
    """Wait until the jobs in `procs` are gone, return the ones that are not."""
    deadline = time.time() + timeout
    while True:
        procs = [proc for proc in procs if job_alive(proc)]
        if not procs or time.time() >= deadline:
            return procs
        time.sleep(0.1)


def end_jobs(procs, timeout, kill_timeout=10):
    """Wait for signalled jobs to end, SIGKILL what is left after `timeout`.

    A job has ended when its process group is empty: a child that ignores
    SIGTERM outlives the job shell.
    """
    left = wait_jobs(procs, timeout)
    for proc in left:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    # Bounded, so a process that is slow to die cannot hold the run forever.
    left = wait_jobs(left, kill_timeout)
    if left:
        log.error('jobs still alive after SIGKILL: %s', [proc.pid for proc in left])

    with _jobs_lock:
        for proc in procs:
            _jobs.pop(proc.pid, None)


def kill_job(proc, timeout=30):
    """SIGTERM a job shell and its children, SIGKILL them after `timeout`."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    end_jobs([proc], timeout)


def signal_jobs():
    """Send SIGTERM to every running job shell and its children.

    Safe inside a signal handler: it does not wait. `stop_jobs` waits.
    """
    _terminating.set()
    with _jobs_lock:
        procs = list(_jobs.values())

    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def stop_jobs(timeout=60):
    """Stop all running jobs and wait for them, SIGKILL after `timeout`.

    Do not call it from a signal handler: the interrupted frame may be inside
    `Popen.wait` on the same process, and waiting again there can deadlock.
    """
    # A second SIGTERM or SIGINT must not end the wait: its handler raises.
    # Handlers can only be changed in the main thread.
    signals = ()
    if threading.current_thread() is threading.main_thread():
        signals = (signal.SIGINT, signal.SIGTERM)
    handlers = [(s, signal.signal(s, signal.SIG_IGN)) for s in signals]
    try:
        signal_jobs()
        with _jobs_lock:
            procs = list(_jobs.values())
        end_jobs(procs, timeout)
    finally:
        for s, handler in handlers:
            signal.signal(s, handler)


def lxd_busy(operations, uid):
    """Names of the `uid` containers that have a running LXD operation.

    `operations` is the output of `lxc operation list --format json`.
    """
    busy = set()
    for op in operations:
        if op.get('status') != 'Running':
            continue
        for paths in (op.get('resources') or {}).values():
            for path in paths or []:
                name = path.split('?', 1)[0].rstrip('/').rsplit('/', 1)[-1]
                if name == uid or name.startswith(uid + '--'):
                    busy.add(name)
    return busy


def wait_for_lxd(uid, timeout=600):
    """Wait until LXD has no running operation on the `uid` containers.

    Killing an `lxc copy` client does not cancel the copy inside the LXD
    daemon. Starting the next run while it is still going leaves a storage
    volume without an instance, and every later copy to that name fails with
    "Cannot create volume, already exists on target storage".
    """
    if dry_run:
        return

    deadline = time.time() + timeout
    while True:
        try:
            out = sp.check_output('lxc operation list --format json', shell=True)
            busy = lxd_busy(json.loads(out.decode() or '[]'), uid)
        except Exception as e:
            log.warning('cannot list LXD operations, not waiting: %s', e)
            return

        if not busy:
            return
        if time.time() > deadline:
            raise SystemExit(
                'LXD is still busy with %s after %ss' % (', '.join(sorted(busy)), timeout)
            )
        log.info('waiting for LXD operations on %s', ', '.join(sorted(busy)))
        time.sleep(5)


def sh(cmd, log_file=None, exit=True, header=True, quiet=False, env=None, isolate=False, timeout=None):
    if header:
        cmd = 'set -eux\n%s' % cmd
    if env:
        cmd = '%s\n\n%s' % ('\n'.join('%s=%r' % v for v in env.items()), cmd)
    if log_file:
        cmd = (
            '(time ({cmd})) 2>&1'
            '  | tee -a {path}'
            '  | aha -w --black >> {path}.htm;'
            '[ "0" = "${{PIPESTATUS[0]}}" ] && true'
            .format(cmd=cmd, path=log_file)
        )

    if not quiet or dry_run:
        print(cmd)
    if dry_run:
        log.info('Dry run!')
        return 0

    if len(cmd) > 100:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8') as tmp:
            tmp.write(cmd)
            tmp.flush()
            code = _call('/bin/bash {}'.format(tmp.name), isolate, timeout, shell=True)
    else:
        code = _call(cmd, isolate, timeout, executable='/bin/bash', shell=True)

    if exit and code:
        raise SystemExit(code)
    return code


def run_job(target, tpl, ctx, logs, lxc_clean=False):
    started = time.time()
    gh.post_status(target, ctx, logs)
    cmd = endpoint(tpl, expand=ctx)
    log_file = logs.file(target + '.log')
    log_url = logs.url(target + '.log')
    log.info('pending: url=%s', log_url)
    logs.file(target + '.sh').write_text(cmd)
    error, code = 'terminated', 1
    try:
        # A job that hangs would otherwise keep its run slot forever.
        timeout = conf['job_timeout'] * 60 or None
        code = sh(cmd, log_file, exit=False, quiet=True, isolate=True, timeout=timeout)
        if _terminating.is_set():
            error = 'terminated'
        elif code == TIMED_OUT:
            error = 'stopped after %s minutes' % conf['job_timeout']
            sh('echo "fireq: %s"' % error, log_file, exit=False, quiet=True)
        else:
            error = None if code == 0 else 'failure: code=%s' % code
    except Exception as e:
        logs.file(target + '.exception').write_text(e)
        error = str(e)
    finally:
        duration = time.time() - started
        duration = '%dm%ds' % (duration // 60, duration % 60)
        gh.post_status(target, ctx, logs, code=code, duration=duration)

        info = 'duration=%s url=%s' % (duration, log_url)
        if error:
            log.error('%s %s', error, info)
        else:
            log.info('success: %s', info)

        if lxc_clean and conf['lxc_clean'] and error != 'terminated':
            cmd = 'lxc delete -f %s--%s || true' % (ctx['uid'], target)
            sh(cmd, log_file, exit=False, quiet=True)
    return code


def run_jobs_with_lock(scope, ref, *a, **kw):
    ref = Ref(scope, ref)

    def terminate(*a):
        signal_jobs()
        raise SystemExit('Terminated.')
    signal.signal(signal.SIGINT, terminate)
    signal.signal(signal.SIGTERM, terminate)
    # A `gh-pull` worker process runs one ref after another.
    _terminating.clear()

    with lock.kill_previous('fire_run_jobs:{0.uid}:'.format(ref)):
        try:
            wait_for_lxd(ref.uid)
            run_jobs(ref, *a, **kw)
        finally:
            # The lock is released right after this, and the next run for this
            # instance may start, so no job of this run may still be running.
            stop_jobs()


def uses_superdesk_stack(ref):
    """Whether a Liveblog ref builds on the same containers as Superdesk.

    A branch opts in with `"superdesk_stack": true` in its `.fireq.json`. Without
    it, or when the file cannot be read, Liveblog keeps its own base and data
    containers, which is what branches on Python 3.8 need.
    """
    if ref.scope.name != 'lb':
        return False
    url = 'repos/%s/contents/.fireq.json?ref=%s' % (ref.scope.repo, ref.sha)
    try:
        content = base64.b64decode(gh.call(url)['content']).decode()
        return json.loads(content).get('superdesk_stack') is True
    except Exception as e:
        log.error('no .fireq.json for %s: %s', ref, e)
        return False


def run_jobs(ref, targets=None, all=False):
    def ctx(_ref, _logs):
        started = time.time()
        uid = _ref.uid
        scope = _ref.scope.name
        repo_ref = _ref.val
        repo_name = _ref.scope.repo
        repo_sha = _ref.sha
        superdesk_stack = uses_superdesk_stack(_ref)
        _own_stack = _ref.scope.name == "lb" and not superdesk_stack
        lxc_base = "base-sd--18-04" if _own_stack else conf['lxc_base']
        lxc_build = '%s--build' % uid
        host = '%s.%s' % (uid, conf['domain'])
        host_ssl = True
        host_logs = _logs.www
        logs_url = '%swww/%s' % (conf['log_url'], uid)
        db_host = "data-lb" if _own_stack else conf['lxc_data']
        db_name = uid
        test_data = 1
        restart_url = (
            'http://{domain}{url_prefix}/{ref.scope.name}/{ref.val}/restart'
            .format(
                domain=conf['domain'],
                url_prefix=conf['url_prefix'],
                ref=_ref
            )
        )
        del _ref, _logs, _own_stack
        return locals()

    logs = Logs(ref.uid)
    ctx = ctx(ref, logs)
    codes = []

    default_targets = (
        ['build', 'www'] +
        ['check-' + i for i in checks.get(ref.scope.name, ())]
    )
    commands = ['reset', 'deploy']
    if targets is None:
        failed_targets = gh.clean_statuses(ref, default_targets, logs)
        targets = default_targets if all else failed_targets
        targets = targets or default_targets
    else:
        targets = [t for t in targets if t in (default_targets + commands)]

    for cmd in set(commands).intersection(set(targets)):
        targets.remove(cmd)
        if cmd == 'reset' and ctx['uid'] in conf['protected_dbs']:
            log.error('skip reset for %(uid)s: protected db', ctx)
            continue
        c = dict(ctx, no_statuses=1)
        code = run_job(cmd, '{{>ci-%s.sh}}' % cmd, c, logs)
        codes.append((cmd, code))

    if not targets:
        return

    for target in targets:
        if target == 'build':
            continue
        gh.post_status(target, ctx, logs, started=False)

    target = 'build'
    ctx.update(clean_build='')
    if target in targets:
        targets.remove(target)
        ctx.update(clean_build=1)

    def clean(*a, targets=tuple(targets) + (target,)):
        signal_jobs()
        gh.clean_pending_statuses(ref, targets, logs)
        raise SystemExit('Terminated.')
    signal.signal(signal.SIGINT, clean)
    signal.signal(signal.SIGTERM, clean)

    def queued():
        log.info('waiting for a free run slot: %s', ctx['uid'])
        gh.post_status('build', ctx, logs, started=False)

    # A run holds its slot from the build until its last job has ended.
    slots = Path(conf['tmp_root']) / 'slots'
    with lock.run_slot(slots, conf['max_runs'], waiting=queued):
        try:
            code = run_job(target, '{{>ci-build.sh}}', ctx, logs)
            if code != 0:
                log.error('%s %s', target, ctx['uid'])
                raise SystemExit(code)
            codes.append((target, code))

            jobs = {}
            with futures.ThreadPoolExecutor() as pool:
                target = 'www'
                if target in targets:
                    targets.remove(target)
                    j = pool.submit(run_job, target, '{{>ci-www.sh}}', ctx, logs, True)
                    jobs[j] = target

                for target in targets:
                    ctx = dict(ctx, db_host='localhost', testing=1)
                    inner = endpoint('{{>%s.sh}}' % target, expand=ctx)
                    c = dict(ctx, target=target, inner=inner)
                    j = pool.submit(run_job, target, '{{>ci-check.sh}}', c, logs, True)
                    jobs[j] = target

            for f in futures.as_completed(jobs):
                target = jobs[f]
                try:
                    code = f.result()
                except Exception as exc:
                    log.exception('%s ctx=%s', exc, pretty_json(ctx))
                else:
                    codes.append((target, code))
        finally:
            # No job of this run may be running when the slot is freed.
            stop_jobs()

    code = 1 if [i[1] for i in codes if i[1] != 0] else 0
    state = 'failure' if code else 'success'
    log.info('%s: %s', state, ' '.join('%s=%s' % i for i in codes))
    if code:
        raise SystemExit(code)


def gen_files(commit, no_diff):
    def save(target, name, tpldir, filename, **opts):
        is_bash = True if target.endswith('.sh') else False
        txt = endpoint(
            '{{>%s}}' % target, name,
            tpldir='tpl/' + tpldir,
            expand=opts,
            header=is_bash,
        )
        p = Path('files') / tpldir / (filename or target)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt)
        print('+ updated "%s"' % p)

    sh(render_tpl('{{>files.sh}}'))

    items = [
        ('sd', 'superdesk', [
            ('install.sh', 'install', {'repo_ref': 'heads/1.0'}),
            ('install.sh', 'install-dev', {'develop': True}),
            ('lxc-init.sh', 'lxc-init', {}),
            ('README.md', None, {}),

        ]),
        ('lb', 'liveblog', [
            ('install.sh', 'install', {'repo_ref': 'heads/master'}),
            ('install.sh', 'install-dev', {'develop': True}),
            ('lxc-init.sh', 'lxc-init', {}),
            ('README.md', None, {}),
        ]),
        ('sd', 'superdesk-new', [
            ('install.sh', 'install', {}),
        ]),
        ('nr', 'newsroom', [
            ('install.sh', 'install', {}),
        ]),
        ('nra', 'newsroom-app', [
            ('install.sh', 'install', {}),
        ]),
    ]
    for scope_name, tpldir, files in items:
        for target, filename, opts in files:
            save(target, scope_name, tpldir, filename, **opts)

    if not no_diff:
        sh('cd files; git diff')
    if not commit:
        return

    sh('''
    cd files
    git add -A
    git commit -m "{}"
    git push
    '''.format(commit))


def lxc_ls(opts):
    names = sp.check_output('lxc ls -c n --format csv %s' % opts, shell=True)
    return sorted(names.decode().split())


def mongo_ls(pattern):
    cmd = '''
    echo "show databases" | mongo --host {data} | grep -oE "{pattern}" || true
    '''.format(data=conf['lxc_data'], pattern=pattern)
    names = sp.check_output(cmd, shell=True)
    return sorted(set(names.decode().split()))


def ci_nginx(lxc_prefix=None, ssl=False, live=False):
    label = lxc_prefix
    if not lxc_prefix:
        # generate nginx config for all ci instances
        lxc_prefix = '(%s)' % '|'.join(s.name for s in scopes)
        label = 'ci'
        ssl = True

    names = lxc_ls('"^%s(pr)?-[a-z0-9]*$" status=running' % lxc_prefix)
    cert_name = 'sd-master'
    if cert_name in names:
        # acme.sh uses first domain for directory name
        names.remove(cert_name)
        names.insert(0, cert_name)
    hosts = [{
        'name': n,
        'host': '%s.%s' % (n, conf['domain']),
        'ssl': not n.split('-', 1)[0].endswith('pr') and ssl,
    } for n in names]
    proxy_ssh = [{
        'port': p,
        'name': n,
        'host': '%s.%s' % (n, conf['domain'])
    } for p, n in conf['proxy_ssh'].items()]
    txt = render_tpl('{{>ci-nginx.sh}}', {
        'label': label,
        'hosts': hosts,
        'cert': ssl,
        'live': live and 1 or '',
        'proxy_ssh': proxy_ssh,
        'ssh': 'ssh %s' % ssh_opts,
    })
    sh(txt, quiet=True)


def gh_refs(scope=None):
    if scope is None:
        for s in scopes:
            for a in gh_refs(s):
                yield a
        return

    for i in gh.call('repos/%s/branches?per_page=100' % scope.repo):
        yield i, Ref(scope.name, 'heads/%s' % i['name'], i['commit']['sha'])
    for i in gh.call('repos/%s/pulls?state=open&per_page=100' % scope.repo):
        yield i, Ref(scope.name, 'pull/%s' % i['number'], i['head']['sha'])


def gh_pull():
    """
    Github pulling: check if all webhooks have been running for new refs
    """
    state = {}
    state_file = Path(conf['tmp_root']) / 'gh-pull.json'
    if state_file.exists():
        state = state_file.read_text()
        try:
            state = json.loads(state)
        except Exception:
            pass

    new_state = []
    skipped = []
    for i, ref in gh_refs():
        new_state.append(str(ref))
        if str(ref) in state:
            continue
        r = gh.call('repos/{0.scope.repo}/git/commits/{0.sha}'.format(ref))
        t = dt.datetime.strptime(r['committer']['date'], '%Y-%m-%dT%H:%M:%SZ')
        if dt.datetime.utcnow() - t > dt.timedelta(days=1):
            # the newest refs are only interested
            continue

        skipped.append(ref)
        for context, s in gh.get_statuses(ref):
            skipped.pop()
            break

    state_file.write_text(json.dumps(new_state, indent=2))
    # skipped.append(Ref('sd', 'naspeh')) #testing
    if not skipped:
        return

    log.info('gh-pull: no statuses for: %s', skipped)
    # using processes here, because run_jobs uses signals
    with futures.ProcessPoolExecutor() as pool:
        jobs = [
            pool.submit(run_jobs_with_lock, ref.scope.name, ref.val)
            for ref in skipped
        ]
        for future in futures.as_completed(jobs):
            try:
                future.result()
            except Exception as e:
                log.exception(e)


def gh_clean(scope, using_mongo=False):
    """
    Remove contaner and related databases if
    - pull request was closed
    - branch was removed
    otherwise keep container and related databases alive
    """
    def ls_names(scope):
        pattern = '^%s(pr)?-[a-z0-9-]*' % scope
        if using_mongo:
            return mongo_ls(pattern)
        else:
            return lxc_ls('"%s"' % pattern)

    scopes_ = [getattr(scopes, s) for s in scope] if scope else scopes
    for s in scopes_:
        skips = []
        for i, ref in gh_refs(s):
            skips.append('^%s$' % ref.uid)
            # sh('lxc-start -n %s || true' % ref.uid)

        skips = '(%s)' % '|'.join(skips)
        clean = [n for n in ls_names(s.name) if not re.match(skips, n)]
        if not clean:
            log.info('%s: nothing to clean', s.name)
            continue

        # "*--build" containers should be removed in the end,
        # snapshots were based on them, so reverse sorting there
        clean = ' '.join(sorted(clean, reverse=True))
        sh('./fire lxc-rm {0}'.format(clean, s.name))
    # update nginx
    sh('./fire ci-nginx')


def gh_hook(path, url):
    from fireq import web

    path = Path(path)
    headers, body = json.loads(path.read_text())
    data = json.dumps(body, indent=2, sort_keys=True).encode()
    headers['X-Hub-Signature'] = web.get_signature(data)
    headers['Content-Length'] = len(data)
    req = urllib.request.Request(url, data, headers)
    try:
        resp = urllib.request.urlopen(req)
        log.info('%s: %s', resp.status, resp.reason)
    except Exception as e:
        log.error(e)


def main(args=None):
    global dry_run

    cmds = OrderedDict()
    aliases = {}

    def command(v):
        p = cmds.get(aliases.get(v, v))
        if p is None:
            raise ValueError
        return p

    def cmd(name, **a):
        alias = a.pop('alias', None)
        a.setdefault('formatter_class', argparse.ArgumentDefaultsHelpFormatter)
        p = argparse.ArgumentParser('fire %s' % name, **a)
        p.arg = lambda *a, **kw: p.add_argument(*a, **kw) and p
        p.exe = lambda f: p.set_defaults(exe=f) and p
        p.inf = lambda v: setattr(p, 'description', v) or p

        p.arg('--dry-run', action='store_true')
        cmds[name] = p
        if alias:
            aliases[alias] = name
        return p

    cmd('config')\
        .inf('show all config values (with defaults ones)')\
        .exe(lambda a: print(pretty_json(conf)))

    cmd('gen-files')\
        .inf('generate install scripts')\
        .arg('-c', '--commit', help='provide commit message')\
        .arg('--no-diff', help='skip "git diff" on files branch')\
        .exe(lambda a: gen_files(a.commit, a.no_diff))

    cmd('render', alias='r')\
        .inf('render endpoint from "tpl" directory')\
        .arg('name')\
        .arg('-s', '--scope', choices=scopes._fields)\
        .arg('-t', '--tpldir')\
        .arg('--env', default='')\
        .arg('--dev', action='store_true')\
        .arg('--host', default='localhost', help='host')\
        .exe(lambda a: print(endpoint(
            '%s\n{{>%s.sh}}' % (a.env, a.name),
            tpldir=a.tpldir,
            expand={
                'scope': a.scope,
                'develop': a.dev,
                'host': a.host,
            }
        )))

    cmd('ci')\
        .inf('CI: run defined targets')\
        .arg('scope', choices=scopes._fields)\
        .arg('ref')\
        .arg('-t', '--target', action='append', default=None)\
        .arg('-a', '--all', action='store_true')\
        .exe(lambda a: run_jobs_with_lock(a.scope, a.ref, a.target, a.all))

    cmd('ci-nginx')\
        .inf('CI: update nginx sites')\
        .arg('-p', '--lxc-prefix', choices=('dev',))\
        .arg('--ssl', action='store_true')\
        .arg('--live', action='store_true')\
        .exe(lambda a: ci_nginx(a.lxc_prefix, a.ssl, a.live))

    cmd('gh-pull')\
        .inf('check if all webhooks have been running')\
        .exe(lambda a: gh_pull())

    cmd('gh-clean')\
        .inf('clean containers and databases using info from Github')\
        .arg('-s', '--scope', choices=scopes._fields, action='append')\
        .arg('--using-mongo', action='store_true')\
        .exe(lambda a: gh_clean(a.scope, a.using_mongo))

    cmd('gh-hook')\
        .inf('run webhook with saved request from Github')\
        .arg('path')\
        .arg('url', nargs='?', default='http://localhost:8081/dev/hook')\
        .exe(lambda a: gh_hook(a.path, a.url))

    cmd('lxc-db')\
        .inf('LXC: manage container related databases')\
        .arg('lxc_name')\
        .arg('-d', '--db-name', default='')\
        .arg('-c', '--clean', action='store_true', default='')\
        .arg('-b', '--backup', default='', help='backup name')\
        .arg('-r', '--restore', default='', help='restore name')\
        .exe(lambda a: sh(endpoint(
            'cat <<"EOF2" | {{ssh}} {{lxc_name}}\n'
            '{{>header.sh}}\n'
            '{{>lxc-db.sh}}\n'
            'EOF2',
            re.sub('pr$', '', (a.db_name or a.lxc_name).split('-', 1)[0]),
            header=False,
            expand={
                'lxc_name': a.lxc_name,
                'db_name': a.db_name,
                'clean': a.clean,
                'backup': a.backup,
                'restore': a.restore,
            }
        ), quiet=True))

    cmd('lxc-ssh')\
        .inf('LXC: login to container via SSH')\
        .arg('name')\
        .arg('-c', '--cmd', default='')\
        .exe(lambda a: sh(
            'ssh {ssh_opts} $(lxc exec {name} -- hostname -I) {cmd}'
            .format(ssh_opts=ssh_opts, name=a.name, cmd=a.cmd)
        ))

    cmd('lxc-wait')\
        .inf('LXC: wait when container is ready for SSH login')\
        .arg('name')\
        .arg('--start', action='store_true')\
        .exe(lambda a: sh(render_tpl('{{>lxc-wait.sh}}'), env={
            'name': a.name,
            'start': a.start and 1 or ''
        }))

    cmd('lxc-init')\
        .inf('LXC: create minimal container with sshd')\
        .arg('name')\
        .arg('--mount-src', default='')\
        .arg('--mount-cache', default='/var/cache/fireq')\
        .arg('--mount-ssh', action='store_true', default='')\
        .arg('-k', '--authorized-keys', default='')\
        .arg('--no-login', action='store_true', default='')\
        .arg('--opts', default=conf['lxc_opts'], help='lxc-create options')\
        .exe(lambda a: sh(endpoint('{{>lxc-init.sh}}', header=False), env={
            k: getattr(a, k)
            for k in (
                'name opts mount_src mount_cache mount_ssh '
                'authorized_keys no_login'
                .split()
            ) if getattr(a, k)
        }))

    cmd('lxc-base')\
        .inf('LXC: create base container with all possible packages')\
        .arg('name')\
        .arg('-c', '--create', action='store_true', default='')\
        .exe(lambda a: sh(endpoint('{{>lxc-base.sh}}', header=False, expand={
            'lxc_name': a.name,
            'create': a.create,
        }), quiet=True))

    cmd('lxc-data')\
        .inf('LXC: create container with data services')\
        .arg('name')\
        .arg('-c', '--create', action='store_true', default='')\
        .arg('-t', '--testing', action='store_true', default='')\
        .arg('--env', default='')\
        .exe(lambda a: sh('''
        [ -z "{create}" ] || ./fire lxc-init {name}
        (
            ./fire r --env={env!r} add-dbs
            [ -z "{testing}" ] || ./fire r --env={env!r} testing
        ) | ./fire lxc-ssh {name}
        '''.format(
            name=a.name,
            env=a.env,
            create=a.create,
            testing=a.testing,
        )))

    cmd('lxc-rm')\
        .inf('LXC: remove containers and related databases')\
        .arg('n', nargs='+')\
        .exe(lambda a: sh(render_tpl('{{>lxc-rm.sh}}', {
            'names': a.n,
            'db_host': conf['lxc_data'],
        }), quiet=True))

    cmd('lxc-expose')\
        .inf('LXC: expose 80 port from container')\
        .arg('name')\
        .arg('domain')\
        .arg('-c', '--clean', action='store_true')\
        .exe(lambda a: sh(render_tpl('{{>lxc-expose.sh}}', {
            'name': a.name,
            'domain': a.domain,
            'clean': a.clean and 1 or ''
        })))

    usage = '\n'.join(
        ['fire <cmd> ...\n\ncommands:'] +
        [
            '  {:<12} {}'.format(n, p.description)
            for n, p in cmds.items()
        ]
    )
    parser = argparse.ArgumentParser('fire', usage=usage)
    parser.add_argument('cmd', type=command)
    parser.add_argument('options', nargs=argparse.REMAINDER)
    args = parser.parse_args(args)
    args = args.cmd.parse_args(args.options)

    dry_run = getattr(args, 'dry_run', dry_run)
    if dry_run:
        conf['no_statuses'] = True

    args.exe(args)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit('^C')
