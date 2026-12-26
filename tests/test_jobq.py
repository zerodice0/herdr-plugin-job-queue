from importlib.util import find_spec
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest
import uuid


REPO = Path(__file__).resolve().parents[1]
PYTHON = "/usr/bin/python3"
JOBQ = (PYTHON, str(REPO / "jobq.py"))
MIB = 1024 * 1024
HAS_TOML = find_spec("tomllib") is not None
HOLD = """import os, pathlib, sys, time
base = pathlib.Path(sys.argv[1])
ready = base.with_suffix('.ready')
marker = base.with_suffix('.tmp')
marker.write_text(f'{time.monotonic_ns()} {os.getpid()}')
marker.replace(ready)
while not base.with_suffix('.go').exists():
    time.sleep(0.02)
base.with_suffix('.end').write_text(str(time.monotonic_ns()))
"""
SIGNAL_HANDLER = """import pathlib, signal, sys
base = pathlib.Path(sys.argv[1])
def stop(signum, frame):
    base.with_suffix('.signal').write_text(str(signum))
    sys.exit(42)
signal.signal(signal.SIGTERM, stop)
base.with_suffix('.ready').touch()
while True:
    signal.pause()
"""
NESTED = """import pathlib, subprocess, sys, time
base = pathlib.Path(sys.argv[1])
base.with_suffix('.ready').touch()
while not base.with_suffix('.go').exists():
    time.sleep(0.02)
sys.exit(subprocess.run([*sys.argv[2:], 'run', '--', '/usr/bin/true'], timeout=6).returncode)
"""
ALLOCATE = """import signal, sys
data = bytearray(int(sys.argv[1]) << 20)
data[::4096] = bytes([1]) * (len(data) // 4096)
print('ready', flush=True)
signal.pause()
"""


