#!/usr/bin/python3
"""Herdr popup that shows and manages the job queue (curses, Korean UI)."""

import curses
import json
import locale
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
from functools import lru_cache

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REFRESH_SECONDS = 1.0
PANE_REFRESH_SECONDS = 5.0
PANE_TIMEOUT_SECONDS = 3.0
MESSAGE_SECONDS = 4.0
RECENT_LIMIT = 8
MIN_FLEX = 12

# Korean 2-set layout jamo for the same physical keys, so the popup works in Hangul mode.
HANGUL_KEYS = {"ㅓ": "j", "ㅏ": "k", "ㅌ": "x", "ㅅ": "t", "ㅔ": "p", "ㅂ": "q", "ㅛ": "y", "ㅜ": "n"}

UNSAFE_CELLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


@lru_cache(maxsize=1024)
def cell_width(char):
    code = ord(char)
    if code < 0xA0 or 0xD800 <= code <= 0xDFFF:
        return 1
    if 0x1160 <= code <= 0x11FF or 0xD7B0 <= code <= 0xD7FF:
        return 0
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def text_width(text):
    return len(text) if text.isascii() else sum(map(cell_width, text))


@lru_cache(maxsize=4096)
def fit(text, width):
    """Strip control characters, then truncate and pad to exactly ``width`` terminal cells."""
    if width <= 0:
        return ""
    text = UNSAFE_CELLS.sub(" ", text)
    size = text_width(text)
    if size <= width:
        return text + " " * (width - size)
    used = 0
    end = 0
    for char in text:
        w = cell_width(char)
        if used + w >= width:
            break
        end += 1
        used += w
    return text[:end] + "…" + " " * (width - 1 - used)


def s(value):
    return "" if value is None else str(value)


def num(value):
    try:
        return value if isinstance(value, (int, float)) and value == value else 0
    except Exception:
        return 0


def fmt_size(value):
    n = num(value)
    if n >= 1 << 30:
        return "%.1fG" % (n / (1 << 30))
    if n >= 1 << 20:
        return "%dM" % round(n / (1 << 20))
    if n > 0:
        return "%dK" % max(1, round(n / 1024))
    return "0"


