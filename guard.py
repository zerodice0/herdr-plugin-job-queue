#!/usr/bin/python3
"""Move heavy Herdr workloads that bypass jobq into capped systemd scopes."""

from collections import defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import signal
import threading
import time

import jobq

PROC = Path('/proc')
GONE = (FileNotFoundError, ProcessLookupError)
AGENTS = frozenset('omp pi codex claude gemini opencode cursor-agent copilot aider amp droid qwen agy herdr'.split())
SHELLS = frozenset(('sh', 'bash', 'dash', 'zsh', 'fish'))
AUTO_SCOPE = re.compile(r'jobq-auto-[0-9a-f]{12}\.scope')
RUNTIME = re.compile(r'(?:node(?:js)?|bun|deno|python(?:\d+(?:\.\d+)*)?)$')
SCRIPT_SUFFIX = re.compile(r'\.(?:[mc]?js|py)$')
MEMORY_FIELDS = (b'RssAnon:', b'RssShmem:', b'VmSwap:')
UID = os.getuid()


@dataclass(frozen=True)
class Settings:
    enroll: int = 300 * jobq.MIB
    max: int = 6 * jobq.GIB
    interval: float = 0.5
    agents: frozenset = frozenset()
    # Indexing a large Rust workspace needs more than the general cap.
    caps: dict = field(default_factory=lambda: {'rust-analyzer': 8 * jobq.GIB})

    @classmethod
    def read(cls, value):
        if not isinstance(value, dict):
            jobq.message('[guard] 자동 감시 설정은 TOML 테이블이어야 합니다. 기본값을 사용합니다.')
            return cls()
        result = {}
        for key, item in value.items():
            try:
                if key == 'agents':
                    if not isinstance(item, list) or not all(isinstance(s, str) and s.strip() for s in item):
                        raise ValueError
                    result[key] = frozenset(s.strip() for s in item)
                elif key == 'caps':
                    if not isinstance(item, dict):
                        raise ValueError
                    parsed = {name: jobq.size(cap) for name, cap in item.items()}
                    if not all(parsed.values()):
                        raise ValueError
                    result[key] = {**cls().caps, **parsed}
                elif key in ('enroll', 'max', 'interval'):
                    parsed = jobq.number(item, key) if key == 'interval' else jobq.size(item)
                    if not parsed:
                        raise ValueError
                    result[key] = parsed
            except (ValueError, OverflowError):
                jobq.message(f'[guard] {key} 설정이 올바르지 않아 기본값을 사용합니다.')
        return cls(**result)

    def cap(self, info):
        return max((cap for name, cap in self.caps.items() if name in info.names), default=self.max)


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
            return {Path(entry.path) for entry in entries
                    if AUTO_SCOPE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)}
    except FileNotFoundError:
        return set()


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
    label: str
    cwd: str
    cap: int
    source: Path = None
    used: int = 0
    oom: bool = False


def describe(proc, info, cap, source):
    argv = info.argv if info is not None else ()
    try:
        cwd = os.readlink(proc.path / 'cwd')
    except OSError:
        cwd = ''
    label = os.path.basename(argv[0]) if argv else proc.comm
    if RUNTIME.fullmatch(label) and (script := os.path.basename(script_argument(argv, label))):
        label += ' ' + script
    return AutoJob(label, cwd, cap, source)


