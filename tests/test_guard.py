import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import time
import unittest

import guard
import jobq
import test_jobq
from test_jobq import HAS_TOML, MIB, PYTHON, REPO

GUARD = (PYTHON, str(REPO / 'guard.py'))
CGROUP = Path('/sys/fs/cgroup')
SYSTEMCTL = ('systemctl', '--user')
WORKER = r'''import os, pathlib, subprocess, sys, time
stem = pathlib.Path(sys.argv[1])
size = int(sys.argv[2])
mode = sys.argv[3]
blocks = [bytearray(size << 20)]
blocks[0][::4096] = bytes([1]) * (len(blocks[0]) // 4096)
child = None
if mode == 'spawn':
    child = subprocess.Popen(sys.argv[4:])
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
            settings = guard.Settings.read({'enroll': '40M', 'interval': 0, 'agents': 'x',
                                           'caps': {'gopls': '2G'}})
        self.assertEqual((settings.enroll, settings.interval, settings.agents), (40 * MIB, .5, set()))
        self.assertEqual(settings.caps, {'gopls': 2048 * MIB, 'rust-analyzer': 8192 * MIB})
        self.assertEqual(len(errors.getvalue().splitlines()), 2)


@unittest.skipUnless(HAS_TOML, 'Isolated guard limits need tomllib')
class GuardScopeTests(test_jobq.Sandbox):
    @classmethod
    def setUpClass(cls):
        test_jobq.ScopeTests.setUpClass()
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
        self.worker = self.root / 'worker.py'
        self.worker.write_text(WORKER)
        self.config.write_text('[guard]\nenroll = "32M"\nmax = "64M"\ninterval = 0.10\n'
                               'caps = { rust-analyzer = "96M" }\n')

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
        test_jobq.ScopeTests.stop_scopes(self)
        self.assertFalse(self.destination.exists(), f'Leftover test slice: {self.destination}')

    def tearDown(self):
        try:
            if self.guard_proc is not None and self.guard_proc.poll() is None:
                self.guard_proc.terminate()
                self.finish(self.guard_proc)
        finally:
            super().tearDown()

    def daemon(self):
        child = subprocess.Popen(GUARD, env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.children.append(child)
        self.guard_proc = child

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
        """Wait until the guard has moved the process, and return its scope."""
        def scope():
            group = self.group(pid)
            return group if group is not None and guard.AUTO_SCOPE.fullmatch(group.name) else None
        path = self.until(scope, f'{pid} to enter an auto scope')
        self.assertEqual(path.parent, self.destination)
        return path

    def cap(self, path):
        return int((path / 'memory.max').read_text())

    def done(self, *pairs):
        for _, base in pairs:
            self.release(base)
        for child, _ in pairs:
            self.finish(child)

    def alias(self, name):
        path = self.root / name
        shutil.copyfile(PYTHON, path)
        path.chmod(0o755)
        return path

    def test_single_hog_moves_and_finishes(self):
        self.daemon()
        child, base = self.hog('single')
        scope = self.auto(child.pid)
        self.assertEqual(self.cap(scope), 64 * MIB)
        self.assertEqual((scope / 'memory.swap.max').read_text().strip(), str(32 * MIB))
        self.assertRegex(self.cli('status').stdout, r' / 64M\t\[자동\] python3 worker\.py')
        self.done((child, base))
        self.until(lambda: not scope.exists(), 'the scope to disappear')
        self.assertFalse((self.state / 'oom.log').exists())

    def test_language_server_gets_its_own_cap(self):
        self.daemon()
        lsp = self.hog('lsp', executable=self.alias('rust-analyzer'))
        self.assertEqual(self.cap(self.auto(lsp[0].pid)), 96 * MIB)
        self.done(lsp)

    def test_oom_hog_dies_alone_and_is_recorded(self):
        self.daemon()
        sibling = self.hog('sibling')
        sibling_scope = self.auto(sibling[0].pid)
        hog, base = self.hog('oom', mode='oom')
        scope = self.auto(hog.pid)
        base.with_suffix('.warm').touch()
        self.until(base.with_suffix('.warmed').exists, 'post-move memory allocation')
        self.until(lambda: jobq.cgroup_used(scope) >= 16 * MIB, 'memory charged to the scope')
        time.sleep(.3)  # let the guard sample it as well
        base.with_suffix('.burn').touch()
        self.finish(hog, -signal.SIGKILL)
        record = self.until(lambda: (self.state / 'oom.log').exists() and (self.state / 'oom.log').read_text(),
                            'recorded OOM')
        self.assertRegex(record, r'^[^\t]+\t\[자동\] python3 worker\.py\t64M\t.*work directory\n$')
        self.assertEqual(self.group(sibling[0].pid), sibling_scope)
        self.done(sibling)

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
        self.auto(pid)
        self.assertEqual(self.group(agent[0].pid), self.source)
        self.release(child_base)
        self.done(agent)

    def test_interactive_shell_stays_in_source(self):
        self.daemon()
        base = self.root / 'shell-child'
        shell = self.raw('/usr/bin/bash', '-s', stdin=subprocess.PIPE)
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
        scope = self.auto(parent[0].pid)
        parent[1].with_suffix('.spawn').touch()
        self.ready(agent)
        self.ready(descendant)
        for base in (agent, descendant):
            self.until(lambda: self.group(self.child_pid(base)) == self.source, f'{base.name} evacuated')
        self.assertEqual(self.group(parent[0].pid), scope)
        self.release(descendant)
        self.release(agent)
        self.done(parent)

    def test_many_small_children_move_as_a_tree(self):
        self.daemon()
        base = self.root / 'pool'
        parent = self.raw(PYTHON, '-c', TREE, str(base), str(self.worker))
        self.ready(base)
        scope = self.auto(parent.pid)
        for n in range(3):
            worker = self.root / f'pool{n}'
            self.ready(worker)
            self.until(lambda: self.group(self.child_pid(worker)) == scope, 'pool member migration')
            self.release(worker)
        self.finish(parent)

    def test_restarted_guard_returns_an_agent_to_the_source(self):
        self.daemon()
        agent = self.root / 'uncapped-agent'
        parent = self.hog('scope-parent', mode='inherit',
                          args=self.args(agent, 1, executable=self.alias('omp')))
        scope = self.auto(parent[0].pid)
        self.guard_proc.kill()
        self.finish(self.guard_proc, -signal.SIGKILL)
        parent[1].with_suffix('.spawn').touch()
        self.ready(agent)
        pid = self.child_pid(agent)
        self.assertEqual(self.group(pid), scope)
        self.daemon()
        self.until(lambda: self.group(pid) == self.source, 'inherited agent returned to source')
        self.release(agent)
        self.done(parent)


if __name__ == '__main__':
    unittest.main()
