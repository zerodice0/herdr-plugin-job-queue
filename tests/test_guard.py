import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
import unittest

import guard
import job_queue_ui
import jobq
import test_jobq
from test_jobq import HAS_TOML, MIB, PYTHON, REPO

GUARD = (PYTHON, str(REPO / 'guard.py'))
CGROUP = Path('/sys/fs/cgroup')
SYSTEMCTL = ('systemctl', '--user')
WORKER = r'''import os, pathlib, signal, socket, subprocess, sys, time
stem = pathlib.Path(sys.argv[1])
size = int(sys.argv[2])
mode = sys.argv[3]
blocks = [bytearray(size << 20)]
blocks[0][::4096] = bytes([1]) * (len(blocks[0]) // 4096)
listener = None
child = None
if mode == 'tcp':
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
if mode == 'window':
    listener = socket.socket(socket.AF_UNIX)
    listener.connect(sys.argv[4])
if mode == 'spawn':
    child = subprocess.Popen(sys.argv[4:])
if mode == 'term':
    def interrupted(*_):
        stem.with_suffix('.term').touch()
        sys.exit(42)
    signal.signal(signal.SIGTERM, interrupted)
def ready(suffix, text):
    staging = stem.with_suffix(suffix + '.tmp')
    staging.write_text(text)
    staging.replace(stem.with_suffix(suffix))
ready('.ready', f'{time.monotonic_ns()} {os.getpid()}')
if mode == 'oom':
    while not stem.with_suffix('.warm').exists():
        time.sleep(.02)
    for _ in range(7):
        block = bytearray(4 << 20)
        block[::4096] = bytes([1]) * (len(block) // 4096)
        blocks.append(block)
        time.sleep(.04)
    ready('.warmed', '')
    while not stem.with_suffix('.burn').exists():
        time.sleep(.02)
    block = bytearray(104 << 20)
    block[::4096] = bytes([1]) * (len(block) // 4096)
    blocks.append(block)
if mode == 'inherit':
    while not stem.with_suffix('.spawn').exists():
        time.sleep(.02)
    child = subprocess.Popen(sys.argv[4:])
while not stem.with_suffix('.go').exists():
    time.sleep(.02)
if child is not None:
    assert child.wait(timeout=6) == 0
ready('.end', str(time.monotonic_ns()))
'''
TREE = '''import pathlib, subprocess, sys, time
base, worker = sys.argv[1:]
children = [subprocess.Popen([sys.executable, worker, base + str(n), '13', 'hold']) for n in range(3)]
p = pathlib.Path(base)
tmp = p.with_suffix('.tmp')
tmp.write_text(f'{time.monotonic_ns()} {__import__("os").getpid()}')
tmp.replace(p.with_suffix('.ready'))
for child in children:
    assert child.wait(timeout=12) == 0
'''


class GuardPolicyTests(unittest.TestCase):
    def test_config_keeps_valid_keys_when_others_are_invalid(self):
        from contextlib import redirect_stderr
        from io import StringIO
        errors = StringIO()
        with redirect_stderr(errors):
            settings = guard.Settings.read({'enroll': '40M', 'interval': 0, 'keep': ['local-editor'],
                                           'pause_limit': True, 'pause_below': '0', 'agents': 'x'})
        self.assertEqual((settings.enroll, settings.interval, settings.keep, settings.pause_limit,
                          settings.pause_below, settings.agents), (40 * MIB, .5, {'local-editor'}, 240, 0, set()))
        self.assertEqual(len(errors.getvalue().splitlines()), 3)

    def test_auto_job_with_unknown_exit_code_is_not_a_success(self):
        self.assertEqual(job_queue_ui.result_text({'rc': None, 'oom': False}), '종료')
        self.assertIn('OOM', job_queue_ui.result_text({'rc': None, 'oom': True}))