class Guard:
    def __init__(self, config, stop):
        self.config, self.stop = config, stop
        self.settings = Settings.read(config.data.get('guard', {}))
        self.agents = AGENTS | self.settings.agents
        self.sources = Sources(config.path)
        self.jobs = {}
        self.failures = {}
        self.slice_oom = jobq.oom_kills(config.path)

    def finish(self, path, slice_killed):
        job = self.jobs.pop(path)
        # The scope is often gone before its own counter can be read.
        if job.oom or slice_killed and job.used * 4 >= job.cap:
            jobq.record_oom(f'[자동] {job.label}', job.cap, job.cwd)
            jobq.message(f'[guard] {job.label} 작업이 메모리 상한({jobq.human_size(job.cap)})을 초과해 종료됐습니다.')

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

    def destination(self, source, members, sources):
        if self.sources.allowed(source) and (source / 'cgroup.procs').exists():
            return source
        for proc, _, _ in members.values():
            parent = proc_stat(proc.ppid)
            if parent is not None and parent.start <= proc.start and (group := proc_group(parent)) in sources:
                return group
        if len(sources) == 1:
            return next(iter(sources))
        return None

    def evacuate(self, job, path, members, sources):
        agents = {pid for pid, (_, _, info) in members.items() if info is not None and info.agent}
        if not agents:
            return
        dest = self.destination(job.source, members, sources)
        if dest is None:
            return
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

    def reconcile(self, sources):
        for path in scope_paths(self.config.path):
            if self.stop.is_set():
                return
            try:
                self.inspect(path, sources)
            except GONE:
                continue
            except jobq.INTERNAL_ERRORS as exc:
                jobq.message(f'[guard] {path.name} 작업의 상태를 확인하지 못했습니다. ({exc})')
        killed = jobq.oom_kills(self.config.path)
        slice_killed, self.slice_oom = killed > self.slice_oom, killed
        for path in self.jobs.keys() - scope_paths(self.config.path):
            self.finish(path, slice_killed)

    def inspect(self, path, sources):
        job = self.jobs.get(path)
        members = scope_members(path, self.agents)
        if job is None:
            if not members:
                return
            proc, _, info = min(members.values(), key=lambda item: (item[0].start, item[0].pid))
            cap = (path / 'memory.max').read_text().strip()
            job = self.jobs[path] = describe(proc, info, self.settings.max if cap == 'max' else int(cap),
                                             self.destination(None, members, sources))
        self.evacuate(job, path, members, sources)
        used = jobq.cgroup_used(path)
        job.oom = job.oom or jobq.oom_kills(path) > 0
        if path.is_dir():
            job.used = used

    def enroll(self, source, procs, identities, root, members):
        proc = procs[root]
        path = self.config.path / f'jobq-auto-{os.urandom(6).hex()}.scope'
        job = describe(proc, identities[root], self.settings.cap(identities[root]), source)

        def recheck():
            fresh = proc_stat(root)
            if fresh != proc:
                raise ProcessLookupError(root)
            current = identity(fresh, self.agents)
            if (current is None or current.protected or current != identities[root]
                    or proc_stat(root) != fresh or proc_group(fresh) != source):
                raise ProcessLookupError(root)

        try:
            jobq.start_scope(path.name, root, self.config.slice, job.cap,
                             f'[자동] {job.label}', before_start=recheck)
            deadline = time.monotonic() + 1
            while proc_group(proc) != path:
                if proc_stat(root) != proc or time.monotonic() >= deadline:
                    raise ProcessLookupError(root)
                time.sleep(0.01)
        except jobq.INTERNAL_ERRORS:
            if path.exists():
                self.jobs[path] = job
            raise
        self.jobs[path] = job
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

    def capture(self, sources, now):
        self.failures = {key: entry for key, entry in self.failures.items() if now < entry[0] + 60}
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
                try:
                    self.enroll(source, procs, identities, root, members)
                    self.failures.pop((root, proc.start), None)
                except jobq.INTERNAL_ERRORS as exc:
                    self.failed(proc, exc)

    def tick(self):
        now = time.monotonic()
        sources = self.sources.paths(now)
        self.reconcile(sources)
        self.capture(sources, now)


def main():
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        guard = Guard(jobq.Config(jobq.cgroup_paths()), stop)
    except jobq.INTERNAL_ERRORS as exc:
        jobq.message(f'[guard] 자동 감시를 시작하지 못했습니다. ({exc})')
        return 1
    while not stop.is_set():
        start = time.monotonic()
        try:
            guard.tick()
        except jobq.INTERNAL_ERRORS as exc:
            jobq.message(f'[guard] 작업을 확인하지 못했습니다. ({exc})')
        stop.wait(max(0, guard.settings.interval - (time.monotonic() - start)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
