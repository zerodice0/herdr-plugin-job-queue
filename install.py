#!/usr/bin/python3
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile


TOOLS = ("cargo", "zig", "bun", "npm", "blender", "jobq")
MARKER = "# herdr-job-queue: managed shim"
# These managers switch versions through PATH, which a shim with a fixed path would break.
VERSION_MANAGERS = {"nvm", ".nvm", "fnm", ".fnm", "fnm_multishells"}
SOURCE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("JOBQ_BIN_DIR", "~/.local/bin")).expanduser().resolve()
LIB = Path(os.environ.get("JOBQ_LIB_DIR", "~/.local/lib/herdr-job-queue")).expanduser().resolve()
RUNTIME = LIB / "jobq.py"
GUARD = LIB / "guard.py"
MANIFEST = LIB / "install.json"
GUARD_UNIT = "herdr-job-queue-guard.service"
GUARD_MARKER = "# herdr-job-queue: managed guard"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
UNIT_PATH = CONFIG / "systemd/user" / GUARD_UNIT


class InstallError(Exception):
    pass


def file_error(error):
    if error.errno == errno.EXDEV:
        return "실행 파일과 보관 디렉터리가 같은 파일 시스템에 있어야 합니다."
    location = f": {error.filename}" if error.filename else ""
    return f"파일 작업을 완료하지 못했습니다{location} (오류 번호: {error.errno})."


def marked(path, marker=MARKER):
    if not path.is_file():
        return False
    try:
        with path.open("rb") as file:
            return marker.encode() in file.read(300).splitlines()
    except (FileNotFoundError, PermissionError):
        return False


def owns(path):
    return not path.is_symlink() and marked(path)


def find_real(tool):
    for directory in os.get_exec_path():
        path = Path(directory) / tool
        if not path.is_absolute():
            path = Path.cwd() / path
        if path.is_file() and os.access(path, os.X_OK) and not marked(path):
            return path
    return None


def atomic_write(path, data, mode):
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            os.fchmod(file.fileno(), mode)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def load_entries():
    try:
        state = json.loads(MANIFEST.read_text())
    except FileNotFoundError:
        return {}
    if state.get("version") != 1 or state.get("bin_dir") != str(BIN):
        raise InstallError(f"현재 설치 디렉터리와 설치 기록이 일치하지 않습니다: {MANIFEST}")
    return state["entries"]


def save_entries(entries):
    state = {"version": 1, "bin_dir": str(BIN), "entries": entries}
    atomic_write(MANIFEST, (json.dumps(state, indent=2) + "\n").encode(), 0o600)


def discover(tool, dest):
    if tool == "jobq":
        if os.path.lexists(dest):
            raise InstallError(f"기존 파일을 덮어쓰지 않습니다: {dest}")
        return {"kind": "launcher", "real": str(RUNTIME)}

    real = find_real(tool)
    if real is None:
        return None
    if VERSION_MANAGERS.intersection(real.parts):
        return {"kind": "versioned", "real": str(real)}
    if not BIN.is_dir() or not real.parent.samefile(BIN):
        if os.path.lexists(dest):
            raise InstallError(f"기존 파일을 덮어쓰지 않습니다: {dest}")
        return {"kind": "external", "real": str(real)}
    if dest.is_symlink():
        target = os.readlink(dest)
        return {"kind": "symlink", "real": str(dest.parent / target), "target": target}
    return {"kind": "binary", "real": str(LIB / "real" / tool)}


def is_original(dest, entry):
    if entry["kind"] == "symlink":
        return dest.is_symlink() and os.readlink(dest) == entry["target"]
    if entry["kind"] == "binary" and not dest.is_symlink():
        backup = Path(entry["real"])
        return not backup.is_symlink() and backup.is_file() and backup.samefile(dest)
    return False


