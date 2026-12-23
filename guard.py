#!/usr/bin/python3
"""Enroll unqueued Herdr workloads in capped systemd scopes."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import threading
import time

import jobq

PROC = Path('/proc')
GONE = (FileNotFoundError, ProcessLookupError)
AGENTS = frozenset('omp pi codex claude gemini opencode cursor-agent copilot aider amp droid qwen agy herdr'.split())
SHELLS = frozenset(('sh', 'bash', 'dash', 'zsh', 'fish'))
KEEP = frozenset(('rust-analyzer', 'clangd', 'gopls', 'typescript-language-server', 'tsserver',
                  'sourcekit-lsp', 'jdtls', 'lua-language-server', 'kotlin-lsp', 'nvim', 'vim', 'emacs', 'hx'))
RUNTIME = re.compile(r'(?:node(?:js)?|bun|deno|python(?:\d+(?:\.\d+)*)?)$')
SCRIPT_SUFFIX = re.compile(r'\.(?:[mc]?js|py)$')
KEEP_ARG = re.compile(r'(?<![a-z0-9])(?:language-server|langserver|lsp|mcp)(?![a-z0-9])', re.I)
MEMORY_FIELDS = (b'RssAnon:', b'RssShmem:', b'VmSwap:')
UID = os.getuid()
HZ = os.sysconf('SC_CLK_TCK')


@dataclass(frozen=True)
class Settings:
    enroll: int = 300 * jobq.MIB
    max: int = 6 * jobq.GIB
    interval: float = 0.5
    pause_below: int = 2 * jobq.GIB
    resume_above: int = 3 * jobq.GIB
    pause_limit: float = 240
    agents: frozenset = frozenset()
    keep: frozenset = frozenset()

    @classmethod
    def read(cls, value):
        if not isinstance(value, dict):
            jobq.message('[guard] 자동 감시 설정은 TOML 테이블이어야 합니다. 기본값을 사용합니다.')
            return cls()
        result = {}
        for key, item in value.items():
            try:
                if key in ('agents', 'keep'):
                    if not isinstance(item, list) or not all(isinstance(s, str) and s.strip() for s in item):
                        raise ValueError
                    result[key] = frozenset(s.strip() for s in item)
                elif key in ('enroll', 'max', 'pause_below', 'resume_above', 'interval', 'pause_limit'):
                    parsed = (jobq.number(item, key) if key in ('interval', 'pause_limit') else jobq.size(item))
                    if not parsed and key not in ('pause_below', 'resume_above'):
                        raise ValueError
                    result[key] = parsed
            except (ValueError, OverflowError):
                jobq.message(f'[guard] {key} 설정이 올바르지 않아 기본값을 사용합니다.')
        return cls(**result)


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    start: int
    comm: str

    @property
    def path(self):
        return PROC / str(self.pid)


@dataclass(frozen=True)
class Identity:
    argv: tuple
    names: frozenset
    agent: bool
    shell: bool

    @property
    def protected(self):
        return self.agent or self.shell


def proc_stat(pid):
    try:
        data = (PROC / str(pid) / 'stat').read_bytes()
        first, last = data.index(b'('), data.rindex(b')')
        fields = data[last + 2:].split(None, 20)
        if fields[0] not in (b'Z', b'X'):
            return Proc(pid, int(fields[1]), int(fields[19]), os.fsdecode(data[first + 1:last]))
    except (OSError, ValueError, IndexError):
        pass
    return None


def proc_group(proc):
    try:
        with (proc.path / 'cgroup').open(errors='surrogateescape') as source:
            for line in source:
                if line.startswith('0::'):
                    return group_path(line[3:].rstrip('\n'))
    except OSError:
        pass
    return None


def group_path(text):
    path = Path(text)
    if path.is_absolute() and path.anchor == '/' and '..' not in path.parts:
        return jobq.CGROUP / path.relative_to('/')
    return None


def argv_for(proc):
    raw = (proc.path / 'cmdline').read_bytes().removesuffix(b'\0')
    return tuple(map(os.fsdecode, raw.split(b'\0'))) if raw else ()


def matches(names, name):
    return name in names or (' ' in name and any(name.startswith(candidate + ' ') for candidate in names))


def script_argument(argv, runtime):
    # Skip runtime switches which take an operand; code expressions are not script paths.
    consume = {'-W', '-X', '-r', '--require', '--import', '--loader', '--experimental-loader',
               '--conditions', '--env-file', '--config', '--cwd'}
    args = iter(argv[1:])
    for arg in args:
        if (arg in ('-c', '-e', '-p', '--eval', '--print') or arg.startswith(('--eval=', '--print='))
                or (runtime.startswith('python') and arg.startswith('-c')) or arg == '-'):
            return ''
        if arg in ('--', '-m'):
            return next(args, '')
        if arg in consume:
            next(args, None)
        elif not arg.startswith('-') and not (runtime in ('deno', 'bun') and arg == 'run'):
            return arg
    return ''


def interactive_shell(argv):
    args = iter(argv[1:])
    stdin = False
    for arg in args:
        if arg == '--':
            return stdin or next(args, None) is None
        if arg in ('--rcfile', '--init-file', '-o', '+o', '-O', '+O'):
            next(args, None)
        elif arg == '--stdin':
            stdin = True
        elif arg == '--command' or arg.startswith('--command='):
            return False
        elif not arg.startswith(('-', '+')) or arg in ('-', '+'):
            return stdin
        elif arg.startswith('-') and not arg.startswith('--'):
            if 'c' in arg[1:]:
                return False
            stdin = stdin or 's' in arg[1:]
    return True


def identity(proc, agents):
    """Return no identity when we cannot safely tell what a process is."""
    try:
        if proc.path.stat().st_uid != UID:
            return None
    except OSError:
        return None
    try:
        exe = Path(os.readlink(proc.path / 'exe').removesuffix(' (deleted)'))
        argv = argv_for(proc)
    except OSError:
        argv = ()
    if not argv:
        return Identity((), frozenset((proc.comm,)), True, False) if matches(agents, proc.comm) else None
    name = os.path.basename(argv[0]).lstrip('-')
    names = {proc.comm, name, exe.name}
    runtime = name if RUNTIME.fullmatch(name) else exe.name
    if RUNTIME.fullmatch(runtime):
        names.add(SCRIPT_SUFFIX.sub('', os.path.basename(script_argument(argv, runtime))))
    agent = ('claude' in exe.parts or any(matches(agents, n) for n in names))
    # The queue's own long-lived runner must not be promoted as a job root.
    agent = agent or 'jobq' in names
    return Identity(argv, frozenset(names), agent, bool(names & SHELLS) and interactive_shell(argv))


def source_pids(path):
    return set(map(int, (path / 'cgroup.procs').read_text().split()))


def usage(proc):
    try:
        with (proc.path / 'status').open('rb') as status:
            return sum(int(line.split()[1]) for line in status if line.startswith(MEMORY_FIELDS)) * 1024
    except (OSError, ValueError, IndexError):
        return 0


def sample_source(pids, agents, threshold):
    """Cheap scan first; resolve executables and argv only if there is enough memory to enroll."""
    procs, memory = {}, {}
    for pid in pids:
        proc = proc_stat(pid)
        if proc is not None:
            procs[pid] = proc
            if not matches(agents, proc.comm):
                memory[pid] = usage(proc)
    if sum(memory.values()) < threshold:
        return None
    return procs, memory, {pid: identity(proc, agents) for pid, proc in procs.items()}


def child_map(procs):
    children = defaultdict(list)
    for proc in procs.values():
        parent = procs.get(proc.ppid)
        if parent is not None and parent.start <= proc.start:
            children[proc.ppid].append(proc.pid)
    return children


def tree(children, root, blocked=()):
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid not in blocked:
            yield pid
            stack.extend(children.get(pid, ()))


def capture_plans(sample, threshold):
    procs, memory, identities = sample
    children = child_map(procs)
    blocked = {pid for pid, info in identities.items() if info is None or info.protected}
    for pid, proc in procs.items():
        parent = procs.get(proc.ppid)
        if pid in blocked or (parent is not None and parent.start <= proc.start and parent.pid not in blocked):
            continue
        members = list(tree(children, pid, blocked))
        dirty = any(child in blocked for member in members for child in children.get(member, ()))
        if not dirty:
            if sum(memory.get(p, 0) for p in members) >= threshold:
                yield pid, members
            continue
        # A tree with a protected boundary cannot qualify by aggregation. Keep the
        # outermost individually heavy roots, without their protected branches.
        covered = set()
        for member in members:
            if member not in covered and memory.get(member, 0) >= threshold:
                clean = list(tree(children, member, blocked))
                covered.update(clean)
                yield member, clean


def scope_paths(parent):
    try:
        with os.scandir(parent) as entries:
            return {match[1]: Path(entry.path) for entry in entries
                    if (match := jobq.AUTO_SCOPE.fullmatch(entry.name)) and entry.is_dir(follow_symlinks=False)}
    except FileNotFoundError:
        return {}


def scope_members(path, agents):
    """Read every member, including nested cgroups; disagreement means a check must fail closed."""
    members = {}
    pending = [path]
    while pending:
        group = pending.pop()
        with os.scandir(group) as entries:
            pending.extend(Path(e.path) for e in entries if e.is_dir(follow_symlinks=False))
        for pid in source_pids(group):
            proc = proc_stat(pid)
            if proc is not None:
                members[pid] = proc, group, identity(proc, agents)
    return members


def write_member(proc, source, dest, agents, *, rescue=False, parent=None):
    if parent is not None:
        lead = identity(parent, agents)
        if (proc.ppid != parent.pid or lead is None or lead.protected
                or proc_stat(parent.pid) != parent or proc_group(parent) != dest):
            return False
    fresh = proc_stat(proc.pid)
    if fresh != proc:
        return False
    if not rescue:
        info = identity(fresh, agents)
        if info is None or info.protected:
            return False
    if proc_stat(proc.pid) != fresh or proc_group(fresh) != source:
        return False
    try:
        (dest / 'cgroup.procs').write_text(str(proc.pid))
    except GONE:
        if proc_stat(proc.pid) == fresh:
            raise
        return False
    return True


def socket_peers():
    reply = subprocess.run(['ss', '-xnH'], capture_output=True, text=True, errors='replace', timeout=1, check=True)
    inodes = set()
    for line in reply.stdout.splitlines():
        parts = line.split()
        if len(parts) != 8:
            # Socket paths with whitespace may be displayed verbatim. Refuse to pause rather than
            # risk treating a path we could not parse as a non-graphical connection.
            if '.X11-unix/' in line or '/wayland-' in line:
                raise ValueError('화면 소켓 정보를 읽을 수 없습니다.')
            continue
        if any('.X11-unix/' in address or '/wayland-' in address for address in (parts[4], parts[6])):
            inodes.update((parts[5], parts[7]))
    inodes.discard('0')
    return inodes


class SocketCheck:
    def __init__(self):
        self.listeners = {}
        self.peers = None
        self.host_net = None

    def has_endpoint(self, proc):
        inodes = set()
        with os.scandir(proc.path / 'fd') as entries:
            for entry in entries:
                try:
                    target = os.readlink(entry.path)
                except FileNotFoundError:
                    continue  # a descriptor may close while we are looking
                if target.startswith('socket:['):
                    inodes.add(target[8:-1])
        if not inodes:
            return False
        net = os.readlink(proc.path / 'ns/net')
        if self.host_net is None:
            self.host_net = os.readlink(PROC / 'self/ns/net')
        if net != self.host_net:
            return True  # ss would not see this process's Unix sockets
        if net not in self.listeners:
            listening = set()
            for name in ('tcp', 'tcp6'):
                with (proc.path / 'net' / name).open() as source:
                    next(source)
                    for line in source:
                        fields = line.split()
                        if fields[3] == '0A':
                            listening.add(fields[9])
            self.listeners[net] = listening
        if self.peers is None:
            self.peers = socket_peers()
        return not (inodes.isdisjoint(self.peers) and inodes.isdisjoint(self.listeners[net]))


def keep_running(info, keep):
    return (info is None or info.protected
            or any(matches(keep, name) or name.startswith(('godot', 'pyright')) for name in info.names)
            or any(arg == '--stdio' or KEEP_ARG.search(arg) for arg in info.argv))


def thaw_all(parent, state=None):
    for job_id, path in scope_paths(parent).items():
        try:
            frozen = jobq.auto_frozen(path)
            if frozen:
                (path / 'cgroup.freeze').write_text('0')
            if state is not None and frozen is not None:
                ticket_path = state.auto / f'{job_id}.json'
                row = jobq.load_json(ticket_path, {})
                if jobq.valid_auto(row, job_id) and (since := row.get('paused_at')) is not None:
                    row['paused_at'] = None
                    row['paused'] = True
                    row['paused_seconds'] = row.get('paused_seconds', 0) + max(0, time.time() - since)
                    jobq.save_json(ticket_path, row)
        except GONE:
            pass
        except OSError as exc:
            jobq.message(f'[guard] {path.name} 작업의 정지를 해제하거나 기록하지 못했습니다. ({exc})')


def thaw(state, parent):
    # ExecStopPost normally runs with no daemon. A manual thaw can also run while the
    # guard owns the tickets; in that case the next tick records the kernel state.
    try:
        lock = state.guard_lock.open('rb')
    except FileNotFoundError:
        thaw_all(parent)
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            thaw_all(parent)
        else:
            thaw_all(parent, state)


def cancel_auto(job, budget):
    path = budget.path / jobq.auto_scope(job['id'])
    frozen = jobq.auto_frozen(path)
    if frozen is None:
        return False
    try:
        if frozen:
            (path / 'cgroup.freeze').write_text('0')
        agents = AGENTS | Settings.read(budget.config.get('guard', {})).agents
        members = scope_members(path, agents)
        if not members or any(info is None or info.protected for _, _, info in members.values()):
            return False
        return jobq.stop_scope(path.name)
    except GONE:
        return False


class Sources:
    def __init__(self, destination):
        self.destination = destination
        override = os.environ.get('JOBQ_GUARD_SOURCES')
        self.override = None if override is None else {group_path(s) for s in override.split(':') if s}
        self.servers = {}
        self.next_scan = 0

    def allowed(self, path):
        # A source must not be the queue slice, within it, or an ancestor of it.
        return (path is not None and path != self.destination and not path.is_relative_to(self.destination)
                and not self.destination.is_relative_to(path))

    def paths(self, now):
        if self.override is not None:
            return {path for path in self.override if self.allowed(path)}
        if now >= self.next_scan:
            self.next_scan = now + 5
            with os.scandir(PROC) as entries:
                for entry in entries:
                    if not entry.name.isdecimal():
                        continue
                    proc = proc_stat(int(entry.name))
                    if proc is not None and proc.comm == 'herdr':
                        try:
                            if proc.path.stat().st_uid == UID and 'server' in argv_for(proc)[1:]:
                                self.servers[proc.pid] = proc.start
                        except OSError:
                            continue
        result = set()
        for pid, start in list(self.servers.items()):
            proc = proc_stat(pid)
            if proc is None or proc.start != start or proc.comm != 'herdr':
                del self.servers[pid]
                continue
            path = proc_group(proc)
            if self.allowed(path):
                result.add(path)
        return result


@dataclass
class AutoJob:
    ticket: dict
    no_pause_until: float = 0
    dirty: bool = True
    safe: bool = False
    last_usage: int = 0


def metadata(proc, info, path, cap, source):
    argv = info.argv if info is not None else ()
    try:
        cwd = os.readlink(proc.path / 'cwd')
    except OSError:
        cwd = ''
    try:
        environ = (proc.path / 'environ').read_bytes().split(b'\0')
        pane = next((os.fsdecode(e[14:]) for e in environ if e.startswith(b'HERDR_PANE_ID=')), '')
    except OSError:
        pane = ''
    label = os.path.basename(argv[0]) if argv else proc.comm
    if RUNTIME.fullmatch(label) and (script := os.path.basename(script_argument(argv, label))):
        label += ' ' + script
    age = time.clock_gettime(time.CLOCK_BOOTTIME) - proc.start / HZ
    return dict(id=jobq.AUTO_SCOPE.fullmatch(path.name)[1], pid=proc.pid, starttime=proc.start,
                label=label, command=shlex.join(argv),
                cwd=cwd, pane=pane, max=cap, started=max(0, time.time() - max(0, age)), peak=0,
                paused_at=None, paused=False, paused_seconds=0, cooldown_until=0, oom=False,
                source='/' + str(source.relative_to(jobq.CGROUP)) if source is not None else '')


class Guard:
    def __init__(self, state, budget, stop):
        self.state, self.budget, self.stop = state, budget, stop
        self.settings = Settings.read(budget.config.get('guard', {}))
        self.agents = AGENTS | self.settings.agents
        self.keep = KEEP | self.settings.keep
        self.sources = Sources(budget.path)
        self.jobs = {job['id']: AutoJob(job, dirty=False) for job in state.auto_tickets()}
        self.failures = {}
        self.last_thaw = -float('inf')
        self.slice_oom = None

    def ticket_path(self, job_id):
        return self.state.auto / f'{job_id}.json'

    def flush(self, job):
        if job.dirty:
            jobq.save_json(self.ticket_path(job.ticket['id']), job.ticket)
            job.dirty = False

    def update(self, job, **values):
        if any(job.ticket.get(key) != value for key, value in values.items()):
            job.ticket.update(values)
            job.dirty = True
        self.flush(job)

    def finish(self, job_id, now, guessed_oom):
        job = self.jobs[job_id]
        row = job.ticket
        oom = row.get('oom') is True or guessed_oom and job.last_usage * 4 >= row['max']
        paused = row.get('paused_at')
        paused_seconds = row.get('paused_seconds', 0) + (max(0, now - paused) if paused is not None else 0)
        result = {key: row[key] for key in ('label', 'command', 'cwd')}
        result.update(rc=None, oom=oom, peak=max(row['peak'], row['max'] if oom else 0),
                      seconds=max(0, now - row['started']))
        with self.state.locked():
            self.state.record(dict(result, ended_at=now), None, None)
            self.state.append(dict(row, state='running', est=row['max']), 'auto', rc=None, oom=oom,
                              peak=result['peak'], seconds=result['seconds'], paused=row.get('paused') is True,
                              paused_seconds=paused_seconds)
            self.ticket_path(job_id).unlink(missing_ok=True)
        del self.jobs[job_id]

    def retry_ready(self, proc, now):
        return self.failures.get((proc.pid, proc.start), (0, 0))[0] <= now

    def failed(self, proc, exc):
        key = (proc.pid, proc.start)
        delay = min(60, 2 * self.failures.get(key, (0, 0.5))[1])
        self.failures[key] = (time.monotonic() + delay, delay)
        if not isinstance(exc, GONE):
            jobq.message(f'[guard] PID {proc.pid} 프로세스를 옮기지 못했습니다. ({exc})')

    def move_member(self, proc, source, dest, **options):
        if self.retry_ready(proc, time.monotonic()):
            try:
                if write_member(proc, source, dest, self.agents, **options):
                    self.failures.pop((proc.pid, proc.start), None)
                    return True
            except jobq.INTERNAL_ERRORS as exc:
                self.failed(proc, exc)
        return False

    def destination(self, row, members, sources):
        source = group_path(row.get('source', ''))
        if self.sources.allowed(source) and (source / 'cgroup.procs').exists():
            return source
        for proc, _, _ in members.values():
            parent = proc_stat(proc.ppid)
            if parent is not None and parent.start <= proc.start and (group := proc_group(parent)) in sources:
                return group
        if len(sources) == 1:
            return next(iter(sources))
        return None

    def evacuate(self, row, path, members, sources):
        agents = {pid for pid, (_, _, info) in members.items() if info is not None and info.agent}
        if not agents:
            return False
        # Give an inherited agent CPU even if migration back fails or its original source vanished.
        if jobq.auto_frozen(path):
            (path / 'cgroup.freeze').write_text('0')
        dest = self.destination(row, members, sources)
        if dest is None:
            return True
        moved = {}
        for _ in range(2):
            procs = {**moved, **{pid: item[0] for pid, item in members.items()}}
            children = child_map(procs)
            visited = set()
            count = len(moved)
            for agent in agents:
                if agent in visited:
                    continue
                for pid in tree(children, agent):
                    if pid in visited:
                        continue
                    visited.add(pid)
                    if pid in members:
                        proc, group, _ = members[pid]
                        if self.move_member(proc, group, dest, rescue=True):
                            moved[pid] = proc
            if len(moved) == count:
                break
            members = scope_members(path, self.agents)
        return True

    def reconcile(self, sources, now):
        events = self.budget.path / 'memory.events'
        before = jobq.counters(events, ('oom_kill',), optional=True).get('oom_kill', 0)
        paths = scope_paths(self.budget.path)
        for job_id, path in paths.items():
            if self.stop.is_set():
                return paths
            try:
                self.inspect(job_id, path, sources, now)
            except GONE:
                continue
            except jobq.INTERNAL_ERRORS as exc:
                jobq.message(f'[guard] {path.name} 작업의 상태를 확인하지 못했습니다. ({exc})')
                try:
                    if jobq.auto_frozen(path):
                        (path / 'cgroup.freeze').write_text('0')
                except OSError:
                    pass
        oom = jobq.counters(events, ('oom_kill',), optional=True).get('oom_kill', 0)
        increase = oom > (self.slice_oom if self.slice_oom is not None else before)
        self.slice_oom = oom
        if increase:
            # A scope can be collected during inspection, after the initial directory read.
            paths = scope_paths(self.budget.path)
        for job_id in self.jobs.keys() - paths.keys():
            self.finish(job_id, now, increase)
        return paths

    def inspect(self, job_id, path, sources, now):
        job = self.jobs.get(job_id)
        if job is not None:
            job.safe = False
        members = scope_members(path, self.agents)
        if job is None:
            if not members:
                return
            proc, _, info = min(members.values(), key=lambda item: (item[0].start, item[0].pid))
            cap_text = (path / 'memory.max').read_text().strip()
            cap = self.settings.max if cap_text == 'max' else int(cap_text)
            source = self.destination({}, members, sources)
            job = self.jobs[job_id] = AutoJob(metadata(proc, info, path, cap, source))
        row = job.ticket
        rescued = self.evacuate(row, path, members, sources)
        frozen = jobq.auto_frozen(path)
        if frozen is None:
            return
        safe = bool(members) and not rescued and all(info is not None and not info.protected
                                                     for _, _, info in members.values())
        if frozen and not safe:
            (path / 'cgroup.freeze').write_text('0')
            frozen = False
        used = jobq.cgroup_used(path)
        oom = jobq.counters(path / 'memory.events', ('oom_kill',), optional=True).get('oom_kill', 0)
        if path.is_dir():
            job.last_usage = used
        paused_at = row.get('paused_at')
        values = dict(peak=max(row['peak'], used), oom=bool(row.get('oom') or oom))
        if frozen and paused_at is None:
            values.update(paused_at=now, paused=True)
        elif not frozen and paused_at is not None:
            values.update(paused_at=None, paused_seconds=row.get('paused_seconds', 0) + max(0, now - paused_at))
        self.update(job, **values)
        job.safe = safe

    def enroll(self, source, procs, identities, root, members, cap):
        proc = procs[root]
        job_id = os.urandom(6).hex()
        while job_id in self.jobs or self.state.path(job_id).exists():
            job_id = os.urandom(6).hex()
        path = self.budget.path / jobq.auto_scope(job_id)
        job = AutoJob(metadata(proc, identities[root], path, cap, source))

        def recheck():
            fresh = proc_stat(root)
            if fresh != proc:
                raise ProcessLookupError(root)
            current = identity(fresh, self.agents)
            if (current is None or current.protected or current != identities[root]
                    or proc_stat(root) != fresh or proc_group(fresh) != source):
                raise ProcessLookupError(root)

        self.flush(job)  # preserves the original cgroup if the daemon dies during enrollment
        try:
            jobq.start_scope(path.name, root, self.budget.name, cap,
                             f"jobq auto: {job.ticket['label']}", before_start=recheck)
            deadline = time.monotonic() + 1
            while proc_group(proc) != path:
                if proc_stat(root) != proc or time.monotonic() >= deadline:
                    raise ProcessLookupError(root)
                time.sleep(0.01)
        except jobq.INTERNAL_ERRORS:
            if path.exists():
                self.jobs[job_id] = job
            else:
                self.ticket_path(job_id).unlink(missing_ok=True)
            raise
        self.jobs[job_id] = job
        moved = {root}
        for pid in members[1:]:
            child = procs[pid]
            if child.ppid in moved and self.move_member(child, source, path, parent=procs[child.ppid]):
                moved.add(pid)
        # Children forked before the parent moved may still be in the source. Resolve their
        # current ancestry across the two cgroups, without crossing a protected boundary.
        for _ in range(2):
            scoped = scope_members(path, self.agents)
            if root not in scoped or scoped[root][0] != proc:
                break
            remaining = {pid: proc for pid in source_pids(source) - scoped.keys()
                         if (proc := proc_stat(pid)) is not None}
            all_procs = {**remaining, **{pid: row[0] for pid, row in scoped.items()}}
            children = child_map(all_procs)
            pending = [root]
            added = False
            for parent in pending:
                if parent in scoped and (scoped[parent][2] is None or scoped[parent][2].protected):
                    continue
                for pid in children.get(parent, ()):
                    if pid in scoped:
                        pending.append(pid)
                    elif self.move_member(remaining[pid], source, path, parent=all_procs[parent]):
                        pending.append(pid)
                        added = True
            if not added:
                break
        return path

    def capture(self, sources, paths, now):
        self.failures = {key: entry for key, entry in self.failures.items() if now < entry[0] + 60}
        cap = None
        for source in sorted(sources):
            if self.stop.is_set():
                return
            try:
                sample = sample_source(source_pids(source) - {os.getpid()}, self.agents, self.settings.enroll)
            except OSError:
                continue
            if sample is None:
                continue
            procs, _, identities = sample
            for root, members in capture_plans(sample, self.settings.enroll):
                if self.stop.is_set():
                    return
                proc = procs[root]
                if not self.retry_ready(proc, now):
                    continue
                if cap is None:
                    cap = min(self.settings.max, self.budget.limits()['slice_max'])
                    if cap <= 0:
                        return
                try:
                    path = self.enroll(source, procs, identities, root, members, cap)
                    paths[jobq.AUTO_SCOPE.fullmatch(path.name)[1]] = path
                    self.failures.pop((root, proc.start), None)
                except jobq.INTERNAL_ERRORS as exc:
                    self.failed(proc, exc)

    def pausable(self, job, path, sockets, now):
        if not job.safe or now < job.no_pause_until:
            return False
        try:
            members = scope_members(path, self.agents)
            allowed = (bool(members) and not any(keep_running(info, self.keep) for _, _, info in members.values())
                       and not any(sockets.has_endpoint(proc) for proc, _, _ in members.values()))
        except (*jobq.INTERNAL_ERRORS, IndexError, StopIteration):
            allowed = False
        if not allowed:
            job.no_pause_until = now + 5
        return allowed

    def schedule(self, paths, clock, now):
        available = jobq.counters(Path(os.environ.get('JOBQ_MEMINFO', '/proc/meminfo')),
                                  ('MemAvailable',)).get('MemAvailable')
        available = available * 1024 if available is not None else None
        pause = available is not None and available < self.settings.pause_below
        resume = available is not None and available > self.settings.resume_above
        if not self.jobs or not (pause or any(job.ticket.get('paused_at') is not None for job in self.jobs.values())):
            return
        with self.state.locked():
            queued = any(row['state'] == 'running' for row in self.state.tickets())
            paused, running = [], []
            sockets = SocketCheck()
            for job_id, job in self.jobs.items():
                path = paths.get(job_id)
                if path is None:
                    continue
                frozen = jobq.auto_frozen(path)
                if frozen is True:
                    paused.append((job, path))
                elif frozen is False and self.pausable(job, path, sockets, clock):
                    running.append((job, path))
            others = bool(running or queued)
            if paused and (not others or clock >= self.last_thaw + 2):
                eligible = []
                for job, path in paused:
                    since = job.ticket.get('paused_at')
                    expired = since is not None and now >= since + self.settings.pause_limit
                    if not others or resume or expired:
                        eligible.append((job, path, since, expired))
                if eligible:
                    job, path, since, expired = min(eligible, key=lambda item: item[0].ticket['starttime'])
                    (path / 'cgroup.freeze').write_text('0')
                    self.last_thaw = clock
                    self.update(job, paused_at=None,
                                cooldown_until=now + self.settings.pause_limit if expired else 0,
                                paused_seconds=job.ticket.get('paused_seconds', 0) + max(0, now - (since or now)))
                    return
            if pause and len(running) + queued > 1:
                for job, path in sorted(running, key=lambda item: item[0].ticket['starttime'], reverse=True):
                    if now >= job.ticket.get('cooldown_until', 0):
                        # Fresh membership check immediately before a scope-wide freeze. Do not
                        # cache a positive eligibility result across ticks (exec/fork can change it).
                        if not self.pausable(job, path, sockets, clock):
                            continue
                        (path / 'cgroup.freeze').write_text('1')
                        self.update(job, paused_at=now, paused=True)
                        break

    def tick(self):
        clock, now = time.monotonic(), time.time()
        sources = self.sources.paths(clock)
        paths = self.reconcile(sources, now)
        self.capture(sources, paths, clock)
        if not self.stop.is_set():
            self.schedule(paths, clock, now)


def run(state, budget):
    state.auto.mkdir(mode=0o700, parents=True, exist_ok=True)
    with state.guard_lock.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        try:
            guard = Guard(state, budget, stop)
            while not stop.is_set():
                start = time.monotonic()
                try:
                    guard.tick()
                except jobq.INTERNAL_ERRORS as exc:
                    jobq.message(f'[guard] 작업을 확인하지 못했습니다. ({exc})')
                stop.wait(max(0, guard.settings.interval - (time.monotonic() - start)))
        finally:
            thaw_all(budget.path, state)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'thaw'))
    args = parser.parse_args()
    try:
        budget = jobq.Budget(jobq.cgroup_paths())
        state = jobq.State()
        if args.action == 'thaw':
            thaw(state, budget.path)
            return 0
        return run(state, budget)
    except jobq.INTERNAL_ERRORS as exc:
        jobq.message(f'[guard] 자동 감시 요청을 처리하지 못했습니다. ({exc})')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