@unittest.skipUnless(HAS_TOML, 'Isolated guard limits need tomllib')
class GuardScopeTests(test_jobq.QueueSandbox):
    @classmethod
    def setUpClass(cls):
        test_jobq.QueueScopeTests.setUpClass()
        if not (CGROUP / 'cgroup.controllers').is_file() or not shutil.which('busctl'):
            raise unittest.SkipTest('Delegated cgroup v2 and busctl required')

    def setUp(self):
        super().setUp()
        self.source_unit = self.slice.removesuffix('.slice') + 'source.scope'
        self.guard_proc = None
        self.anchor = subprocess.Popen(('systemd-run', '--user', '--scope', '--quiet', '--collect',
                                        '--unit=' + self.source_unit, '--', '/usr/bin/sleep', '60'),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(self.clean_anchor)
        # Query until systemd reports the new group.
        def source_group():
            if self.anchor.poll() is not None:
                raise unittest.SkipTest(f'Cannot start isolated source scope: {self.anchor.communicate()[1]!r}')
            result = subprocess.run((*SYSTEMCTL, 'show', '-p', 'ControlGroup', '--value', self.source_unit),
                                    capture_output=True, text=True, timeout=4)
            value = result.stdout.strip()
            return value if value.startswith('/') and Path(value).name == self.source_unit else None
        group = self.until(source_group, 'test source scope')
        self.source = CGROUP / group.lstrip('/')
        self.env['JOBQ_GUARD_SOURCES'] = group
        manager = next(parent for parent in self.source.parents if parent.name == f'user@{os.getuid()}.service')
        self.destination = manager / self.slice
        if not os.access(self.source / 'cgroup.procs', os.W_OK):
            raise unittest.SkipTest('User cgroup migration is unavailable')
        if not (self.source / 'cgroup.freeze').exists():
            raise unittest.SkipTest('cgroup.freeze is not available')
        self.worker = self.root / 'worker.py'
        self.worker.write_text(WORKER)
        self.configure()
        self.set_memory(512)

    def clean_anchor(self):
        subprocess.run((*SYSTEMCTL, 'stop', self.source_unit), capture_output=True, timeout=4)
        try:
            self.anchor.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            self.anchor.kill()
            self.anchor.communicate(timeout=4)
        if hasattr(self, 'source'):
            self.assertFalse(self.source.exists(), f'Leftover source scope: {self.source}')

    def stop_scopes(self):
        test_jobq.QueueScopeTests.stop_scopes(self)
        self.assertFalse(self.destination.exists(), f'Leftover test slice: {self.destination}')

    def tearDown(self):
        try:
            if self.guard_proc is not None and self.guard_proc.poll() is None:
                self.guard_proc.terminate()
                self.finish(self.guard_proc)
        finally:
            super().tearDown()

    def configure(self, *, max='64M', pause_limit=30):
        self.config.write_text(f'host_reserve = "0M"\n[guard]\nenroll = "32M"\nmax = "{max}"\n'
                               f'interval = 0.10\npause_below = "128M"\nresume_above = "256M"\n'
                               f'pause_limit = {pause_limit}\n')

    def daemon(self):
        child = subprocess.Popen((*GUARD, 'run'), env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.children.append(child)
        self.guard_proc = child
        self.until(lambda: self.status()['guard']['running'], 'guard to hold its lock')
        return child

    def thaw(self):
        result = subprocess.run((*GUARD, 'thaw'), env=self.env, capture_output=True, text=True, timeout=4)
        self.assertEqual(result.returncode, 0, result.stderr)

    def raw(self, *argv, stdin=subprocess.DEVNULL):
        dest = self.source / 'cgroup.procs'
        # The test launcher is not moved. Only the newly forked fixture enters the source scope.
        def enter_source():
            with dest.open('w') as procs:
                procs.write(str(os.getpid()))
        child = subprocess.Popen(argv, cwd=self.cwd, env=self.env, stdin=stdin, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True, preexec_fn=enter_source)
        self.children.append(child)
        return child

    def args(self, base, size=40, mode='hold', *args, executable=PYTHON):
        return (str(executable), str(self.worker), str(base), str(size), mode, *args)

    def hog(self, name, *, mode='hold', args=(), executable=PYTHON):
        base = self.root / name
        child = self.raw(*self.args(base, 40, mode, *args, executable=executable))
        self.ready(base)
        return child, base

    def group(self, pid):
        proc = guard.proc_stat(pid)
        return guard.proc_group(proc) if proc is not None else None

    def auto(self, pid):
        return self.until(lambda: next((r for r in self.status()['running'] if r.get('auto') and r['pid'] == pid), None),
                          f'{pid} to enter an auto scope')

    def scope(self, row):
        return self.destination / jobq.auto_scope(row['id'])

    def check_pause(self, row, paused):
        self.until(lambda: jobq.auto_frozen(self.scope(row)) is paused, f"{row['id']} paused={paused}")

    def done(self, *pairs):
        for _, base in pairs:
            self.release(base)
        for child, _ in pairs:
            self.finish(child)

    def two_hogs(self):
        self.daemon()
        a = self.hog('old')
        first = self.auto(a[0].pid)
        b = self.hog('new')
        second = self.auto(b[0].pid)
        return a, b, first, second

    def alias(self, name):
        path = self.root / name
        shutil.copyfile(PYTHON, path)
        path.chmod(0o755)
        return path

    def test_single_hog_moves_and_finishes_with_status_and_stats(self):
        self.addCleanup(subprocess.run, (*SYSTEMCTL, 'revert', self.slice), capture_output=True, timeout=4)
        subprocess.run((*SYSTEMCTL, 'set-property', '--runtime', self.slice, 'MemoryMax=48M'),
                       check=True, capture_output=True, timeout=4)
        self.daemon()
        child, base = self.hog('single')
        row = self.auto(child.pid)
        self.assertEqual(self.group(child.pid), self.scope(row))
        self.assertEqual(row['est'], 48 * MIB)
        self.assertEqual((self.scope(row) / 'memory.swap.max').read_text().strip(), str(24 * MIB))
        self.assertEqual(row['pane'], self.env['HERDR_PANE_ID'])
        self.assertEqual(row['cwd'], str(self.cwd))
        self.assertEqual(self.status()['other_units'], [])
        self.assertIn('[자동] python3 worker.py', self.cli('status').stdout)
        self.assertIn(' / ≤48M', self.cli('status').stdout)
        self.done((child, base))
        recent = self.until(lambda: self.status()['recent'], 'finished auto job')
        self.assertIsNone(recent[0]['rc'])
        self.assertFalse(recent[0]['oom'])
        stats = json.loads(self.cli('stats', '--json').stdout)
        self.assertEqual((stats['jobs'], stats['auto'], stats['auto_oom'], stats['waited']), (0, 1, 0, 0))
        self.assertEqual(stats['estimates'], {})
        self.assertIn('자동 작업 1개', self.cli('stats').stdout)

    def test_oom_hog_dies_alone_and_is_recorded(self):
        self.daemon()
        sibling = self.hog('sibling')
        sibling_row = self.auto(sibling[0].pid)
        hog, base = self.hog('oom', mode='oom')
        row = self.auto(hog.pid)
        base.with_suffix('.warm').touch()
        self.until(base.with_suffix('.warmed').exists, 'post-move memory allocation')
        self.until(lambda: self.auto(hog.pid)['current'] >= 16 * MIB, 'OOM fallback sample')
        base.with_suffix('.burn').touch()
        self.finish(hog, -signal.SIGKILL)
        self.until(lambda: not self.scope(row).exists(), 'OOM scope to disappear')
        result = self.until(lambda: self.status()['recent'], 'recorded OOM')[0]
        self.assertTrue(result['oom'], result)
        self.assertIsNone(result['rc'])
        self.assertEqual(self.group(sibling[0].pid), self.scope(sibling_row))
        self.done(sibling)
        self.assertEqual(json.loads(self.cli('stats', '--json').stdout)['auto_oom'], 1)

    def test_agents_stay_in_source_and_heavy_children_move(self):
        self.daemon()
        child_base = self.root / 'compute'
        runner = self.root / 'omp-python-runner-test' / 'runner-test.py'
        runner.parent.mkdir()
        runner.symlink_to(self.worker)
        command = (PYTHON, str(runner), str(child_base), '40', 'hold')
        agent = self.hog('agent', mode='spawn', args=command, executable=self.alias('omp'))
        self.ready(child_base)
        pid = self.child_pid(child_base)
        self.assertEqual(self.auto(pid)['label'], 'python3 runner-test.py')
        self.assertEqual(self.group(agent[0].pid), self.source)
        self.release(child_base)
        self.done(agent)

    def test_interactive_shell_stays_in_source(self):
        self.daemon()
        base = self.root / 'shell-child'
        shell = self.raw('/usr/bin/bash', '-s', stdin=subprocess.PIPE)
        import shlex
        shell.stdin.write("printf -v big '%*s' 41000000 ''; " + shlex.join(self.args(base)) + '\n')
        shell.stdin.flush()
        self.ready(base)
        self.auto(self.child_pid(base))
        self.assertEqual(self.group(shell.pid), self.source)
        self.release(base)
        self.finish(shell)

    def test_agent_inheriting_a_scope_is_evacuated_with_its_subtree(self):
        self.daemon()
        agent, descendant = self.root / 'agent', self.root / 'descendant'
        (self.root / 'claude').mkdir()
        command = self.args(agent, 1, 'spawn', *self.args(descendant, 1), executable=self.alias('claude/2.1.355'))
        parent = self.hog('spawner', mode='inherit', args=command)
        row = self.auto(parent[0].pid)
        parent[1].with_suffix('.spawn').touch()
        self.ready(agent)
        self.ready(descendant)
        for base in (agent, descendant):
            self.until(lambda: self.group(self.child_pid(base)) == self.source, f'{base.name} evacuated')
        self.assertEqual(self.group(parent[0].pid), self.scope(row))
        self.release(descendant)
        self.release(agent)
        self.done(parent)

    def test_many_small_children_move_as_a_tree(self):
        self.daemon()
        base = self.root / 'pool'
        parent = self.raw(PYTHON, '-c', TREE, str(base), str(self.worker))
        self.ready(base)
        row = self.auto(parent.pid)
        for n in range(3):
            worker = self.root / f'pool{n}'
            self.ready(worker)
            self.until(lambda: self.group(self.child_pid(worker)) == self.scope(row), 'pool member migration')
            self.release(worker)
        self.finish(parent)

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_newest_is_paused_and_both_jobs_can_finish(self):
        a, b, first, second = self.two_hogs()
        self.set_memory(32)
        self.check_pause(second, True)
        self.check_pause(first, False)
        self.assertIn('[자동·멈춤]', self.cli('status').stdout)
        self.release(b[1])
        self.done(a)
        # With no other running job, the paused job must thaw even under pressure.
        self.finish(b[0])
        stats = self.until(lambda: (stats if (stats := json.loads(self.cli('stats', '--json').stdout))['auto'] == 2
                                    else None), 'both jobs recorded')
        self.assertEqual(stats['auto_paused'], 1)
        self.assertGreater(stats['auto_paused_seconds'], 0)

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_last_job_is_not_paused_and_pause_limit_enforces_cooldown(self):
        self.configure(pause_limit=1.1)
        self.daemon()
        a = self.hog('last')
        first = self.auto(a[0].pid)
        self.set_memory(32)
        time.sleep(.25)
        self.check_pause(first, False)
        b = self.hog('new')
        second = self.auto(b[0].pid)
        self.check_pause(second, True)
        self.check_pause(second, False)
        time.sleep(.25)
        self.check_pause(second, False)
        self.release(b[1])
        self.finish(b[0])
        self.done(a)

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_tcp_listener_and_lsp_may_be_capped_but_not_paused(self):
        self.daemon()
        queued, qbase = self.start_hold('queued-progress', est='16M', cap='64M')
        self.ready(qbase)
        tcp = self.hog('listener', mode='tcp')
        lsp = self.hog('lsp', executable=self.alias('rust-analyzer'))
        statuses = [self.auto(child.pid) for child, _ in (tcp, lsp)]
        self.set_memory(32)
        time.sleep(.4)
        for row in statuses:
            self.check_pause(row, False)
        self.done(tcp, lsp, (queued, qbase))

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_wayland_client_may_be_capped_but_not_paused(self):
        import socket
        # The pathname is deliberately short enough for sockaddr_un even when TMPDIR is set.
        endpoint = self.root / 'wayland-test'
        with socket.socket(socket.AF_UNIX) as display:
            display.bind(str(endpoint))
            display.listen()
            display.settimeout(4)
            self.daemon()
            queued, qbase = self.start_hold('queued-progress', est='16M', cap='64M')
            self.ready(qbase)
            client = self.hog('client', mode='window', args=(str(endpoint),))
            conn, _ = display.accept()
            with conn:
                row = self.auto(client[0].pid)
                self.set_memory(32)
                time.sleep(.4)
                self.check_pause(row, False)
                self.done(client, (queued, qbase))

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_killed_guard_adopts_frozen_job_and_resumes_it(self):
        a, b, _, second = self.two_hogs()
        self.set_memory(32)
        self.check_pause(second, True)
        self.guard_proc.kill()
        self.finish(self.guard_proc, -signal.SIGKILL)
        self.check_pause(second, True)
        self.assertFalse(self.status()['guard']['running'])
        self.set_memory(512)
        self.daemon()
        self.check_pause(second, False)
        self.done(a, b)

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_term_and_thaw_command_release_frozen_jobs(self):
        a, b, _, second = self.two_hogs()
        self.set_memory(32)
        self.check_pause(second, True)
        self.guard_proc.terminate()
        self.finish(self.guard_proc)
        self.check_pause(second, False)
        ticket = self.state / 'auto' / f"{second['id']}.json"
        self.assertIsNone(json.loads(ticket.read_text())['paused_at'])
        self.daemon()
        self.check_pause(second, True)
        self.guard_proc.kill()
        self.finish(self.guard_proc, -signal.SIGKILL)
        self.check_pause(second, True)
        self.thaw()
        self.check_pause(second, False)
        record = json.loads(ticket.read_text())
        self.assertIsNone(record['paused_at'])
        self.assertGreater(record['paused_seconds'], 0)
        self.done(a, b)

    def test_cancel_refuses_a_scope_with_an_agent_inside(self):
        self.daemon()
        agent = self.root / 'uncapped-agent'
        parent = self.hog('scope-parent', mode='inherit',
                          args=self.args(agent, 1, executable=self.alias('omp')))
        row = self.auto(parent[0].pid)
        self.guard_proc.kill()
        self.finish(self.guard_proc, -signal.SIGKILL)
        parent[1].with_suffix('.spawn').touch()
        self.ready(agent)
        pid = self.child_pid(agent)
        self.assertEqual(self.group(pid), self.scope(row))
        self.assertEqual(self.cli('cancel', row['id'], checked=False).returncode, 1)
        self.assertEqual(self.group(pid), self.scope(row))
        self.daemon()
        self.until(lambda: self.group(pid) == self.source, 'inherited agent returned to source')
        self.release(agent)
        self.done(parent)

    @unittest.skipUnless(shutil.which('ss'), 'Socket checks need ss')
    def test_cancel_thaws_before_stopping_a_paused_job(self):
        self.daemon()
        survivor = self.hog('survivor')
        self.auto(survivor[0].pid)
        target, base = self.hog('cancelled', mode='term')
        row = self.auto(target.pid)
        self.set_memory(32)
        self.check_pause(row, True)
        self.cli('cancel', row['id'])
        self.finish(target, 42)
        self.assertTrue(base.with_suffix('.term').exists())
        self.done(survivor)