def install_one(tool, entries, template, dry_run):
    dest = BIN / tool
    old = entries.get(tool)
    owned = owns(dest)
    if owned and old is None:
        raise InstallError(f"원본 설치 기록이 없어 기존 래퍼를 유지합니다: {dest}")
    if old is not None and not owned and os.path.lexists(dest) and not is_original(dest, old):
        raise InstallError(f"기존 파일을 덮어쓰지 않습니다: {dest}")
    entry = old if old is not None else discover(tool, dest)
    if entry is None:
        return "PATH에서 실행 파일을 찾지 못해 건너뜁니다."
    if entry["kind"] == "versioned":
        return f"버전 관리 도구가 경로를 바꾸므로 연결하지 않습니다: {entry['real']}"

    if entry["kind"] == "binary":
        backup = Path(entry["real"])
        if os.path.lexists(backup):
            if backup.is_symlink() or not backup.is_file() or (
                not owned and os.path.lexists(dest) and not backup.samefile(dest)
            ):
                raise InstallError(f"기존 원본 보관 경로를 덮어쓰지 않습니다: {backup}")
        elif old is not None:
            raise InstallError(f"보관한 실행 파일을 찾지 못했습니다: {backup}")
        elif not dry_run:
            backup.parent.mkdir(exist_ok=True)
            # Keep the original name usable until the shim replaces it.
            os.link(dest, backup, follow_symlinks=False)

    if dry_run:
        return f"{entry['real']} 경로를 사용하는 래퍼를 설치할 예정입니다."

    if tool == "jobq":
        script = f'#!/bin/sh\n{MARKER}\nexec /usr/bin/python3 {shlex.quote(str(RUNTIME))} "$@"\n'
    else:
        values = {"TOOL": tool, "REAL": entry["real"], "JOBQ": str(RUNTIME)}
        script = re.sub(r"@(TOOL|REAL|JOBQ)@", lambda m: shlex.quote(values[m[1]]), template)
    if old is None:
        entries[tool] = entry
        try:
            save_entries(entries)
        except OSError:
            del entries[tool]
            raise
    atomic_write(dest, script.encode(errors="surrogateescape"), 0o755)
    return f"{entry['real']} 경로를 사용하는 래퍼를 설치했습니다."


def uninstall_one(tool, entries):
    dest = BIN / tool
    entry = entries.get(tool)
    owned = owns(dest)
    if entry is None:
        if owned:
            raise InstallError(f"원본 설치 기록이 없어 기존 래퍼를 유지합니다: {dest}")
        return "설치된 래퍼가 없습니다."
    if not owned and os.path.lexists(dest):
        raise InstallError(f"관리하는 래퍼가 아니므로 기존 파일을 변경하지 않습니다: {dest}")

    if entry["kind"] == "binary":
        backup = Path(entry["real"])
        if backup.is_symlink() or not backup.is_file():
            raise InstallError(f"보관한 실행 파일을 찾지 못했습니다: {backup}")
        os.replace(backup, dest)
    elif entry["kind"] == "symlink":
        with tempfile.TemporaryDirectory(prefix=f".{tool}.", dir=BIN) as directory:
            link = Path(directory) / tool
            link.symlink_to(entry["target"])
            os.replace(link, dest)
    elif owned:
        dest.unlink()

    del entries[tool]
    save_entries(entries)
    if entry["kind"] in ("binary", "symlink"):
        return "원래 실행 파일을 복원했습니다."
    return "래퍼를 제거했습니다."


def status_one(tool, entries):
    dest = BIN / tool
    entry = entries.get(tool)
    if owns(dest):
        if entry is None:
            return "래퍼가 있지만 원본 설치 기록이 없습니다."
        if not Path(entry["real"]).is_file() or not RUNTIME.is_file():
            return "래퍼가 참조하는 실행 파일 또는 jobq.py가 없습니다."
        return f"{entry['real']} 경로를 사용하는 래퍼가 설치되어 있습니다."
    if entry is not None:
        return "설치 기록과 현재 파일이 일치하지 않습니다."
    return "설치된 래퍼가 없습니다."


def systemctl(*args, check=True):
    try:
        return subprocess.run(["systemctl", "--user", *args], check=check, timeout=30).returncode
    except (OSError, subprocess.SubprocessError) as error:
        raise InstallError(f"자동 감시 서비스 요청을 처리하지 못했습니다: {' '.join(args)} ({error}).") from error


def guard_unit_owned():
    return not UNIT_PATH.is_symlink() and marked(UNIT_PATH, GUARD_MARKER)


