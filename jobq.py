#!/usr/bin/python3
"""Run a heavy command in its own memory-capped systemd scope."""

import argparse
import ctypes
import errno
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

try:
    import tomllib
except ImportError:
    tomllib = None

MIB = 1024**2
GIB = 1024 * MIB
CGROUP = Path('/sys/fs/cgroup')
PLUGIN = 'zerodice0.job-queue'
GUARD_UNIT = 'herdr-job-queue-guard.service'
DEFAULT_CAP = 6 * GIB
TOOL_CAPS = {'cargo': 8 * GIB, 'zig': 8 * GIB, 'blender': 6 * GIB, 'bun': 4 * GIB, 'npm': 4 * GIB}
SCOPE = re.compile(r'jobq-(auto-)?[0-9a-f]{12}\.scope')
INTERNAL_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def size(value):
    if type(value) is int and value >= 0:
        return value
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([KMGT]?)(?:I?B)?', str(value).strip(), re.I)
    if not match:
        raise ValueError(f'메모리 크기를 읽을 수 없습니다: {value}')
    number, unit = match.groups()
    whole, _, fraction = number.partition('.')
    factor = 1024 ** (' KMGT'.index(unit.upper() or ' '))
    return int(whole) * factor + (int(fraction) * factor // 10**len(fraction) if fraction else 0)


def number(value, name):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name} 값을 읽을 수 없습니다: {value}') from None
    if not math.isfinite(result) or result < 0 or isinstance(value, bool):
        raise ValueError(f'{name} 값은 0 이상의 유한한 수여야 합니다.')
    return result


def human_size(value):
    for unit, limit in (('G', GIB), ('M', MIB), ('K', 1024)):
        if value >= limit:
            return f'{value / limit:.1f}'.removesuffix('.0') + unit
    return f'{value}B'


def message(text):
    try:
        print(f'[jobq] {text}', file=sys.stderr, flush=True)
    except OSError:
        pass


def cgroup_paths():
    return [Path(line.split(':', 2)[2]) for line in Path('/proc/self/cgroup').read_text().splitlines()]


def optional_text(path):
    try:
        return path.read_text()
    except OSError as exc:
        # A cgroup removed between open and read reports ENODEV.
        if exc.errno in (errno.ENOENT, errno.ENODEV):
            return None
        raise


def counters(path, keys):
    """Read integer fields of a ``key value`` file; a missing file has none."""
    rows = (line.split() for line in (optional_text(path) or '').splitlines())
    return {row[0].rstrip(':'): int(row[1]) for row in rows if row and row[0].rstrip(':') in keys}


def oom_kills(path):
    return counters(path / 'memory.events', ('oom_kill',)).get('oom_kill', 0)


def cgroup_used(path, swap=True):
    usage = counters(path / 'memory.stat', ('anon', 'shmem'))
    swapped = optional_text(path / 'memory.swap.current') if swap else None
    return usage.get('anon', 0) + usage.get('shmem', 0) + (int(swapped) if swapped else 0)


def kill_log():
    root = os.environ.get('JOBQ_STATE_DIR') or Path.home() / '.local/state/herdr/plugins' / PLUGIN
    return Path(root).expanduser() / 'oom.log'


def record_oom(label, cap, cwd):
    """Remember a job killed at its cap, because its scope disappears with it."""
    label = ''.join(c if c.isprintable() else ' ' for c in label)[:80]
    try:
        path = kill_log()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8', errors='replace') as dest:
            dest.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{label}\t{human_size(cap)}\t{cwd}\n")
    except OSError:
        pass  # a record must never affect the job