class Sandbox(unittest.TestCase):
    """Private state, configuration, meminfo and slice: a host with 4G and 3G available."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="jobq-tests-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root / "work directory"
        self.cwd.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.toml"
        self.meminfo = self.root / "meminfo"
        self.slice = f"jobqtest{os.getpid()}x{uuid.uuid4().hex[:8]}.slice"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("JOBQ_", "HERDR_"))}
        self.env.update(JOBQ_STATE_DIR=str(self.state), JOBQ_CONFIG=str(self.config),
                        JOBQ_MEMINFO=str(self.meminfo), JOBQ_SLICE=self.slice)
        self.set_memory(3072)
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        try:
            self.stop_scopes()
        finally:
            for child in self.children:
                child.communicate(timeout=4)

    def set_memory(self, available, total=4096):
        pending = self.meminfo.with_suffix(".new")
        pending.write_text(f"MemTotal: {total * 1024} kB\nMemAvailable: {available * 1024} kB\n", encoding="ascii")
        pending.replace(self.meminfo)

    def cli(self, *args, env=None, input=None, checked=True):
        result = subprocess.run((*JOBQ, *args), cwd=self.cwd, env={**self.env, **(env or {})},
                                input=input, capture_output=True, text=True, timeout=8)
        if checked:
            self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result

    def start(self, *args, **env):
        child = subprocess.Popen((*JOBQ, "run", *args), cwd=self.cwd, env={**self.env, **env},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, start_new_session=True)
        self.children.append(child)
        return child

    def start_hold(self, name, *options, **env):
        base = self.root / name
        return self.start(*options, "--", PYTHON, "-c", HOLD, str(base), **env), base

    def until(self, condition, description, timeout=7):
        deadline = time.monotonic() + timeout
        while True:
            result = condition()
            if result:
                return result
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {description}")
            time.sleep(0.04)

    def ready(self, base):
        self.until(base.with_suffix(".ready").exists, f"{base.name} to start")

    def child_pid(self, base):
        return int(base.with_suffix(".ready").read_text().split()[1])

    def release(self, base):
        base.with_suffix(".go").touch()

    def finish(self, child, rc=0):
        out, err = child.communicate(timeout=8)
        self.assertEqual(child.returncode, rc, (out, err))
        return out, err

    def stop_scopes(self):
        pass


class FallbackTests(Sandbox):
    def test_auto_outside_herdr_runs_directly(self):
        self.set_memory(0)
        result = self.cli("run", "--auto", "cargo", "--wait", "0", "--", "cat", "/proc/self/cgroup")
        self.assertNotIn(self.slice, result.stdout)

    def test_a_broken_queue_still_runs_the_command(self):
        no_bus = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent", "XDG_RUNTIME_DIR": "/nonexistent"}
        result = self.cli("run", "--", "echo", "ran without a scope", env=no_bus)
        self.assertEqual(result.stdout, "ran without a scope\n")
        self.assertIn("메모리 상한을 적용하지 못해", result.stderr)
        self.meminfo.write_text("garbage\n")
        self.assertEqual(self.cli("run", "--", "echo", "ran").stdout, "ran\n")
        self.set_memory(3072)
        self.assertEqual(self.cli("run", "--max", "lots", "--", "echo", "ran").stdout, "ran\n")

    @unittest.skipUnless(HAS_TOML, "Reading the config needs tomllib")
    def test_a_broken_config_still_runs_the_command(self):
        self.config.write_text("[invalid TOML\n")
        self.assertEqual(self.cli("run", "--", "echo", "ran").stdout, "ran\n")


class ScopeTests(Sandbox):
    @classmethod
    def setUpClass(cls):
        try:
            result = subprocess.run(("systemctl", "--user", "is-system-running"),
                                    capture_output=True, text=True, timeout=4)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise unittest.SkipTest(f"User systemd manager unavailable: {error}") from error
        if result.stdout.strip() not in {"running", "degraded"}:
            raise unittest.SkipTest("User systemd manager unavailable")

    def stop_scopes(self):
        args = ("systemctl", "--user")
        result = subprocess.run((*args, "show", "--property=ControlGroup", "--value", self.slice),
                                capture_output=True, text=True, timeout=4)
        group = result.stdout.strip()
        if result.returncode != 0 or not group.startswith("/") or Path(group).name != self.slice:
            return
        scopes = [p.name for p in (Path("/sys/fs/cgroup") / group.lstrip("/")).glob("jobq-*.scope")]
        if scopes:
            subprocess.run((*args, "stop", *scopes), capture_output=True, timeout=4, check=True)
        subprocess.run((*args, "stop", self.slice), capture_output=True, timeout=4)

    def limit_slice(self, value):
        self.addCleanup(subprocess.run, ("systemctl", "--user", "revert", self.slice), capture_output=True, timeout=4)
        subprocess.run(("systemctl", "--user", "set-property", "--runtime", self.slice, f"MemoryMax={value}"),
                       check=True, capture_output=True, timeout=4)

    def test_command_io_environment_cwd_and_exit_status(self):
        script = ("import json, os, sys; print(json.dumps([os.getcwd(), os.environ['QUEUE_VALUE'], "
                  "sys.argv[1:], sys.stdin.read()])); sys.exit(37)")
        result = self.cli("run", "--", PYTHON, "-c", script, "two words", "", "*literal*",
                          env={"QUEUE_VALUE": "env value"}, input="first line\nsecond line\n", checked=False)
        self.assertEqual((result.returncode, result.stderr), (37, ""))
        self.assertEqual(json.loads(result.stdout), [str(self.cwd), "env value", ["two words", "", "*literal*"],
                                                    "first line\nsecond line\n"])
        result = self.cli("run", "--", PYTHON, "-c",
                          "import os, signal; os.kill(os.getpid(), signal.SIGUSR1)", checked=False)
        self.assertEqual(result.returncode, 128 + signal.SIGUSR1, result.stderr)
        self.assertEqual(self.cli("run", "--", "/nonexistent/tool", checked=False).returncode, 127)

    def test_cap_comes_from_option_environment_config_or_tool(self):
        show = ("sh", "-c", "cat /sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/memory.max")
        if HAS_TOML:
            self.config.write_text('[tools.zig]\nmax = "300M"\n')
        cases = [((), {}, 6144), (("--auto", "cargo"), {}, 8192), ((), {"JOBQ_MAX": "200M"}, 200),
                 (("--max", "100M"), {"JOBQ_MAX": "200M"}, 100),
                 # Open sessions still pass an estimate; it must neither fail nor change the cap.
                 (("--est", "3G"), {"JOBQ_EST": "5G"}, 6144)]
        if HAS_TOML:
            cases.append((("--auto", "zig"), {}, 300))
        for options, env, expected in cases:
            with self.subTest(options=options, env=env):
                result = self.cli("run", *options, "--", *show, env={"HERDR_ENV": "1", **env})
                self.assertEqual((int(result.stdout), result.stderr), (expected * MIB, ""))

    def test_low_memory_delays_the_start(self):
        self.set_memory(1000)
        child, base = self.start_hold("waits")
        time.sleep(1.5)
        self.assertFalse(base.with_suffix(".ready").exists())
        self.set_memory(1100)
        self.ready(base)
        self.release(base)
        self.finish(child)

    def test_wait_timeout_does_not_run_the_command(self):
        self.set_memory(100)
        for options, env in ((("--wait", "1"), {}), ((), {"JOBQ_WAIT": "1"}), (("--wait", "0"), {})):
            with self.subTest(options=options, env=env):
                child, base = self.start_hold("times-out", *options, **env)
                _, err = self.finish(child, 75)
                self.assertIn("실행하지 않았습니다", err)
                self.assertFalse(base.with_suffix(".ready").exists())

    def test_interrupt_while_waiting_does_not_run_the_command(self):
        self.set_memory(100)
        child, base = self.start_hold("interrupted")
        self.assertIn("기다립니다", child.stderr.readline())
        child.send_signal(signal.SIGINT)
        self.finish(child, 130)
        self.assertFalse(base.with_suffix(".ready").exists())

    def test_a_full_slice_delays_the_start(self):
        self.limit_slice("200M")
        hog = self.start("--", PYTHON, "-c", ALLOCATE, "170")
        self.assertEqual(hog.stdout.readline(), "ready\n")
        child, base = self.start_hold("behind")
        time.sleep(1.5)
        self.assertFalse(base.with_suffix(".ready").exists())
        self.assertIn("새 작업: 대기", self.cli("status").stdout)
        hog.terminate()
        self.finish(hog, 128 + signal.SIGTERM)
        self.ready(base)
        self.release(base)
        self.finish(child)

    def test_status_lists_running_jobs(self):
        self.assertIn("실행 중인 작업이 없습니다", self.cli("status").stdout)
        child, base = self.start_hold("listed", "--max", "100M")
        self.ready(base)
        output = self.cli("status").stdout
        self.assertRegex(output, r"M / 100M\tpython3 -c import os")
        self.assertIn("새 작업: 바로 시작", output)
        self.release(base)
        self.finish(child)

    def test_command_with_unprintable_arguments_still_gets_its_cap(self):
        result = self.cli("run", "--", "sh", "-c", b"cat /proc/self/cgroup # \xff\x1b[31m\n# \x7f")
        self.assertIn(self.slice, result.stdout)
        self.assertEqual(result.stderr, "")

    def test_sigkill_of_runner_stops_the_command(self):
        child, base = self.start_hold("orphan")
        self.ready(base)
        pid = self.child_pid(base)
        child.kill()
        self.finish(child, -signal.SIGKILL)
        self.until(lambda: not Path(f"/proc/{pid}").exists(), "the command to stop")

    def test_sigterm_reaches_the_command_and_returns_its_exit_code(self):
        base = self.root / "handles-term"
        child = self.start("--", PYTHON, "-c", SIGNAL_HANDLER, str(base))
        self.ready(base)
        child.terminate()
        self.finish(child, 42)
        self.assertEqual(int(base.with_suffix(".signal").read_text()), signal.SIGTERM)

    def test_ctrl_c_interrupts_the_command(self):
        child, base = self.start_hold("ctrl-c")
        self.ready(base)
        os.killpg(child.pid, signal.SIGINT)
        self.finish(child, 128 + signal.SIGINT)

    def test_nested_run_does_not_wait(self):
        base = self.root / "outer"
        outer = self.start("--", PYTHON, "-c", NESTED, str(base), *JOBQ)
        self.ready(base)
        self.set_memory(0)
        self.release(base)
        self.finish(outer)

    def test_a_job_over_its_cap_is_killed_alone_and_explained(self):
        sibling, base = self.start_hold("sibling")
        self.ready(base)
        hog = self.start("--max", "100M", "--", PYTHON, "-c", ALLOCATE, "400")
        _, err = self.finish(hog, 128 + signal.SIGKILL)
        self.assertIn("메모리 상한(100M)을 초과", err)
        output = self.cli("status").stdout
        self.assertRegex(output, r"최근 상한 초과:\n.*\tpython3 -c .*\t100M\t.*work directory")
        self.release(base)
        self.finish(sibling)

    @unittest.skipUnless(HAS_TOML, "Reading the config needs tomllib")
    def test_slice_and_threshold_come_from_the_config(self):
        self.config.write_text(f'slice = "{self.slice}"\nmin_available = "50M"\n')
        del self.env["JOBQ_SLICE"]
        self.set_memory(60)
        result = self.cli("run", "--wait", "0", "--", "cat", "/proc/self/cgroup")
        self.assertIn(f"/{self.slice}/jobq-", result.stdout)