def write_guard_unit():
    arg = str(GUARD).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    arg = "".join(c if ord(c) >= 32 and ord(c) != 127 else f"\\x{ord(c):02x}" for c in arg)
    UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    unit = f"""{GUARD_MARKER}
[Unit]
Description=Herdr job queue guard
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/python3 \"{arg}\"
Restart=always
RestartSec=1

[Install]
WantedBy=default.target
"""
    atomic_write(UNIT_PATH, unit.encode(errors="surrogateescape"), 0o644)
    systemctl("daemon-reload")


def guard_on():
    if os.path.lexists(UNIT_PATH) and not guard_unit_owned():
        raise InstallError(f"관리하는 서비스 파일이 아니므로 덮어쓰지 않습니다: {UNIT_PATH}")
    if not (RUNTIME.is_file() and GUARD.is_file()):
        raise InstallError("자동 감시를 켜기 전에 install.py install을 실행하세요.")
    write_guard_unit()
    systemctl("enable", "--now", GUARD_UNIT)
    print("자동 감시를 켰습니다.")


def guard_off():
    if not os.path.lexists(UNIT_PATH):
        return
    if not guard_unit_owned():
        raise InstallError(f"관리하는 서비스 파일이 아니므로 제거하지 않습니다: {UNIT_PATH}")
    systemctl("disable", "--now", GUARD_UNIT)
    UNIT_PATH.unlink()
    systemctl("daemon-reload")
    print("자동 감시를 끄고 서비스 파일을 제거했습니다.")


def guard_status():
    if guard_unit_owned():
        running = systemctl("is-active", "--quiet", GUARD_UNIT, check=False) == 0
        enabled = systemctl("is-enabled", "--quiet", GUARD_UNIT, check=False) == 0
        return f"{'실행 중' if running else '중지됨'} ({'자동 시작 사용' if enabled else '자동 시작 안 함'})"
    if os.path.lexists(UNIT_PATH):
        return "관리하지 않는 서비스 파일이 있습니다."
    return "설치하지 않았습니다."


def execute(action, dry_run):
    if action == "guard-on":
        guard_on()
        return 0
    if action in ("guard-off", "uninstall"):
        guard_off()
        if action == "guard-off":
            return 0
    entries = load_entries()
    template = None
    if action == "install":
        template = (SOURCE / "shims" / "shim.sh").read_text()
        if not dry_run:
            BIN.mkdir(parents=True, exist_ok=True)
            atomic_write(RUNTIME, (SOURCE / RUNTIME.name).read_bytes(), 0o644)
            atomic_write(GUARD, (SOURCE / GUARD.name).read_bytes(), 0o644)

    failed = False
    for tool in TOOLS:
        try:
            if action == "install":
                message = install_one(tool, entries, template, dry_run)
            elif action == "uninstall":
                message = uninstall_one(tool, entries)
            else:
                message = status_one(tool, entries)
        except InstallError as error:
            message, failed = str(error), True
        except OSError as error:
            message, failed = file_error(error), True
        print(f"{tool}: {message}")
    if action == "uninstall" and not failed and not entries:
        RUNTIME.unlink(missing_ok=True)
        GUARD.unlink(missing_ok=True)
        MANIFEST.unlink(missing_ok=True)
    elif action == "install" and not dry_run and guard_unit_owned():
        write_guard_unit()
        systemctl("try-restart", GUARD_UNIT)
    elif action == "status":
        print(f"자동 감시: {guard_status()}")
    return int(failed)


def main():
    argv = sys.argv[1:]
    if argv not in (["install"], ["install", "--dry-run"], ["uninstall"], ["status"], ["guard-on"], ["guard-off"]):
        print("사용법: install.py install [--dry-run] | uninstall | status | guard-on | guard-off")
        return 0 if argv in (["--help"], ["-h"]) else 2
    action, dry_run = argv[0], len(argv) == 2
    try:
        if action == "status" or dry_run or (action in ("uninstall", "guard-off") and not LIB.is_dir()):
            return execute(action, dry_run)
        LIB.mkdir(parents=True, exist_ok=True)
        fd = os.open(LIB, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return execute(action, dry_run)
        finally:
            os.close(fd)
    except InstallError as error:
        print(error, file=sys.stderr)
    except OSError as error:
        print(file_error(error), file=sys.stderr)
    except ValueError:
        print(f"설치 기록을 읽지 못했습니다: {MANIFEST}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
