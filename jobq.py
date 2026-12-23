#!/usr/bin/python3
import argparse
import ctypes
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

try:
    import tomllib
except ImportError:
    tomllib = None

MIB = 1024**2
GIB = 1024 * MIB
CGROUP = Path('/sys/fs/cgroup')
PLUGIN = 'zerodice0.job-queue'
DEFAULT_TOOLS = {
    'cargo': (3 * GIB, 8 * GIB), 'zig': (3 * GIB, 8 * GIB),
    'blender': (2 * GIB, 6 * GIB), 'bun': (GIB, 4 * GIB),
    'npm': (GIB, 4 * GIB),
}
ACTIVE = ('starting', 'running')
SETTLED_SECONDS = 600
LOG_BYTES = 4 * MIB
OUTCOMES = ('done', 'timeout', 'cancelled', 'killed', 'auto')
AUTO_SCOPE = re.compile(r'jobq-auto-([0-9a-f]{12})\.scope')
SIGNALS = (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)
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


def setting(value, name, default):
    return os.environ.get(name, default) if value is None else value


def cgroup_paths():
    return [Path(line.split(':', 2)[2]) for line in Path('/proc/self/cgroup').read_text().splitlines()]


def process_start(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
        return None if fields[0] in (b'Z', b'X') else int(fields[19])
    except (FileNotFoundError, ProcessLookupError):
        return None


def optional_text(path):
    try:
        return path.read_text()
    except FileNotFoundError:
        return None


def counters(path, keys, optional=False):
    try:
        with path.open() as source:
            values = {}
            for line in source:
                parts = line.split()
                if parts and (key := parts[0].rstrip(':')) in keys:
                    values[key] = int(parts[1])
                    if len(values) == len(keys):
                        break
            return values
    except FileNotFoundError:
        if not optional:
            raise
        return {}


def cgroup_used(path, swap=True):
    usage = counters(path / 'memory.stat', ('anon', 'shmem'), optional=True)
    swapped = optional_text(path / 'memory.swap.current') if swap else None
    return usage.get('anon', 0) + usage.get('shmem', 0) + (int(swapped) if swapped else 0)


def load_json(path, default):
    try:
        raw = optional_text(path)
        data = json.loads(raw) if raw is not None else default
        return data if isinstance(data, type(default)) else default
    except (ValueError, RecursionError):
        return default


def save_json(path, value):
    temp = path.parent / '.write.tmp'
    with temp.open('w', encoding='utf-8') as dest:
        json.dump(value, dest, ensure_ascii=True, separators=(',', ':'))
    temp.replace(path)


def valid_ticket(job, job_id):
    return (
        job.get('id') == job_id and job.get('state') in (*ACTIVE, 'waiting')
        and all(isinstance(job.get(key), str) for key in ('label', 'command', 'cwd', 'pane'))
        and all(type(job.get(key)) is int for key in ('pid', 'starttime', 'est', 'max', 'priority'))
        and job['pid'] > 0 and job['starttime'] > 0 and 0 <= job['est'] <= job['max']
        and valid_time(job.get('enqueued'))
        and type(job.get('cancelled', False)) is bool
        and (job['state'] != 'running' or (
            valid_time(job.get('started')) and type(job.get('scoped')) is bool
            and type(job.get('peak')) is int and job['peak'] >= 0
        ))
    )


def valid_time(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def auto_scope(job_id):
    return f'jobq-auto-{job_id}.scope'


def auto_frozen(path):
    value = optional_text(path / 'cgroup.freeze')
    return None if value is None else value.strip() == '1'


def valid_auto(job, job_id):
    return (job.get('id') == job_id and AUTO_SCOPE.fullmatch(auto_scope(job_id)) is not None
            and all(isinstance(job.get(key), str) for key in ('label', 'command', 'cwd', 'pane'))
            and all(type(job.get(key)) is int for key in ('pid', 'starttime', 'max', 'peak'))
            and job['pid'] > 0 and job['starttime'] > 0 and job['max'] > 0 and job['peak'] >= 0
            and valid_time(job.get('started'))
            and (job.get('paused_at') is None or valid_time(job['paused_at'])))


class State:
    def __init__(self):
        self.root = Path(os.environ.get('JOBQ_STATE_DIR') or
                         Path.home() / '.local/state/herdr/plugins' / PLUGIN).expanduser()
        self.jobs = self.root / 'jobs'
        self.auto = self.root / 'auto'
        self.guard_lock = self.root / 'guard.lock'
        self.history = self.root / 'history.json'
        self.recent = self.root / 'recent.json'
        self.log = self.root / 'log.jsonl'

    @contextmanager
    def locked(self):
        self.jobs.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def path(self, job_id):
        return self.jobs / f'{job_id}.json'

    def tickets(self):
        jobs = []
        for path in self.jobs.glob('*.json'):
            job = load_json(path, {})
            valid = valid_ticket(job, path.stem)
            if valid and process_start(job['pid']) == job['starttime']:
                jobs.append(job)
                continue
            path.unlink(missing_ok=True)
            if valid:
                # Only a killed runner leaves its ticket; when it died is unknown.
                self.append(job, 'killed')
        return jobs

    def append(self, job, outcome, **extra):
        """Add one finished job to the log that ``stats`` reads. Call it with the lock held."""
        entry = dict(ended_at=time.time(), outcome=outcome, state=job['state'], tool=job.get('tool', ''),
                     label=job['label'], command=job['command'][:200], cwd=job['cwd'], est=job['est'],
                     est_from=job.get('est_from', ''), max=job['max'], **extra)
        try:
            if self.log.exists() and self.log.stat().st_size > LOG_BYTES:
                self.log.replace(self.log.with_suffix('.old.jsonl'))
            with self.log.open('a', encoding='utf-8') as dest:
                dest.write(json.dumps(entry, separators=(',', ':')) + '\n')
        except OSError:
            pass  # statistics must never stop a job

    def entries(self, since):
        for path in (self.log.with_suffix('.old.jsonl'), self.log):
            for line in (optional_text(path) or '').splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(entry, dict) and entry.get('outcome') in OUTCOMES
                        and valid_time(entry.get('ended_at')) and entry['ended_at'] >= since):
                    yield entry

    def paused(self):
        return (self.root / 'paused').exists()

    def guard_running(self):
        try:
            with self.guard_lock.open('rb') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
        except FileNotFoundError:
            pass
        return False

    def auto_tickets(self):
        for path in self.auto.glob('*.json'):
            job = load_json(path, {})
            if valid_auto(job, path.stem):
                yield job

    def record(self, result, key, history_peak):
        if history_peak is not None:
            history = load_json(self.history, {})
            peaks = peaks_for(history.pop(key, []))
            history[key] = (peaks + [history_peak])[-5:]
            for old_key in list(history)[:-500]:
                del history[old_key]
            save_json(self.history, history)
        old = load_json(self.recent, [])
        save_json(self.recent, [result, *old[:49]])


def peaks_for(value):
    return [v for v in value[-5:] if type(v) is int and v >= 0] if isinstance(value, list) else []


def waiting_jobs(jobs):
    return sorted((j for j in jobs if j['state'] == 'waiting' and not j.get('cancelled')),
                  key=lambda j: (j['priority'], j['enqueued'], j['id']))


def scope_name(job):
    return f"jobq-{job['id']}.scope"


def subject(tool, args):
    """Name what a command works on; jobs with the same subject share their past peaks."""
    if tool == 'blender':
        blend = next((arg for arg in args if arg.endswith('.blend')), '')
        script = next((args[i + 1] for i, arg in enumerate(args[:-1])
                       if arg in ('-P', '--python', '--python-expr', '--python-text')), '')
        return ' '.join(filter(None, (blend, script)))
    return next((arg for arg in args if not arg.startswith('-')), '')


class Budget:
    def __init__(self, groups):
        config_path = Path(os.environ.get('JOBQ_CONFIG') or
                           Path.home() / '.config/herdr/plugins/config' / PLUGIN / 'config.toml').expanduser()
        self.config = {}
        if tomllib is not None:
            try:
                with config_path.open('rb') as source:
                    self.config = tomllib.load(source)
            except FileNotFoundError:
                pass
        self.reserve = size(self.config.get('host_reserve', '2G'))
        self.small = size(self.config.get('small', '512M'))
        self.swap_limit = number(self.config.get('swap_limit', 75), '스왑 사용률 한도')
        if self.swap_limit > 100:
            raise ValueError('스왑 사용률 한도는 0~100이어야 합니다.')
        name = os.environ.get('JOBQ_SLICE') or self.config.get('slice', 'herdr-jobs.slice')
        if not isinstance(name, str) or not name.endswith('.slice') or '/' in name:
            raise ValueError(f'슬라이스 이름이 올바르지 않습니다: {name}')
        self.name = name
        self.configured_max = None
        uid = os.getuid()
        manager = f'user@{uid}.service'
        self.path = CGROUP / 'user.slice' / f'user-{uid}.slice' / manager
        for group in groups:
            if name in group.parts:
                self.path = CGROUP.joinpath(*group.parts[1:group.parts.index(name) + 1])
                return
            if manager in group.parts:
                self.path = CGROUP.joinpath(*group.parts[1:group.parts.index(manager) + 1])
        if name != '-.slice':
            parts = name[:-6].split('-')
            for length in range(1, len(parts) + 1):
                self.path /= '-'.join(parts[:length]) + '.slice'

    def limits(self):
        mem = counters(Path(os.environ.get('JOBQ_MEMINFO', '/proc/meminfo')),
                       ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree'))
        if not mem.get('MemTotal') or 'MemAvailable' not in mem:
            raise ValueError('시스템 메모리 정보를 읽을 수 없습니다.')
        total = mem['MemTotal'] * 1024
        limit = optional_text(self.path / 'memory.max')
        if limit is None:
            if self.configured_max is None:
                self.configured_max = subprocess.run(
                    ['systemctl', '--user', 'show', self.name, '-p', 'MemoryMax', '--value'],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2, check=True,
                ).stdout.strip()
            limit = self.configured_max
        maximum = total if limit.strip() in ('infinity', 'max') else size(limit.strip())
        swap_total = mem.get('SwapTotal', 0)
        return {
            'total': total, 'available': mem['MemAvailable'] * 1024, 'host_reserve': self.reserve,
            'swap_total': swap_total * 1024, 'swap_used': max(0, swap_total - mem.get('SwapFree', 0)) * 1024,
            'slice_max': maximum, 'slice_used': cgroup_used(self.path, swap=False),
        }

    def measure(self, jobs, memory):
        current = {}
        growth = 0
        for job in jobs:
            if job['state'] not in ACTIVE:
                continue
            used = cgroup_used(self.path / scope_name(job)) if job.get('scoped') else 0
            current[job['id']] = used
            expected = job['est']
            # Long-lived jobs (dev servers) stop reserving memory they never used.
            if job['state'] == 'running' and time.time() - job['started'] > SETTLED_SECONDS:
                expected = min(expected, job['peak'] * 6 // 5)
            growth += max(0, expected - used)
        memory['growth'] = growth
        memory['admittable'] = max(0, min(memory['available'] - self.reserve,
                                           memory['slice_max'] - memory['slice_used']) - growth)
        return current

    def reason(self, job, position, paused, memory):
        if paused:
            return '대기열이 일시 정지되어 있습니다.'
        if position > 1 and job['est'] > self.small:
            return '앞선 작업이 대기 중입니다.'
        if job['est'] > memory['admittable']:
            return '사용할 수 있는 메모리가 부족합니다.'
        if (memory['swap_total'] > 0
                and memory['swap_used'] * 100 >= self.swap_limit * memory['swap_total']
                and (memory['available'] - memory['growth'] - job['est']) * 10 < 3 * memory['total']):
            return '스왑 사용량이 높고 남은 메모리가 부족합니다.'
        return ''

    def tool_sizes(self, tool, args, history, slice_max):
        tools = self.config.get('tools', {})
        if not isinstance(tools, dict) or not isinstance(tools.get(tool, {}), dict):
            raise ValueError('도구 설정은 TOML 테이블이어야 합니다.')
        est_default, max_default = DEFAULT_TOOLS.get(tool, (2 * GIB, 6 * GIB))
        tool_config = tools.get(tool, {})
        est_default = size(tool_config.get('est', est_default))
        max_default = size(tool_config.get('max', max_default))
        estimate = max(256 * MIB, max(history) * 6 // 5) if history else est_default
        given = setting(args.est, 'JOBQ_EST', None)
        source = 'given' if given is not None else 'history' if history else 'default'
        estimate = estimate if given is None else size(given)
        cap = min(slice_max, size(setting(args.max, 'JOBQ_MAX', max(max_default, estimate * 3 // 2))))
        if not estimate or not cap:
            raise ValueError('메모리 예상량과 상한은 0보다 커야 합니다.')
        return min(estimate, cap, slice_max * 4 // 5), cap, source


def snapshot():
    state = State()
    budget = Budget(cgroup_paths())
    with state.locked():
        jobs = state.tickets()
        paused = state.paused()
        memory = budget.limits()
        current = budget.measure(jobs, memory)
        now = time.time()
        running, waiting, other = [], [], []
        active_units = set()
        public = ('id', 'label', 'command', 'cwd', 'pane', 'pid', 'est', 'max')
        for job in jobs:
            if job['state'] not in ACTIVE:
                continue
            used = current[job['id']]
            active_units.add(scope_name(job))
            running.append(dict(((name, job[name]) for name in public), current=used,
                                peak=max(job['peak'], used) if job['state'] == 'running' else 0,
                                elapsed=max(0, now - job['started']) if job['state'] == 'running' else 0))
        for job in state.auto_tickets():
            name = auto_scope(job['id'])
            path = budget.path / name
            frozen = auto_frozen(path)
            if frozen is not None:
                used = cgroup_used(path)
                running.append(dict(((key, job[key]) for key in public if key != 'est'),
                                    auto=True, paused=frozen, est=job['max'], current=used,
                                    peak=max(job['peak'], used), elapsed=max(0, now - job['started'])))
        for position, job in enumerate(waiting_jobs(jobs), 1):
            waiting.append(dict(((name, job[name]) for name in public), position=position,
                                waited=max(0, now - job['enqueued']),
                                reason=budget.reason(job, position, paused, memory)))
        try:
            for entry in sorted(budget.path.iterdir()):
                if (entry.name not in active_units and not AUTO_SCOPE.fullmatch(entry.name)
                        and entry.suffix in ('.scope', '.service', '.slice')
                        and entry.is_dir()):
                    other.append({'unit': entry.name, 'current': cgroup_used(entry)})
        except FileNotFoundError:
            pass
        recent = [row for row in load_json(state.recent, [])[:50] if valid_result(row)]
    return {'version': 1, 'paused': paused, 'memory': memory, 'running': running,
            'waiting': waiting, 'other_units': other, 'recent': recent,
            'guard': {'running': state.guard_running()}}


def valid_result(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(key), str) for key in ('label', 'command', 'cwd'))
            and type(row.get('peak')) is int and row['peak'] >= 0
            and 'rc' in row and (row['rc'] is None or type(row['rc']) is int)
            and type(row.get('oom')) is bool and valid_time(row.get('seconds')) and valid_time(row.get('ended_at')))


def statistics(days):
    """Summarize the log: how often jobs waited, for how long, and how good the estimates were."""
    entries = list(State().entries(time.time() - days * 86400))
    automatic = [e for e in entries if e['outcome'] == 'auto']
    count = {name: sum(1 for e in entries if e['outcome'] == name) for name in OUTCOMES if name != 'auto'}
    waits = sorted(e['waited'] for e in entries if e['outcome'] != 'auto'
                   and e.get('blocked') is True and valid_time(e.get('waited')))
    done = [e for e in entries if e['outcome'] == 'done']
    ratios = {}
    for entry in done:
        # A run of a second or less is sampled too rarely to say anything about its peak.
        if (valid_time(entry.get('seconds')) and entry['seconds'] > 1 and type(entry.get('peak')) is int
                and entry['peak'] > 0 and type(entry.get('est')) is int and entry['est'] > 0):
            ratios.setdefault(entry.get('est_from'), []).append(entry['peak'] / entry['est'])
    return {
        'version': 1, 'days': days, 'since': min((e['ended_at'] for e in entries), default=None),
        'jobs': len(entries) - len(automatic), **count, 'oom': sum(1 for e in done if e.get('oom') is True),
        'auto': len(automatic), 'auto_oom': sum(1 for e in automatic if e.get('oom') is True),
        'auto_paused': sum(1 for e in automatic if e.get('paused') is True),
        'auto_paused_seconds': sum(e['paused_seconds'] for e in automatic if valid_time(e.get('paused_seconds'))),
        'waited': len(waits), 'wait_total': sum(waits),
        'wait_median': waits[len(waits) // 2] if waits else 0, 'wait_max': waits[-1] if waits else 0,
        'estimates': {str(name): {
            'jobs': len(values), 'median': sorted(values)[len(values) // 2],
            'over': sum(1 for v in values if v > 1), 'under_half': sum(1 for v in values if v < 0.5),
        } for name, values in ratios.items()},
    }


def cancel(job_id):
    state = State()
    with state.locked():
        job = next((j for j in state.tickets() if j['id'] == job_id), None)
        if job is None:
            if not AUTO_SCOPE.fullmatch(auto_scope(job_id)):
                return False
            auto = load_json(state.auto / f'{job_id}.json', {})
            if not valid_auto(auto, job_id):
                return False
            from guard import cancel_auto
            return cancel_auto(auto, Budget(cgroup_paths()))
        if job.get('cancelled'):
            return False
        if job['state'] != 'running':
            job['cancelled'] = True
            save_json(state.path(job_id), job)
            return True
    if job['scoped']:
        return stop_scope(scope_name(job))
    try:
        with_pidfd = hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal')
        if with_pidfd:
            fd = os.pidfd_open(job['pid'])
            try:
                if process_start(job['pid']) != job['starttime']:
                    return False
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            finally:
                os.close(fd)
        else:
            if process_start(job['pid']) != job['starttime']:
                return False
            os.kill(job['pid'], signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False


def stop_scope(name):
    return subprocess.run(['systemctl', '--user', 'stop', '--no-block', name],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3).returncode == 0


def promote(job_id):
    state = State()
    with state.locked():
        waiting = waiting_jobs(state.tickets())
        job = next((job for job in waiting if job['id'] == job_id), None)
        if job is None:
            return False
        job['priority'] = min(0, waiting[0]['priority']) - 1
        save_json(state.path(job_id), job)
        return True


def set_paused(paused):
    state = State()
    with state.locked():
        flag = state.root / 'paused'
        if paused:
            flag.touch()
        else:
            flag.unlink(missing_ok=True)


def claim(state, path, job, budget, wait):
    since = time.monotonic()
    job['blocked'] = False
    deadline = since + wait
    next_notice = since + 2
    reason = None
    while True:
        with state.locked():
            jobs = state.tickets()
            ticket = next((j for j in jobs if j['id'] == job['id']), None)
            if ticket is None:
                raise ValueError('대기열에서 작업을 찾을 수 없습니다.')
            if ticket.get('cancelled'):
                path.unlink()
                state.append(job, 'cancelled', blocked=job['blocked'], waited=time.monotonic() - since)
                message('대기 중인 작업을 취소했습니다. 명령은 실행하지 않았습니다.')
                return 130
            if reason is not None and time.monotonic() >= deadline:
                path.unlink()
                state.append(job, 'timeout', blocked=True, waited=time.monotonic() - since, reason=reason)
                break
            memory = budget.limits()
            budget.measure(jobs, memory)
            position = next(i for i, j in enumerate(waiting_jobs(jobs), 1) if j['id'] == job['id'])
            reason = budget.reason(job, position, state.paused(), memory)
            if not reason:
                job.update(state='starting', waited=time.monotonic() - since)
                save_json(path, job)
                return 0
            job['blocked'] = True
        now = time.monotonic()
        if next_notice <= now < deadline:
            message(f'대기 순번은 {position}번입니다. {human_size(job["est"])}가 필요하며 '
                    f'{human_size(memory["admittable"])}를 할당할 수 있습니다. {reason}')
            next_notice = now + 60
        if now < deadline:
            time.sleep(min(1, deadline - now))
    message(f'대기 시간이 끝났습니다. {reason} 명령은 실행하지 않았습니다. '
            '더 기다리려면 JOBQ_WAIT=<seconds>를 설정하고 도구의 실행 제한 시간도 늘리세요.')
    return 75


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


def move_to_scope(job, budget):
    name = scope_name(job)
    start_scope(name, job['pid'], budget.name, job['max'], f"jobq: {job['label'] or job['command']}")
    deadline = time.monotonic() + 3
    while True:
        for group in cgroup_paths():
            if name in group.parts and (budget.name in group.parts or budget.name == '-.slice'):
                return CGROUP / group.relative_to('/')
        if time.monotonic() >= deadline:
            raise RuntimeError('시간 안에 작업 스코프로 이동하지 못했습니다.')
        time.sleep(0.025)


def run_child(argv, state, path, job, key, budget, warn):
    child = None
    pending = []
    libc = ctypes.CDLL(None, use_errno=True)

    def forward(signum, frame):
        if child is None:
            pending.append(signum)
        else:
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

    def prepare_child():
        for sig in SIGNALS:
            signal.signal(sig, signal.SIG_DFL)
        if libc.prctl(1, int(signal.SIGTERM), 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            raise OSError(ctypes.get_errno(), 'prctl')
        if os.getppid() != job['pid']:
            os.kill(os.getpid(), signal.SIGTERM)

    def sample():
        nonlocal peak
        usage = cgroup_used(scope) if scope is not None else 0
        peak = max(peak, usage)
        return usage

    old = {sig: signal.signal(sig, forward if sig in (signal.SIGTERM, signal.SIGHUP) else signal.SIG_IGN)
           for sig in SIGNALS}
    try:
        try:
            scope = move_to_scope(job, budget)
        except INTERNAL_ERRORS:
            scope = None
        with state.locked():
            ticket = load_json(path, {})
            if ticket.get('cancelled'):
                state.append(job, 'cancelled', blocked=job['blocked'], waited=job['waited'])
                message('대기 중인 작업을 취소했습니다. 명령은 실행하지 않았습니다.')
                return 130
            job.update(state='running', started=time.time(), scoped=scope is not None, current=0, peak=0)
            save_json(path, job)
        if scope is None:
            warn('작업 스코프로 이동하지 못해 메모리 상한 없이 명령을 실행합니다.')
        start = time.monotonic()
        try:
            child = subprocess.Popen(argv, preexec_fn=prepare_child)
        except OSError as exc:
            if exc.filename is None:
                raise
            return exec_failure(argv, exc)
        for sig in pending:
            forward(sig, None)
        peak = 0
        next_update = start + 3
        try:
            while True:
                try:
                    rc = child.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    current = sample()
                    now = time.monotonic()
                    if now >= next_update and (peak != job['peak'] or current != job['current']):
                        job.update(peak=peak, current=current)
                        with state.locked():
                            save_json(path, job)
                        next_update = now + 3
        except INTERNAL_ERRORS:
            warn('실행 중인 작업의 메모리 사용량을 기록하지 못했습니다.')
            rc = child.wait()
        elapsed = time.monotonic() - start
        oom = False
        try:
            sample()
            if scope is not None:
                oom = counters(scope / 'memory.events', ('oom_kill',), optional=True).get('oom_kill', 0) > 0
        except INTERNAL_ERRORS:
            warn('작업의 최종 메모리 사용량을 읽지 못했습니다.')
        if oom:
            peak = max(peak, job['max'])  # sampling misses a fast climb to the cap
            message(f'작업이 메모리 상한({human_size(job["max"])})을 초과했습니다. 이 작업만 영향을 받았습니다. '
                    '상한을 높이려면 JOBQ_MAX=8G처럼 지정하세요.')
        rc = rc if rc >= 0 else 128 - rc
        result = dict(label=job['label'], command=job['command'], cwd=job['cwd'], peak=peak,
                      rc=rc, oom=oom, seconds=elapsed, ended_at=time.time())
        history_peak = job['max'] * 13 // 10 if oom else peak if elapsed > 1 and scope is not None else None
        try:
            with state.locked():
                state.record(result, key, history_peak)
                state.append(job, 'done', blocked=job['blocked'], waited=job['waited'], peak=peak,
                             rc=rc, oom=oom, seconds=elapsed)
        except INTERNAL_ERRORS:
            warn('완료한 작업의 실행 기록을 저장하지 못했습니다.')
        return rc
    except INTERNAL_ERRORS:
        if child is None:
            raise
        warn('실행한 작업의 대기열 상태를 기록하지 못했습니다.')
        rc = child.wait()
        return rc if rc >= 0 else 128 - rc
    finally:
        if child is not None and child.returncode is None:
            child.wait()
        for sig, handler in old.items():
            signal.signal(sig, handler)


def run(args):
    argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
    warned = False

    def warn(text):
        nonlocal warned
        if not warned:
            message(text)
            warned = True

    path = None
    try:
        if args.auto is not None and os.environ.get('HERDR_ENV') != '1':
            return execute(argv)
        groups = cgroup_paths()
        budget = Budget(groups)
        if any(budget.name in group.parts for group in groups):
            return execute(argv)
        state = State()
        wait = number(setting(args.wait, 'JOBQ_WAIT', budget.config.get('wait', 240)), '대기 시간')
        cwd = Path.cwd()
        project = next((p for p in (cwd, *cwd.parents) if (p / '.git').exists()), cwd)
        tool = args.auto if args.auto is not None else Path(argv[0]).name
        key = json.dumps([tool, subject(tool, argv[1:]), str(project)])
        pid = os.getpid()
        with state.locked():
            state.tickets()
            memory = budget.limits()
            peaks = peaks_for(load_json(state.history, {}).get(key, []))
            estimate, cap, source = budget.tool_sizes(tool, args, peaks, memory['slice_max'])
            job_id = os.urandom(6).hex()
            while state.path(job_id).exists():
                job_id = os.urandom(6).hex()
            path = state.path(job_id)
            job = dict(id=job_id, pid=pid, starttime=process_start(pid), enqueued=time.time(), priority=0,
                       state='waiting', tool=tool, est=estimate, est_from=source, max=cap, cwd=str(cwd),
                       pane=os.environ.get('HERDR_PANE_ID', ''), label=args.label or '',
                       command=shlex.join([tool, *argv[1:]]))
            save_json(path, job)
        rc = claim(state, path, job, budget, wait)
        if rc:
            return rc
        return run_child(argv, state, path, job, key, budget, warn)
    except KeyboardInterrupt:
        message('대기 중인 작업을 취소했습니다.')
        return 130
    except INTERNAL_ERRORS as exc:
        warn(f'대기열을 사용할 수 없어 명령을 바로 실행합니다. ({exc})')
    finally:
        if path is not None:
            try:
                with state.locked():
                    path.unlink(missing_ok=True)
            except OSError:
                warn('작업을 대기열에서 제거하지 못했습니다.')
    return execute(argv)


def message(text):
    try:
        print(f'[jobq] {text}', file=sys.stderr, flush=True)
    except OSError:
        pass


def exec_failure(argv, exc):
    message(f'명령을 실행하지 못했습니다: {argv[0]} ({exc.strerror or exc}).')
    return 127 if isinstance(exc, FileNotFoundError) else 126


def execute(argv):
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        return exec_failure(argv, exc)


def human_size(value):
    for unit, limit in (('G', GIB), ('M', MIB), ('K', 1024)):
        if value >= limit:
            return f'{value / limit:.1f}'.removesuffix('.0') + unit
    return f'{value}B'


def auto_prefix(job):
    if job.get('auto'):
        return '[자동·멈춤] ' if job.get('paused') else '[자동] '
    return ''


def show_status(data):
    memory = data['memory']
    print(f"대기열: {'일시 정지' if data['paused'] else '동작 중'} | "
          f"할당 가능: {human_size(memory['admittable'])} | "
          f"슬라이스: {human_size(memory['slice_used'])}/{human_size(memory['slice_max'])} | "
          f"스왑: {human_size(memory['swap_used'])}/{human_size(memory['swap_total'])} | "
          f"자동 감시: {'동작 중' if data['guard']['running'] else '꺼짐'}")
    if data['running'] or data['waiting']:
        print('상태\tID\t작업\t현재 / 필요\t경과\t대기 사유')
        for row in data['running']:
            cap = '≤' if row.get('auto') else ''
            print(f"실행\t{row['id']}\t{auto_prefix(row)}{row['label'] or row['command'][:60]}\t"
                  f"{human_size(row['current'])} / {cap}{human_size(row['est'])}\t{row['elapsed']:.0f}초")
        for row in data['waiting']:
            print(f"대기 {row['position']}\t{row['id']}\t{row['label'] or row['command'][:60]}\t- / {human_size(row['est'])}"
                  f"\t{row['waited']:.0f}초\t{row['reason']}")
    else:
        print('실행하거나 대기 중인 작업이 없습니다.')
    for row in data['other_units']:
        print(f"외부 유닛\t{row['unit']}\t{human_size(row['current'])}")


def show_statistics(data):
    if not data['jobs'] and not data['auto']:
        print(f"최근 {data['days']:g}일 동안 기록된 작업이 없습니다.")
        return
    since = time.strftime('%Y-%m-%d %H:%M', time.localtime(data['since']))
    print(f"최근 {data['days']:g}일의 작업 {data['jobs']}개 (첫 기록: {since})")
    print(f"완료 {data['done']} | 시간 초과 {data['timeout']} | 취소 {data['cancelled']} | "
          f"강제 종료 {data['killed']} | 상한 초과 {data['oom']}")
    print(f"메모리를 기다린 작업 {data['waited']}개 | 대기 합계 {data['wait_total']:.0f}초 | "
          f"중앙값 {data['wait_median']:.0f}초 | 최대 {data['wait_max']:.0f}초")
    print(f"자동 작업 {data['auto']}개 | 상한 초과 {data['auto_oom']}개 | "
          f"일시 정지 {data['auto_paused']}개 | 정지 합계 {data['auto_paused_seconds']:.0f}초")
    names = {'given': '직접 지정', 'history': '이전 기록', 'default': '기본값'}
    for name, row in data['estimates'].items():
        print(f"예상량({names.get(name, name)}) {row['jobs']}개 | 실제/예상 중앙값 {row['median']:.0%} | "
              f"예상 초과 {row['over']}개 | 예상의 절반 미만 {row['under_half']}개")


class Parser(argparse.ArgumentParser):
    def error(self, unused):
        message(f'명령 형식이 올바르지 않습니다. {self.prog} --help로 사용법을 확인하세요.')
        raise SystemExit(2)


def main():
    parser = Parser(prog='jobq', description='메모리에 여유가 생기면 대기 중인 명령을 실행합니다.', add_help=False)
    parser.add_argument('-h', '--help', action='help', help='사용법을 표시합니다.')
    commands = parser.add_subparsers(dest='operation', required=True, title='명령')
    runner = commands.add_parser('run', help='메모리 상한을 적용해 명령을 실행합니다.')
    runner.add_argument('--auto', metavar='도구')
    runner.add_argument('--est', metavar='예상량')
    runner.add_argument('--max', metavar='상한')
    runner.add_argument('--wait', metavar='초')
    runner.add_argument('--label', metavar='이름')
    runner.add_argument('argv', metavar='명령', nargs=argparse.REMAINDER)
    status = commands.add_parser('status', help='대기열 상태를 표시합니다.')
    status.add_argument('--json', action='store_true', help='상태를 JSON으로 표시합니다.')
    stats = commands.add_parser('stats', help='대기 시간과 예상 정확도를 요약합니다.')
    stats.add_argument('--days', type=float, default=7, metavar='일', help='요약할 기간입니다. 기본값은 7일입니다.')
    stats.add_argument('--json', action='store_true', help='요약을 JSON으로 표시합니다.')
    commands.add_parser('cancel', help='작업을 취소합니다.').add_argument('id', metavar='작업 ID')
    commands.add_parser('promote', help='대기 중인 작업을 맨 앞으로 이동합니다.').add_argument('id', metavar='작업 ID')
    commands.add_parser('pause', help='새 작업의 시작을 일시 정지합니다.')
    commands.add_parser('resume', help='새 작업의 시작을 허용합니다.')
    args = parser.parse_args()
    if args.operation == 'run':
        if not args.argv or args.argv == ['--']:
            runner.error('missing command')
        return run(args)
    try:
        if args.operation == 'status':
            data = snapshot()
            if args.json:
                print(json.dumps(data))
            else:
                show_status(data)
        elif args.operation == 'stats':
            data = statistics(number(args.days, '기간'))
            print(json.dumps(data)) if args.json else show_statistics(data)
        elif args.operation in ('pause', 'resume'):
            set_paused(args.operation == 'pause')
        elif not (cancel if args.operation == 'cancel' else promote)(args.id):
            message(f'지정한 작업에 요청을 적용하지 못했습니다: {args.id}')
            return 1
    except INTERNAL_ERRORS as exc:
        message(f'대기열 요청을 처리하지 못했습니다. ({exc})')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
