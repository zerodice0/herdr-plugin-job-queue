import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
PYTHON = "/usr/bin/python3"
TOOL = f"""#!{PYTHON}
import json, os, sys
print(json.dumps({{"tool": os.path.basename(sys.argv[0]), "args": sys.argv[1:]}}))
"""
FAKE_JOBQ = """import json, os, sys
print(json.dumps({"jobq": sys.argv[1:]}), flush=True)
argv = sys.argv[sys.argv.index("--") + 1:]
os.execv(argv[0], argv)
"""
SYSTEMCTL = f"""#!{PYTHON}
import json, os, sys
with open(os.environ["JOBQ_TEST_SYSTEMCTL"], "a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
"""
GUARD_UNIT = "herdr-job-queue-guard.service"


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="jobq-install-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bin = self.home / "bin"
        self.lib = self.home / "lib"
        self.later = self.home / "later"
        self.helpers = self.home / "helpers"
        for directory in (self.bin, self.later, self.helpers):
            directory.mkdir()
        for name in ("awk", "basename", "bash", "cat", "cut", "dirname", "env",
                     "grep", "python3", "readlink", "realpath", "sed", "sh", "stat", "tr"):
            path = shutil.which(name, path=os.defpath)
            if path:
                (self.helpers / name).symlink_to(path)

        self.make_tool(self.later / "cargo-real", 0o755)
        (self.later / "cargo").symlink_to("cargo-real")
        self.make_tool(self.bin / "bun", 0o751)
        self.make_tool(self.later / "zig-real", 0o755)
        (self.bin / "zig").symlink_to("../later/zig-real")
        self.make_tool(self.later / "npm", 0o755)

        self.systemctl_log = self.home / "systemctl.log"
        fake = self.helpers / "systemctl"
        fake.write_text(SYSTEMCTL)
        fake.chmod(0o755)
        self.unit = self.home / "config/systemd/user" / GUARD_UNIT

        self.env = {k: v for k, v in os.environ.items() if not k.startswith("JOBQ_")}
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"),
                        XDG_STATE_HOME=str(self.home / "state"), JOBQ_BIN_DIR=str(self.bin),
                        JOBQ_LIB_DIR=str(self.lib), JOBQ_TEST_SYSTEMCTL=str(self.systemctl_log), PATH=os.pathsep.join(
                            map(str, (self.bin, self.later, self.helpers))))

    def make_tool(self, path, mode):
        path.write_text(TOOL, encoding="utf-8")
        path.chmod(mode)

    def files(self):
        snapshot = {}
        for path in self.home.rglob("*"):
            mode = stat.S_IMODE(path.lstat().st_mode)
            if path.is_symlink():
                item = ("symlink", os.readlink(path))
            elif path.is_dir():
                item = ("directory", mode)
            else:
                item = ("file", mode, path.read_bytes())
            snapshot[path.relative_to(self.home)] = item
        return snapshot

    def command(self, *argv, **overrides):
        result = subprocess.run(argv, cwd=self.home, env={**self.env, **overrides},
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, (argv, result.stdout, result.stderr))
        return result

    def install(self, *args):
        return self.command(PYTHON, str(REPO / "install.py"), *args)

    def assert_tool(self, tool, args, queued, **env):
        result = self.command(tool, *args, **env)
        output = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(output), 2 if queued else 1, result.stdout)
        if queued:
            argv = output[0]["jobq"]
            self.assertEqual(argv[0], "run")
            self.assertEqual(argv[argv.index("--auto") + 1], tool)
            self.assertEqual(argv[argv.index("--") + 2:], list(args))
        self.assertEqual(output[-1]["args"], list(args))
        if tool == "cargo":
            self.assertEqual(output[-1]["tool"], "cargo")

    def test_dispatch_and_global_flags(self):
        self.install("install")
        (self.lib / "jobq.py").write_text(FAKE_JOBQ, encoding="utf-8")
        cases = (
            ("cargo", ("+nightly", "--locked", "test", "--", "two words", ""), True),
            ("cargo", ("--config", "x", "build"), True),
            ("cargo", ("fmt", "--", "two words", ""), False),
            ("bun", ("test", "two words", ""), True),
            ("bun", ("x", "foo", "two words", ""), False),
            ("bun", ("file.ts", "two words", ""), False),
            ("zig", ("build", "two words", ""), True),
            ("npm", ("install", "two words", ""), True),
        )
        for tool, args, queued in cases:
            with self.subTest(tool=tool, args=args):
                self.assert_tool(tool, args, queued)
        self.assert_tool("cargo", ("build", "two words", ""), False, JOBQ_BYPASS="1")
        self.assertFalse(os.path.lexists(self.bin / "blender"))

    def test_bunx_link_still_runs_bunx(self):
        (self.bin / "bunx").symlink_to("bun")
        self.install("install")
        result = self.command("bunx", "test", "two words", "")
        self.assertEqual(json.loads(result.stdout)["args"], ["x", "test", "two words", ""])

    def test_version_managed_tool_is_left_alone(self):
        versioned = self.home / ".nvm" / "bin"
        versioned.mkdir(parents=True)
        self.make_tool(versioned / "npm", 0o755)
        self.env["PATH"] = os.pathsep.join((str(self.bin), str(versioned), self.env["PATH"]))
        self.install("install")
        self.assertFalse(os.path.lexists(self.bin / "npm"))
        self.assert_tool("npm", ("install",), False)

    def test_reinstall_and_uninstall_preserve_originals(self):
        originals = self.files()
        self.install("install")
        installed = self.files()
        self.install("install")
        self.assertEqual(self.files(), installed)
        (self.lib / "jobq.py").write_text(FAKE_JOBQ, encoding="utf-8")
        for tool, args in (("bun", ("test",)), ("zig", ("build",)), ("cargo", ("build",))):
            with self.subTest(tool=tool):
                self.assert_tool(tool, args, True)
        self.install("uninstall")
        restored = self.files()
        for path, contents in originals.items():
            self.assertEqual(restored.get(path), contents, str(path))
        for tool in ("cargo", "npm", "blender", "jobq"):
            self.assertFalse(os.path.lexists(self.bin / tool), tool)
        self.assert_tool("bun", ("test",), False)
        self.assert_tool("zig", ("build",), False)
        self.assert_tool("cargo", ("build",), False)

    def test_missing_queue_runtime_falls_back_to_original(self):
        self.install("install")
        (self.lib / "jobq.py").unlink()
        self.assert_tool("cargo", ("build", "two words", ""), False)
        self.assert_tool("bun", ("test", "foo", ""), False)

    def systemctl_calls(self):
        return [json.loads(line) for line in self.systemctl_log.read_text().splitlines()]

    def test_guard_is_opt_in_and_managed_with_the_install(self):
        self.install("install")
        self.assertTrue((self.lib / "guard.py").is_file())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.systemctl_log.exists())

        self.install("guard-on")
        unit = self.unit.read_text()
        for line in (f'ExecStart={PYTHON} "{self.lib}/guard.py"', 'Restart=always', 'RestartSec=1', 'StartLimitIntervalSec=0', 'WantedBy=default.target'):
            self.assertIn(line, unit.splitlines())
        self.assertEqual(self.systemctl_calls(), [
            ["--user", "daemon-reload"], ["--user", "enable", "--now", GUARD_UNIT]])
        self.assertIn("실행 중", self.install("status").stdout)
        # An update replaces the unit too: the one of an older version may call a removed command.
        self.unit.write_text(unit.replace('/guard.py"', '/guard.py" run'))
        self.install("install")
        self.assertEqual(self.unit.read_text(), unit)
        self.assertEqual(self.systemctl_calls()[-2:], [
            ["--user", "daemon-reload"], ["--user", "try-restart", GUARD_UNIT]])

        self.install("guard-off")
        self.assertEqual(self.systemctl_calls()[-2:], [
            ["--user", "disable", "--now", GUARD_UNIT], ["--user", "daemon-reload"]])
        self.assertFalse(self.unit.exists())
        self.assertTrue((self.lib / "guard.py").is_file())
        self.install("guard-on")
        self.install("uninstall")
        self.assertFalse(self.unit.exists())
        self.assertFalse((self.lib / "guard.py").exists())
        self.assertEqual(self.systemctl_calls()[-2:], [
            ["--user", "disable", "--now", GUARD_UNIT], ["--user", "daemon-reload"]])

    def test_guard_never_overwrites_a_foreign_unit(self):
        self.install("install")
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("unmanaged service\n")
        for action in ("guard-on", "guard-off"):
            result = subprocess.run((PYTHON, str(REPO / "install.py"), action),
                                    cwd=self.home, env=self.env, capture_output=True, text=True, timeout=8)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.unit.read_text(), "unmanaged service\n")
        self.assertFalse(self.systemctl_log.exists())

    def test_dry_run_touches_nothing(self):
        before = self.files()
        self.install("install", "--dry-run")
        self.assertEqual(self.files(), before)