def fmt_duration(value):
    sec = max(0, int(num(value)))
    if sec < 60:
        return "%d초" % sec
    if sec < 3600:
        return "%d분 %02d초" % (sec // 60, sec % 60)
    return "%d시간 %02d분" % (sec // 3600, sec % 3600 // 60)


def result_text(item):
    if item.get("oom"):
        return "OOM 종료(메모리 부족)"
    if item.get("rc") is None:
        return "종료"
    rc = int(num(item["rc"]))
    if rc == 0:
        return "성공"
    if rc > 128:
        return "신호 %d로 종료" % (rc - 128)
    return "실패 (코드 %d)" % rc


def layout(cols, width):
    """Join ``(text, width, drop)`` columns; a width of None is the flexible one.

    Columns with a drop rank are removed, lowest rank first, until the flexible column
    keeps at least MIN_FLEX cells.
    """
    cols = list(cols)
    while True:
        fixed = sum(c[1] for c in cols if c[1] is not None) + len(cols) - 1
        flex = width - fixed
        droppable = [i for i, c in enumerate(cols) if c[2]]
        if flex >= MIN_FLEX or not droppable:
            break
        del cols[min(droppable, key=lambda i: cols[i][2])]
    flex = max(flex, 1)
    return " ".join(fit(text, flex if w is None else w) for text, w, _ in cols)


def put(window, y, x, text, attr=0):
    if text:
        try:
            window.addstr(y, x, text, attr)
        except (curses.error, UnicodeError):
            pass  # writing the bottom-right cell raises after a successful write


def set_locale():
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    if "utf" not in (locale.getpreferredencoding(False) or "").lower():
        for name in ("C.UTF-8", "en_US.UTF-8"):
            try:
                locale.setlocale(locale.LC_ALL, name)
                return
            except locale.Error:
                continue


class PaneNames:
    """Maps pane ids to titles from ``herdr pane list``; a background thread keeps it fresh."""

    def __init__(self):
        self.names = {}
        self.version = 0
        self.wanted = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def want(self, wanted):
        if wanted and not self.wanted:
            self.wanted = True
            self._wake.set()
        elif not wanted:
            self.wanted = False

    def _run(self):
        while True:
            self._wake.wait(PANE_REFRESH_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                return
            if self.wanted:
                self._fetch()

    def _fetch(self):
        herdr = os.environ.get("HERDR_BIN_PATH") or "herdr"
        try:
            proc = subprocess.Popen(
                [herdr, "pane", "list"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            return
        try:
            out, _ = proc.communicate(timeout=PANE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.communicate(timeout=1)
            except Exception:
                pass
            return
        except Exception:
            return
        try:
            names = {}
            for pane in json.loads(out)["result"]["panes"]:
                pane_id = s(pane.get("pane_id"))
                if not pane_id:
                    continue
                cwd = s(pane.get("foreground_cwd")).rstrip("/")
                names[pane_id] = s(pane.get("title")).strip() or os.path.basename(cwd) or pane_id
        except Exception:
            return
        if names != self.names:
            self.names = names
            self.version += 1


class Queue:
    """UI state: the last snapshot, the selected job id and transient messages."""

    def __init__(self, names):
        import jobq

        self.jobq = jobq
        self.names = names
        self.snap = None
        self.error = ""
        self.sel_id = None
        self.sel_idx = 0
        self.scroll = 0
        self.confirm = None
        self.message = ("", False)
        self.message_until = 0.0
        self.body_height = 1
        self.colors = {}

    # state

    def say(self, text, error=False):
        self.message = (text, error)
        self.message_until = time.monotonic() + MESSAGE_SECONDS

    def jobs(self):
        snap = self.snap or {}
        running = [j for j in snap.get("running") or [] if isinstance(j, dict)]
        waiting = [j for j in snap.get("waiting") or [] if isinstance(j, dict)]
        waiting.sort(key=lambda j: num(j.get("position")))
        return running, waiting

    def job_ids(self):
        running, waiting = self.jobs()
        return [s(j.get("id")) for j in running + waiting]

    def find(self, job_id):
        running, waiting = self.jobs()
        for kind, group in (("running", running), ("waiting", waiting)):
            for job in group:
                if s(job.get("id")) == job_id:
                    return kind, job
        return None, None

    def fix_selection(self):
        ids = self.job_ids()
        if not ids:
            self.sel_id, self.sel_idx = None, 0
        elif self.sel_id in ids:
            self.sel_idx = ids.index(self.sel_id)
        else:
            self.sel_idx = min(self.sel_idx, len(ids) - 1)
            self.sel_id = ids[self.sel_idx]
        if self.confirm and self.confirm not in ids:
            self.confirm = None
            self.say("취소하려던 작업이 이미 끝났습니다.")

    def refresh(self):
        try:
            snap = self.jobq.snapshot()
            if not isinstance(snap, dict):
                raise TypeError("상태 형식이 올바르지 않습니다")
            self.snap, self.error = snap, ""
        except Exception as exc:
            self.error = "%s: %s" % (type(exc).__name__, exc) if str(exc) else type(exc).__name__
        try:
            self.fix_selection()
            running, waiting = self.jobs()
            self.names.want(any(s(j.get("pane")) for j in running + waiting))
        except Exception as exc:
            self.error = "%s: %s" % (type(exc).__name__, exc)

    def move(self, delta):
        ids = self.job_ids()
        if ids:
            self.sel_idx = max(0, min(len(ids) - 1, self.sel_idx + delta))
            self.sel_id = ids[self.sel_idx]

    # actions

    def act(self, fn, *args):
        try:
            return fn(*args), None
        except Exception as exc:
            return None, "%s: %s" % (type(exc).__name__, exc)

    def start_cancel(self):
        kind, job = self.find(self.sel_id)
        if job is None:
            self.say("취소할 작업이 없습니다.")
        else:
            self.confirm = self.sel_id

    def finish_cancel(self):
        job_id, self.confirm = self.confirm, None
        kind, _ = self.find(job_id)
        ok, err = self.act(self.jobq.cancel, job_id)
        if err:
            self.say("취소하지 못했습니다: " + err, True)
        elif not ok:
            self.say("이미 끝났거나 찾을 수 없는 작업입니다.")
        elif kind == "running":
            self.say("실행 중이던 작업을 중단했습니다.")
        else:
            self.say("대기 중이던 작업을 취소했습니다.")
        self.refresh()

    def promote(self):
        kind, job = self.find(self.sel_id)
        if job is None:
            self.say("맨 앞으로 옮길 작업이 없습니다.")
        elif kind != "waiting":
            self.say("이미 실행 중인 작업입니다. 대기 중인 작업만 옮길 수 있습니다.")
        else:
            ok, err = self.act(self.jobq.promote, self.sel_id)
            if err:
                self.say("옮기지 못했습니다: " + err, True)
            elif ok:
                self.say("대기열 맨 앞으로 옮겼습니다.")
            else:
                self.say("이미 시작됐거나 찾을 수 없는 작업입니다.")
            self.refresh()

    def toggle_pause(self):
        paused = bool((self.snap or {}).get("paused"))
        _, err = self.act(self.jobq.set_paused, not paused)
        if err:
            self.say("상태를 바꾸지 못했습니다: " + err, True)
        else:
            self.say("대기열을 다시 시작했습니다." if paused else "대기열을 일시 정지했습니다.")
        self.refresh()

    def handle(self, key):
        """Process one key; return True to close the popup."""
        if isinstance(key, str):
            key = HANGUL_KEYS.get(key, key)
            if len(key) == 1 and key.isascii():
                key = key.lower()
        if self.confirm:
            if key == "y":
                self.finish_cancel()
            else:
                self.confirm = None
                self.say("취소하지 않았습니다.")
            return False
        if key in ("q", "\x1b"):
            return True
        if key in ("j", curses.KEY_DOWN):
            self.move(1)
        elif key in ("k", curses.KEY_UP):
            self.move(-1)
        elif key == curses.KEY_NPAGE:
            self.move(max(1, self.body_height - 1))
        elif key == curses.KEY_PPAGE:
            self.move(-max(1, self.body_height - 1))
        elif key == curses.KEY_HOME:
            self.move(-len(self.job_ids()))
        elif key == curses.KEY_END:
            self.move(len(self.job_ids()))
        elif key == "x":
            self.start_cancel()
        elif key == "t":
            self.promote()
        elif key == "p":
            self.toggle_pause()
        return False

    # drawing

    def pane_label(self, pane):
        pane = s(pane)
        return self.names.names.get(pane) or pane or "-"

    def header(self, width, tall):
        snap = self.snap
        lines = []
        if snap is None:
            lines.append(("상태를 읽는 중입니다…", 0))
        else:
            mem = snap.get("memory") or {}
            slice_max = num(mem.get("slice_max"))
            first = "메모리 사용 가능 %s / %s · 지금 시작 가능 %s" % (
                fmt_size(mem.get("available")), fmt_size(mem.get("total")), fmt_size(mem.get("admittable")))
            second = "스왑 사용 %s / %s · 작업 영역 사용 %s / %s" % (
                fmt_size(mem.get("swap_used")), fmt_size(mem.get("swap_total")),
                fmt_size(mem.get("slice_used")), fmt_size(slice_max) if slice_max else "제한 없음")
            if tall:
                lines += [(first, 0), (second, 0)]
            else:
                lines.append((first + " · " + second, 0))
        if snap is not None and snap.get("paused"):
            lines.append(("일시 정지됨: 새 작업은 시작되지 않고 대기합니다. p 키로 다시 시작합니다.",
                          self.colors["warn"]))
        if self.error:
            stale = " (마지막으로 읽은 값을 표시 중)" if snap is not None else ""
            lines.append(("상태를 읽지 못했습니다: %s%s" % (self.error, stale), self.colors["err"]))
        return lines

    def body(self, width, gap):
        """Return ``(lines, selected line range)``; every line is a ``(text, attr)`` pair."""
        c = self.colors
        running, waiting = self.jobs()
        snap = self.snap or {}
        lines = []
        sel = None

        def spacer():
            if gap and lines:
                lines.append(("", 0))

        def head(cols):
            lines.append((fit("  " + layout(cols, width - 2), width), c["bold"]))

        def row(cols, job_id=None, attr=0, extra=None):
            nonlocal sel
            chosen = job_id is not None and job_id == self.sel_id
            line = fit(("> " if chosen else "  ") + layout(cols, width - 2), width)
            start = len(lines)
            lines.append((line, c["sel"] if chosen else attr))
            if extra:
                lines.append((fit("    " + extra, width), c["dim"]))
            if chosen:
                sel = (start, len(lines) - 1)

        if not running and not waiting:
            lines.append((fit("  실행 중이거나 대기 중인 작업이 없습니다.", width), c["dim"]))
        if running:
            spacer()
            head([("실행 중 (%d)" % len(running), None, 0), ("창", 16, 1),
                  ("현재 / 예상", 14, 2), ("경과", 9, 0)])
            for job in running:
                name = self.jobq.auto_prefix(job) + (s(job.get("label")) or s(job.get("command")))
                cap = "≤" if job.get("auto") else ""
                cols = [(name, None, 0),
                        (self.pane_label(job.get("pane")), 16, 1),
                        ("%s / %s%s" % (fmt_size(job.get("current")), cap, fmt_size(job.get("est"))), 14, 2),
                        (fmt_duration(job.get("elapsed")), 9, 0)]
                row(cols, s(job.get("id")))
        if waiting:
            spacer()
            head([("순번", 4, 0), ("대기 중 (%d)" % len(waiting), None, 0), ("창", 16, 1),
                  ("필요", 8, 3), ("대기", 9, 2)])
            for job in waiting:
                cols = [(s(int(num(job.get("position")))), 4, 0),
                        (s(job.get("label")) or s(job.get("command")), None, 0),
                        (self.pane_label(job.get("pane")), 16, 1),
                        (fmt_size(job.get("est")), 8, 3),
                        (fmt_duration(job.get("waited")), 9, 2)]
                reason = s(job.get("reason"))
                row(cols, s(job.get("id")), extra=("사유: " + reason) if reason else None)

        recent = [r for r in snap.get("recent") or [] if isinstance(r, dict)]
        recent.sort(key=lambda r: -num(r.get("ended_at")))
        recent = recent[:RECENT_LIMIT]
        if recent:
            spacer()
            head([("최근 (%d)" % len(recent), None, 0), ("최대 사용", 9, 3), ("결과", 22, 0),
                  ("소요", 9, 2), ("종료", 10, 1)])
            now = time.time()
            for item in recent:
                bad = bool(item.get("oom")) or int(num(item.get("rc"))) != 0
                ago = max(0, now - num(item.get("ended_at"))) if num(item.get("ended_at")) else 0
                cols = [(s(item.get("label")) or s(item.get("command")), None, 0),
                        (fmt_size(item.get("peak")), 9, 3),
                        (result_text(item), 22, 0),
                        (fmt_duration(item.get("seconds")), 9, 2),
                        (fmt_duration(ago) + " 전" if ago else "-", 10, 1)]
                row(cols, attr=c["err"] if bad else 0)

        others = [u for u in snap.get("other_units") or [] if isinstance(u, dict)]
        if others:
            spacer()
            total = sum(num(u.get("current")) for u in others)
            lines.append((fit("  대기열 밖에서 시작된 작업 영역 유닛 %d개가 %s를 쓰고 있습니다." % (
                len(others), fmt_size(total)), width), c["dim"]))
        return lines, sel

    def footer_status(self, width):
        c = self.colors
        if self.confirm:
            kind, job = self.find(self.confirm)
            name = s(job.get("label")) or s(job.get("command")) if job else ""
            if kind == "running":
                text = "실행 중인 작업을 중단합니다. 진행 중인 명령이 종료됩니다: %s  취소할까요? (y/n)" % name
            else:
                text = "대기 중인 작업을 취소합니다: %s  취소할까요? (y/n)" % name
            return fit(text, width), c["warn"]
        if self.message[0] and time.monotonic() < self.message_until:
            return fit(self.message[0], width), c["err"] if self.message[1] else c["bold"]
        kind, job = self.find(self.sel_id)
        if job is None:
            return fit("", width), 0
        ids = self.job_ids()
        text = "[%d/%d] %s  ·  %s" % (self.sel_idx + 1, len(ids), s(job.get("command")), s(job.get("cwd")))
        return fit(text, width), c["dim"]

    def footer_keys(self, width):
        paused = bool((self.snap or {}).get("paused"))
        pause = "재개" if paused else "일시정지"
        full = " j/k 이동  x 취소  t 맨 앞으로  p %s  q 닫기" % pause
        short = " j/k 이동 x 취소 t 앞으로 p %s q 닫기" % ("재개" if paused else "정지")
        return fit(full if text_width(full) <= width else short, width)

    def draw(self, win):
        win.erase()
        height, width = win.getmaxyx()
        header = self.header(width, height >= 10)
        body_h = height - len(header) - 2
        self.body_height = max(1, body_h)
        if width < 20 or body_h < 1:
            put(win, 0, 0, fit("창이 너무 작습니다.", width))
            if height > 1:
                put(win, 1, 0, fit("q: 닫기", width))
            win.refresh()
            return
        for y, (text, attr) in enumerate(header):
            put(win, y, 0, fit(text, width), attr)
        try:
            lines, sel = self.body(width, height >= 24)
        except Exception as exc:
            lines, sel = [(fit("화면을 구성하지 못했습니다: %s" % exc, width), self.colors["err"])], None
        if sel is not None:
            start, end = sel
            if self.sel_idx == 0:
                start = 0
            if start < self.scroll:
                self.scroll = start
            elif end >= self.scroll + body_h:
                self.scroll = end - body_h + 1
        self.scroll = max(0, min(self.scroll, len(lines) - body_h))
        for i, (text, attr) in enumerate(lines[self.scroll:self.scroll + body_h]):
            put(win, len(header) + i, 0, text, attr)
        status, attr = self.footer_status(width)
        put(win, height - 2, 0, status, attr)
        put(win, height - 1, 0, self.footer_keys(width), self.colors["dim"])
        win.refresh()


def init_colors():
    colors = {"bold": curses.A_BOLD, "dim": curses.A_DIM, "sel": curses.A_REVERSE,
              "warn": curses.A_REVERSE | curses.A_BOLD, "err": curses.A_BOLD}
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_RED, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
        colors["err"] |= curses.color_pair(1)
        colors["warn"] |= curses.color_pair(2)
    except curses.error:
        pass
    return colors


def serve(win, queue):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    win.keypad(True)
    queue.colors = init_colors()
    seen_names = -1
    next_refresh = 0.0
    dirty = True
    fast_errors = 0
    while True:
        now = time.monotonic()
        if now >= next_refresh:
            queue.refresh()
            next_refresh = time.monotonic() + REFRESH_SECONDS
            dirty = True
        if queue.names.version != seen_names:
            seen_names = queue.names.version
            dirty = True
        if dirty:
            queue.draw(win)
            dirty = False
        wait_ms = max(50, int((next_refresh - time.monotonic()) * 1000))
        win.timeout(wait_ms)
        started = time.monotonic()
        try:
            key = win.get_wch()
        except curses.error:
            # A closed terminal makes get_wch fail at once instead of waiting.
            fast_errors = fast_errors + 1 if time.monotonic() - started < 0.01 else 0
            if fast_errors >= 20:
                return
            continue
        fast_errors = 0
        dirty = True
        if key == curses.KEY_RESIZE:
            win.clear()
            continue
        if queue.handle(key):
            return


def fail(message):
    sys.stderr.write(message + "\n")
    if sys.stdin.isatty():
        sys.stderr.write("Enter 키를 누르면 닫힙니다.\n")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
    return 1


def main():
    os.environ.setdefault("ESCDELAY", "25")
    set_locale()
    try:
        curses.set_escdelay(25)
    except (AttributeError, curses.error):
        pass
    names = PaneNames()
    try:
        queue = Queue(names)
    except ImportError as exc:
        return fail("jobq.py를 불러오지 못했습니다: %s" % exc)
    names.start()
    try:
        curses.wrapper(serve, queue)
    except KeyboardInterrupt:
        return 0
    except Exception:
        return fail("작업 대기열 화면에서 오류가 발생했습니다.\n" + traceback.format_exc())
    finally:
        names.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