class Config:
    def __init__(self, groups):
        path = Path(os.environ.get('JOBQ_CONFIG') or
                    Path.home() / '.config/herdr/plugins/config' / PLUGIN / 'config.toml').expanduser()
        self.data = {}
        if tomllib is not None:
            try:
                with path.open('rb') as source:
                    self.data = tomllib.load(source)
            except FileNotFoundError:
                pass
        self.min_available = size(self.data.get('min_available', '3G'))
        name = os.environ.get('JOBQ_SLICE') or self.data.get('slice', 'herdr-jobs.slice')
        if not isinstance(name, str) or not name.endswith('.slice') or '/' in name or name == '-.slice':
            raise ValueError(f'슬라이스 이름이 올바르지 않습니다: {name}')
        self.slice = name
        uid = os.getuid()
        manager = f'user@{uid}.service'
        self.path = CGROUP / 'user.slice' / f'user-{uid}.slice' / manager
        for group in groups:
            if name in group.parts:
                self.path = CGROUP.joinpath(*group.parts[1:group.parts.index(name) + 1])
                return
            if manager in group.parts:
                self.path = CGROUP.joinpath(*group.parts[1:group.parts.index(manager) + 1])
        parts = name[:-6].split('-')
        for length in range(1, len(parts) + 1):
            self.path /= '-'.join(parts[:length]) + '.slice'

    def cap(self, tool, given):
        tools = self.data.get('tools', {})
        if not isinstance(tools, dict) or not isinstance(tools.get(tool, {}), dict):
            raise ValueError('도구 설정은 TOML 테이블이어야 합니다.')
        given = os.environ.get('JOBQ_MAX') if given is None else given
        cap = size(tools.get(tool, {}).get('max', TOOL_CAPS.get(tool, DEFAULT_CAP)) if given is None else given)
        if not cap:
            raise ValueError('메모리 상한은 0보다 커야 합니다.')
        return cap

    def memory(self):
        """Return (free, total) for the host and, if it has a limit, for the slice."""
        host = counters(Path(os.environ.get('JOBQ_MEMINFO', '/proc/meminfo')), ('MemTotal', 'MemAvailable'))
        if not host.get('MemTotal') or 'MemAvailable' not in host:
            raise ValueError('시스템 메모리 정보를 읽을 수 없습니다.')
        limit = (optional_text(self.path / 'memory.max') or 'max').strip()
        jobs = None
        if limit != 'max':
            jobs = max(0, int(limit) - cgroup_used(self.path, swap=False)), int(limit)
        return (host['MemAvailable'] * 1024, host['MemTotal'] * 1024), jobs

    def shortage(self):
        """Say why a new job should wait, or return an empty string."""
        for name, room in zip(('사용할 수 있는 메모리', '작업 구역의 남은 메모리'), self.memory()):
            # A quarter keeps the threshold reachable on small hosts and slices.
            if room is not None and room[0] < min(self.min_available, room[1] // 4):
                return f'{name}가 {human_size(room[0])}뿐입니다.'
        return ''


def wait_for_memory(config, wait):
    start = time.monotonic()
    notice = start + 2
    while reason := config.shortage():
        now = time.monotonic()
        if now >= start + wait:
            message(f'{reason} {wait:g}초 동안 기다렸지만 메모리가 확보되지 않아 명령은 실행하지 않았습니다. '
                    '더 기다리려면 JOBQ_WAIT=<초>를 설정하고 도구의 실행 제한 시간도 늘리세요.')
            return False
        if now >= notice:
            message(f'{reason} 메모리가 확보될 때까지 기다립니다.')
            notice = now + 60
        time.sleep(min(1, start + wait - now))
    return True


def start_scope(name, pid, slice_name, cap, title, *, before_start=None):
    # systemd rejects a description with invalid UTF-8 or control characters.
    title = ''.join(c if c.isprintable() else ' ' for c in title)[:80]
    properties = ['PIDs', 'au', '1', str(pid), 'Slice', 's', slice_name,
                  'Description', 's', title, 'MemoryMax', 't', str(cap),
                  'MemorySwapMax', 't', str(min(2 * GIB, cap // 2)),
                  'CollectMode', 's', 'inactive-or-failed']

    def start(count, extra=()):
        if before_start is not None:
            before_start()
        return subprocess.run(
            ['busctl', '--user', 'call', 'org.freedesktop.systemd1', '/org/freedesktop/systemd1',
             'org.freedesktop.systemd1.Manager', 'StartTransientUnit', 'ssa(sv)a(sa(sv))', name, 'fail',
             str(count), *properties, *extra, '0'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)

    # Scopes before systemd 253 have no OOMPolicy and never stop on an OOM kill.
    if start(7, ('OOMPolicy', 's', 'continue')).returncode != 0:
        start(6).check_returncode()


def enter_scope(config, cap, title):
    """Move this process, and so everything it starts, into a new capped scope."""
    name = f'jobq-{os.urandom(6).hex()}.scope'
    start_scope(name, os.getpid(), config.slice, cap, title)
    deadline = time.monotonic() + 3
    while True:
        for group in cgroup_paths():
            if name in group.parts:
                return CGROUP / group.relative_to('/')
        if time.monotonic() >= deadline:
            raise RuntimeError('시간 안에 작업 스코프로 이동하지 못했습니다.')
        time.sleep(0.025)


def execute(argv):
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        message(f'명령을 실행하지 못했습니다: {argv[0]} ({exc.strerror or exc}).')
        return 127 if isinstance(exc, FileNotFoundError) else 126


def supervise(argv, scope, cap, title):
    """Run the command as a child, only so that a kill at the cap can be explained."""
    libc = ctypes.CDLL(None, use_errno=True)
    parent = os.getpid()
    child = None
    pending = []

    def forward(signum, _):
        if child is None:
            pending.append(signum)
        else:
            child.send_signal(signum)

    def prepare_child():
        if libc.prctl(1, int(signal.SIGTERM), 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            raise OSError(ctypes.get_errno(), 'prctl')
        if os.getppid() != parent:
            os.kill(os.getpid(), signal.SIGKILL)

    # The terminal sends these two to the command as well. A handler, unlike SIG_IGN, is reset by exec.
    for sig in (signal.SIGINT, signal.SIGQUIT):
        signal.signal(sig, lambda *_: None)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, forward)
    try:
        child = subprocess.Popen(argv, preexec_fn=prepare_child)
    except (OSError, subprocess.SubprocessError):
        return execute(argv)  # reports a missing command, and runs one that only failed to fork
    for sig in pending:
        child.send_signal(sig)
    rc = child.wait()
    try:
        killed = oom_kills(scope) > 0
    except INTERNAL_ERRORS:
        killed = False
    if killed:
        record_oom(title, cap, os.getcwd())
        message(f'작업이 메모리 상한({human_size(cap)})을 초과했습니다. 이 작업만 영향을 받았습니다. '
                '상한을 높이려면 JOBQ_MAX=10G처럼 지정하세요.')
    return rc if rc >= 0 else 128 - rc


def run(args):
    argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
    if args.auto is not None and os.environ.get('HERDR_ENV') != '1':
        return execute(argv)
    try:
        groups = cgroup_paths()
        config = Config(groups)
        if any(config.slice in group.parts for group in groups):
            return execute(argv)
        tool = args.auto or os.path.basename(argv[0])
        cap = config.cap(tool, args.max)
        wait = next(value for value in (args.wait, os.environ.get('JOBQ_WAIT'), config.data.get('wait', 240))
                    if value is not None)
        if not wait_for_memory(config, number(wait, '대기 시간')):
            return 75
        title = ' '.join([tool, *argv[1:]])
        scope = enter_scope(config, cap, title)
    except KeyboardInterrupt:
        message('기다리는 중에 중단되어 명령은 실행하지 않았습니다.')
        return 130
    except INTERNAL_ERRORS as exc:
        message(f'메모리 상한을 적용하지 못해 명령을 그대로 실행합니다. ({exc})')
        return execute(argv)
    return supervise(argv, scope, cap, title)


def query(*args):
    return subprocess.run(['systemctl', '--user', *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, errors='replace', timeout=5).stdout.strip()


def show_status():
    config = Config(cgroup_paths())
    host, jobs = config.memory()
    line = f'사용 가능: {human_size(host[0])}/{human_size(host[1])}'
    if jobs is not None:
        line += f' | 작업 구역 여유: {human_size(jobs[0])}/{human_size(jobs[1])}'
    reason = config.shortage()
    guard = '동작 중' if query('is-active', GUARD_UNIT) == 'active' else '꺼짐'
    print(f"{line} | 새 작업: {'대기' if reason else '바로 시작'} | 자동 감시: {guard}")
    try:
        scopes = sorted(p for p in config.path.iterdir() if SCOPE.fullmatch(p.name))
    except FileNotFoundError:
        scopes = []
    titles = {}
    if scopes:
        for block in query('show', '-p', 'Id', '-p', 'Description', *(p.name for p in scopes)).split('\n\n'):
            row = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
            titles[row.get('Id')] = row.get('Description', '')
    for path in scopes:
        cap = (optional_text(path / 'memory.max') or '').strip()
        if cap:
            print(f"{human_size(cgroup_used(path))} / {human_size(int(cap)) if cap != 'max' else '-'}"
                  f"\t{titles.get(path.name) or path.name}")
    if not scopes:
        print('실행 중인 작업이 없습니다.')
    if killed := (optional_text(kill_log()) or '').splitlines()[-5:]:
        print('최근 상한 초과:', *killed, sep='\n')


class Parser(argparse.ArgumentParser):
    def error(self, unused):
        message(f'명령 형식이 올바르지 않습니다. {self.prog} --help로 사용법을 확인하세요.')
        raise SystemExit(2)


def main():
    parser = Parser(prog='jobq', description='무거운 명령을 메모리 상한이 있는 별도 구역에서 실행합니다.', add_help=False)
    parser.add_argument('-h', '--help', action='help', help='사용법을 표시합니다.')
    commands = parser.add_subparsers(dest='operation', required=True, title='명령')
    runner = commands.add_parser('run', help='메모리 상한을 적용해 명령을 실행합니다.')
    runner.add_argument('--auto', metavar='도구', help='Herdr 패널 안에서만 상한을 적용합니다.')
    runner.add_argument('--max', metavar='상한')
    runner.add_argument('--wait', metavar='초')
    # Estimates are gone, but open agent sessions and project scripts still pass one.
    runner.add_argument('--est', help=argparse.SUPPRESS)
    runner.add_argument('argv', metavar='명령', nargs=argparse.REMAINDER)
    commands.add_parser('status', help='메모리와 실행 중인 작업을 표시합니다.')
    args = parser.parse_args()
    if args.operation == 'run':
        if not args.argv or args.argv == ['--']:
            runner.error('missing command')
        return run(args)
    try:
        show_status()
    except INTERNAL_ERRORS as exc:
        message(f'상태를 읽지 못했습니다. ({exc})')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
