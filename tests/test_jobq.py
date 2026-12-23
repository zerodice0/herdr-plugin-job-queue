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
DEFAULT_RESERVE_MIB = 0 if HAS_TOML else 2048
CONFIG = 'host_reserve = "0M"\n'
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
ALLOCATE = """import os
if os.environ.get('QUEUE_TEST_ALLOCATE'):
    data = bytearray(300 * 1024 * 1024)
    for page in range(0, len(data), 4096):
        data[page] = 1
"""


class QueueSandbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="jobq-tests-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root / "work directory"
        self.cwd.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.toml"
        self.config.write_text(CONFIG, encoding="utf-8")
        self.meminfo = self.root / "meminfo"
        self.slice = f"jobqtest{os.getpid()}x{uuid.uuid4().hex[:8]}.slice"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("JOBQ_", "HERDR_"))}
        self.env.update(JOBQ_STATE_DIR=str(self.state), JOBQ_CONFIG=str(self.config),
                        JOBQ_MEMINFO=str(self.meminfo), JOBQ_SLICE=self.slice,
                        HERDR_PANE_ID="queue-test-pane")
        self.set_memory(256)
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
        pending.write_text(f"MemTotal: {total * 1024} kB\n"
                           f"MemAvailable: {(available + DEFAULT_RESERVE_MIB) * 1024} kB\n"
                           "SwapTotal: 0 kB\nSwapFree: 0 kB\n", encoding="ascii")
        pending.replace(self.meminfo)

    def cli(self, *args, env=None, input=None, checked=True):
        result = subprocess.run((*JOBQ, *args), cwd=self.cwd, env={**self.env, **(env or {})},
                                input=input, capture_output=True, text=True, timeout=8)
        if checked:
            self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result

    def start(self, label, *argv, est=None, cap=None, wait=None, auto=None, env=None):
        args = ["run", "--label", label]
        for flag, value in (("--est", est), ("--max", cap), ("--wait", wait), ("--auto", auto)):
            if value is not None:
                args.extend((flag, str(value)))
        child = subprocess.Popen((*JOBQ, *args, "--", *argv), cwd=self.cwd,
                                 env={**self.env, **(env or {})}, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 start_new_session=True)
        self.children.append(child)
        return child

    def start_hold(self, label, est="96M", cap=None, **kwargs):
        base = self.root / label
        child = self.start(label, PYTHON, "-c", HOLD, str(base), est=est, cap=cap or est, **kwargs)
        return child, base

    def status(self):
        return json.loads(self.cli("status", "--json").stdout)

    def until(self, condition, description, timeout=7):
        deadline = time.monotonic() + timeout
        while True:
            result = condition()
            if result:
                return result
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {description}")
            time.sleep(0.04)

    def job(self, section, label):
        return self.until(lambda: next((entry for entry in self.status()[section]
                                        if entry["label"] == label), None), f"{label} in {section}")

    def ready(self, base):
        self.until(base.with_suffix(".ready").exists, f"{base.name} to start")

    def started(self, base):
        return int(base.with_suffix(".ready").read_text().split()[0])

    def ended(self, base):
        return int(base.with_suffix(".end").read_text())

    def child_pid(self, base):
        return int(base.with_suffix(".ready").read_text().split()[1])

    def release(self, base):
        base.with_suffix(".go").touch()

    def finish(self, child, rc=0):
        out, err = child.communicate(timeout=8)
        if rc is not None:
            self.assertEqual(child.returncode, rc, (out, err))
        return out, err

    def stop_scopes(self):
        pass

    def child_gone(self, pid):
        def gone():
            try:
                return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
            except FileNotFoundError:
                return True
        self.until(gone, f"child {pid} to exit")


class QueueFallbackTests(QueueSandbox):
    def test_auto_outside_herdr_does_not_queue(self):
        self.set_memory(0)
        self.cli("pause")
        result = self.cli("run", "--auto", "cargo", "--wait", "1", "--",
                          PYTHON, "-c", "print('outside')")
        self.assertEqual(result.stdout.strip(), "outside")
        self.assertEqual(list(self.state.glob("jobs/*.json")), [])
        self.assertFalse((self.state / "recent.json").exists())

    def test_unwritable_state_directory_does_not_block_command(self):
        self.state.mkdir()
        if os.geteuid() == 0:
            obstruction = self.state / "not-a-directory"
            obstruction.touch()
            self.env["JOBQ_STATE_DIR"] = str(obstruction / "state")
        else:
            self.addCleanup(self.state.chmod, 0o700)
            self.state.chmod(0o500)
        result = self.cli("run", "--", PYTHON, "-c", "print('ran without state')")
        self.assertEqual(result.stdout.strip(), "ran without state")


class QueueScopeTests(QueueSandbox):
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

    def test_command_io_environment_cwd_and_exit_status(self):
        script = ("import json, os, sys; print(json.dumps([os.getcwd(), os.environ['QUEUE_VALUE'], "
                  "sys.argv[1:], sys.stdin.read()])); sys.exit(37)")
        result = self.cli("run", "--est", "64M", "--max", "128M", "--", PYTHON, "-c", script,
                          "two words", "", "*literal*", env={"QUEUE_VALUE": "env value"},
                          input="first line\nsecond line\n", checked=False)
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), [str(self.cwd), "env value",
                                                    ["two words", "", "*literal*"],
                                                    "first line\nsecond line\n"])
        result = self.cli("run", "--est", "64M", "--", PYTHON, "-c",
                          "import os, signal; os.kill(os.getpid(), signal.SIGUSR1)", checked=False)
        self.assertEqual(result.returncode, 128 + signal.SIGUSR1, result.stderr)

    def test_one_slot_serializes_and_status_describes_both_jobs(self):
        self.set_memory(152)
        first, a = self.start_hold("first", "120M", "140M")
        self.ready(a)
        second, b = self.start_hold("second", "120M")
        running = self.job("running", "first")
        waiting = self.job("waiting", "second")
        self.assertEqual((running["pid"], waiting["pid"]), (first.pid, second.pid))
        self.assertEqual((running["est"], running["max"]), (120 * MIB, 140 * MIB))
        self.assertGreater(running["current"], 0)
        self.assertIn(str(a), running["command"])
        self.assertEqual(running["cwd"], str(self.cwd))
        self.assertEqual(waiting["pane"], self.env["HERDR_PANE_ID"])
        self.assertEqual(waiting["position"], 1)
        self.assertTrue(waiting["reason"])
        self.assertFalse(b.with_suffix(".ready").exists())
        self.release(a)
        self.finish(first)
        self.ready(b)
        self.assertLessEqual(self.ended(a), self.started(b))
        self.release(b)
        self.finish(second)

    def test_two_small_jobs_overlap_when_there_is_room(self):
        self.set_memory(128)
        first, a = self.start_hold("small-a", "48M")
        second, b = self.start_hold("small-b", "48M")
        self.ready(a)
        self.ready(b)
        self.assertEqual({j["label"] for j in self.status()["running"]}, {"small-a", "small-b"})
        for child, base in ((first, a), (second, b)):
            self.release(base)
            self.finish(child)
        self.assertLess(max(self.started(a), self.started(b)), min(self.ended(a), self.ended(b)))

    def test_fifo_blocks_normal_but_allows_small_job_to_pass(self):
        self.set_memory(900)
        big, a = self.start_hold("big", "1400M")
        self.job("waiting", "big")
        normal, b = self.start_hold("normal", "600M")
        self.assertEqual(self.job("waiting", "normal")["position"], 2)
        small, c = self.start_hold("small", "16M", "64M")
        self.ready(c)
        self.release(c)
        self.finish(small)
        self.assertFalse(a.with_suffix(".ready").exists())
        self.assertFalse(b.with_suffix(".ready").exists())
        self.set_memory(1600)
        self.ready(a)
        self.assertFalse(b.with_suffix(".ready").exists())
        self.release(a)
        self.finish(big)
        self.ready(b)
        self.assertLessEqual(self.ended(c), self.started(a))
        self.assertLessEqual(self.ended(a), self.started(b))
        self.release(b)
        self.finish(normal)

    def test_raising_available_memory_releases_waiter(self):
        self.set_memory(32)
        child, base = self.start_hold("needs-memory", "128M")
        self.job("waiting", "needs-memory")
        self.assertEqual(self.status()["memory"]["available"], (32 + DEFAULT_RESERVE_MIB) * MIB)
        self.assertFalse(base.with_suffix(".ready").exists())
        self.set_memory(180)
        self.ready(base)
        self.release(base)
        self.finish(child)

    def test_wait_timeout_does_not_run_command(self):
        self.set_memory(32)
        start = time.monotonic()
        child, base = self.start_hold("times-out", "128M", wait=3)
        _, err = self.finish(child, 75)
        self.assertGreaterEqual(time.monotonic() - start, 2.75)
        self.assertTrue(err.strip())
        self.assertFalse(base.with_suffix(".ready").exists())
        self.assertEqual(self.status()["waiting"], [])

    def test_statistics_tell_waits_timeouts_and_kills_apart(self):
        self.set_memory(152)
        first, a = self.start_hold("first", "120M")
        self.ready(a)
        late, _ = self.start_hold("late", "120M", wait=1)
        self.finish(late, 75)
        waiter, b = self.start_hold("waiter", "120M")
        dropped, _ = self.start_hold("dropped", "120M")
        dead, _ = self.start_hold("dead", "120M")
        for label in ("waiter", "dropped", "dead"):
            self.job("waiting", label)
        self.cli("cancel", self.job("waiting", "dropped")["id"])
        self.finish(dropped, 130)
        dead.kill()
        self.finish(dead, -signal.SIGKILL)
        time.sleep(1.1)
        self.release(a)
        self.finish(first)
        self.ready(b)
        self.release(b)
        self.finish(waiter)
        with (self.state / "log.jsonl").open("a") as log:
            log.write("{broken\n")
        data = json.loads(self.cli("stats", "--json").stdout)
        self.assertEqual({k: data[k] for k in ("jobs", "done", "timeout", "cancelled", "killed", "waited")},
                         {"jobs": 5, "done": 2, "timeout": 1, "cancelled": 1, "killed": 1, "waited": 3})
        self.assertGreaterEqual(data["wait_max"], 1)
        self.assertEqual(data["estimates"]["given"]["jobs"], 1)
        self.assertEqual(self.cli("stats", "--days", "0").stdout.count("\n"), 1)

    def test_blender_scripts_do_not_share_an_estimate(self):
        blender = self.root / "blender"
        blender.write_text("#!/bin/sh\nsleep 1.2\n")
        blender.chmod(0o755)
        self.set_memory(4096, total=8192)
        options = ("-b", "--python-exit-code", "1", "-P")
        self.cli("run", "--", str(blender), *options, "build.py")
        self.cli("pause")
        sources = {}
        for script in ("build.py", "verify.py"):
            child = self.start(script, str(blender), *options, script)
            ticket = self.state / "jobs" / (self.job("waiting", script)["id"] + ".json")
            sources[script] = json.loads(ticket.read_text())["est_from"]
            self.cli("cancel", ticket.stem)
            self.finish(child, 130)
        self.assertEqual(sources, {"build.py": "history", "verify.py": "default"})

    def test_cancel_waiting_and_running_jobs(self):
        self.set_memory(152)
        runner, a = self.start_hold("running", "120M")
        self.ready(a)
        waiter, b = self.start_hold("waiting", "120M")
        self.cli("cancel", self.job("waiting", "waiting")["id"])
        self.finish(waiter, 130)
        self.assertFalse(b.with_suffix(".ready").exists())
        self.cli("cancel", self.job("running", "running")["id"])
        self.finish(runner, None)
        self.child_gone(self.child_pid(a))
        self.assertFalse(a.with_suffix(".end").exists())
        self.assertEqual(self.status()["running"], [])

    def test_command_with_unprintable_arguments_still_gets_its_cap(self):
        result = self.cli("run", "--est", "64M", "--", "sh", "-c",
                          b"cat /proc/self/cgroup # \xff\x1b[31m\n# \x7f")
        self.assertIn(self.slice, result.stdout)
        self.assertEqual(result.stderr, "")

    def test_settled_job_releases_memory_it_never_used(self):
        self.set_memory(900)
        first, a = self.start_hold("dev-server", "600M")
        self.ready(a)
        second, b = self.start_hold("build", "600M")
        self.job("waiting", "build")
        ticket = self.state / "jobs" / (self.job("running", "dev-server")["id"] + ".json")
        data = json.loads(ticket.read_text())
        data["started"] -= 3600
        aged = ticket.with_suffix(".aged")
        aged.write_text(json.dumps(data))
        aged.replace(ticket)
        self.ready(b)
        self.release(a)
        self.release(b)
        self.finish(first)
        self.finish(second)

    def test_pause_promote_and_resume(self):
        self.set_memory(900)
        self.cli("pause")
        first, a = self.start_hold("original-head", "600M")
        self.assertEqual(self.job("waiting", "original-head")["position"], 1)
        second, b = self.start_hold("promoted", "600M")
        entry = self.job("waiting", "promoted")
        self.assertEqual(entry["position"], 2)
        self.assertTrue(self.status()["paused"])
        self.cli("promote", entry["id"])
        self.assertEqual(self.job("waiting", "promoted")["position"], 1)
        self.assertEqual(self.status()["running"], [])
        self.cli("resume")
        self.ready(b)
        self.assertFalse(a.with_suffix(".ready").exists())
        self.assertFalse(self.status()["paused"])
        self.release(b)
        self.finish(second)
        self.ready(a)
        self.assertLessEqual(self.ended(b), self.started(a))
        self.release(a)
        self.finish(first)

    def test_sigkill_of_head_waiter_unblocks_normal_follower(self):
        self.set_memory(900)
        first, a = self.start_hold("dead-head", "1400M")
        self.job("waiting", "dead-head")
        second, b = self.start_hold("follower", "600M")
        self.job("waiting", "follower")
        first.kill()
        self.finish(first, -signal.SIGKILL)
        self.ready(b)
        self.assertFalse(a.with_suffix(".ready").exists())
        self.release(b)
        self.finish(second)

    def test_sigkill_of_runner_releases_slot_and_cleans_up_child(self):
        self.set_memory(152)
        first, a = self.start_hold("dead-runner", "120M")
        self.ready(a)
        second, b = self.start_hold("successor", "120M")
        self.job("waiting", "successor")
        first.kill()
        self.child_gone(self.child_pid(a))
        self.finish(first, -signal.SIGKILL)
        self.ready(b)
        self.release(b)
        self.finish(second)

    def test_sigterm_runner_reaches_child_and_returns_its_exit_code(self):
        base = self.root / "handles-term"
        child = self.start("handles-term", PYTHON, "-c", SIGNAL_HANDLER, str(base), est="64M")
        self.ready(base)
        child.terminate()
        self.finish(child, 42)
        self.assertEqual(int(base.with_suffix(".signal").read_text()), signal.SIGTERM)

    def test_nested_run_does_not_wait_for_another_slot(self):
        base = self.root / "outer"
        outer = self.start("outer", PYTHON, "-c", NESTED, str(base), *JOBQ, est="128M")
        self.ready(base)
        self.set_memory(0)
        outsider, other = self.start_hold("outsider", "64M")
        self.job("waiting", "outsider")
        self.release(base)
        self.finish(outer)
        self.assertFalse(other.with_suffix(".ready").exists())
        self.set_memory(256)
        self.ready(other)
        self.release(other)
        self.finish(outsider)

    def test_oom_cap_is_reported_and_increases_next_estimate(self):
        self.set_memory(2048)
        self.config.write_text(CONFIG + '[tools.python3]\nest = "50M"\nmax = "512M"\n', encoding="utf-8")
        argv = (PYTHON, "-c", ALLOCATE)
        self.cli("pause")
        untrained = self.start("untrained", *argv)
        entry = self.job("waiting", "untrained")
        self.cli("cancel", entry["id"])
        self.finish(untrained, 130)
        self.cli("resume")
        first = self.start("oom-test", *argv, est="50M", cap="100M", env={"QUEUE_TEST_ALLOCATE": "1"})
        _, err = self.finish(first, 137)
        self.assertRegex(err, r"(?i)100\s*m|상한|한도|limit|cap")
        recent = self.status()["recent"][0]
        self.assertEqual(recent["label"], "oom-test")
        self.assertEqual(recent["rc"], 137)
        self.assertIs(recent["oom"], True)
        self.cli("pause")
        second = self.start("same-command", *argv)
        learned = self.job("waiting", "same-command")["est"]
        self.assertGreater(learned, 50 * MIB)
        if HAS_TOML:
            self.assertGreater(learned, entry["est"])
        else:
            self.assertNotEqual(learned, entry["est"])
        self.cli("resume")
        self.finish(second)

    @unittest.skipUnless(HAS_TOML, "Reading the config needs tomllib")
    def test_slice_name_comes_from_the_config(self):
        self.config.write_text(f'{CONFIG}slice = "{self.slice}"\n', encoding="utf-8")
        del self.env["JOBQ_SLICE"]
        result = self.cli("run", "--est", "64M", "--", "cat", "/proc/self/cgroup")
        self.assertIn(f"/{self.slice}/jobq-", result.stdout)

    def test_auto_inside_herdr_queues(self):
        self.cli("pause")
        child, base = self.start_hold("captured", auto="cargo", env={"HERDR_ENV": "1"})
        self.job("waiting", "captured")
        self.assertFalse(base.with_suffix(".ready").exists())
        self.cli("resume")
        self.ready(base)
        self.release(base)
        self.finish(child)

    def test_corrupt_ticket_history_and_config_do_not_block_command(self):
        seed, first = self.start_hold("history-seed")
        self.ready(first)
        self.until(lambda: self.job("running", "history-seed")["elapsed"] >= 1.1,
                   "history seed to be recorded on exit")
        self.release(first)
        self.finish(seed)
        self.set_memory(32)
        child, base = self.start_hold("damaged-ticket", "128M")
        entry = self.job("waiting", "damaged-ticket")
        child.kill()
        self.finish(child, -signal.SIGKILL)
        ticket = self.state / "jobs" / f"{entry['id']}.json"
        history = self.state / "history.json"
        for path in (ticket, history):
            self.assertTrue(path.is_file(), str(path))
            path.write_text("{invalid JSON", encoding="utf-8")
        self.set_memory(12 * 1024, total=16 * 1024)
        argv = ("run", "--est", "64M", "--", PYTHON, "-c", "print('ran after corruption')")
        self.assertEqual(self.cli(*argv).stdout.strip(), "ran after corruption")
        self.assertFalse(base.with_suffix(".ready").exists())
        self.config.write_text("[invalid TOML\n", encoding="utf-8")
        self.assertEqual(self.cli(*argv).stdout.strip(), "ran after corruption")

    def test_ten_concurrent_jobs_use_at_most_two_slots(self):
        self.set_memory(196)
        jobs = [self.start_hold(f"job-{n}") for n in range(10)]
        pending = {base for _, base in jobs}

        def started():
            return {base for base in pending if base.with_suffix(".ready").exists()}

        def registered():
            state = self.status()
            return len(state["waiting"]) + len(state["running"]) == len(jobs)

        self.until(lambda: len(started()) >= 2, "two jobs to start")
        self.until(registered, "all ten jobs to register")
        self.assertEqual(len(started()), 2)
        while pending:
            batch = self.until(started, "next jobs to start")
            for base in batch:
                self.release(base)
            pending.difference_update(batch)
        for child, _ in jobs:
            self.finish(child)
        events = sorted(event for _, base in jobs
                        for event in ((self.started(base), 1), (self.ended(base), -1)))
        active = peak = 0
        for _, delta in events:
            active += delta
            peak = max(peak, active)
        self.assertEqual(peak, 2)
