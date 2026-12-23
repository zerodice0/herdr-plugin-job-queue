# Herdr Job Queue

[한국어](README.ko.md) · English

`zerodice0.job-queue` is a memory-based job queue for heavy build commands, plus a [Herdr](https://herdr.dev/) popup that shows and manages it.

## Why

When RAM and swap both pass 90%, `systemd-oomd` kills the whole Herdr server cgroup, and every pane with it. A few parallel `cargo`, `zig`, `blender`, `bun` or `npm` runs started by agents are enough to get there. This queue makes heavy commands wait until enough memory is free, then runs each one in its own capped transient systemd scope under `herdr-jobs.slice`. Agents themselves are never moved, limited or killed.

The queue works without the Herdr server and without a daemon: every hooked command calls `jobq.py` itself.

## How a job is admitted

1. The job has a memory estimate: `--est` or `JOBQ_EST` if given, otherwise 1.2 times the largest of the last five peaks of the same command in the same project, otherwise a default for the tool. Jobs up to `small` may pass larger waiting jobs.
2. The queue looks at the memory that is really available, subtracts `host_reserve`, and subtracts the memory the running jobs are still expected to grow by. What is left (and fits in the slice's limit) is what it can admit now.
3. While swap use is above `swap_limit` percent, a job starts only if at least 30% of the memory would stay available.
4. A job starts when its estimate fits. Otherwise it waits in order of arrival, up to the wait limit. You can move a waiting job to the front in the popup.
5. A running job lives in a scope with a hard memory cap (`--max`, or the tool's default). If it goes over, only that job is killed, and the popup lists it as an OOM.

## Requirements

Linux with cgroup v2, a systemd user manager and `busctl`, `/usr/bin/python3` 3.9 or newer, `~/.local/bin` ahead of the hooked tools in `PATH`, and Herdr 0.9.5 or newer for the popup. Commands are queued automatically only inside Herdr panes (`HERDR_ENV=1`); elsewhere the shims run the real command directly.

`herdr-jobs.slice` needs no setup, but without a limit the jobs together may use all of the memory. To limit their total:

```sh
systemctl --user set-property herdr-jobs.slice MemoryMax=12G MemorySwapMax=6G
```

## Install

```sh
git clone https://github.com/zerodice0/herdr-plugin-job-queue.git
cd herdr-plugin-job-queue
/usr/bin/python3 install.py install
herdr plugin link .
```

`install.py install` copies the runtime to `~/.local/lib/herdr-job-queue/` and puts shims for the hooked tools in front of the real commands. `herdr plugin link .` registers the popup and actions. Bind the popup to a key in `~/.config/herdr/config.toml`, then reload the config:

```toml
[[keys.command]]
key = "prefix+ctrl+j"
type = "plugin_action"
command = "zerodice0.job-queue.open"
description = "job queue"
```

The actions `zerodice0.job-queue.pause` and `zerodice0.job-queue.resume` pause and resume the queue from the command palette.

## What is hooked

Only the heavy subcommands of these tools go through the queue:

- `cargo` (build, check, test, clippy, run, bench, doc, install, ...)
- `zig` (build, test, run, ...)
- `blender` (except `--version` and `--help`)
- `bun` (test, build, run, install, add, ci)
- `npm` (run, test, ci, install, add)

Not hooked: `npx`, `./gradlew`, and tools from nvm or fnm, which switch versions through `PATH`. Wrap any other command yourself:

```sh
jobq run --est 3G -- ./gradlew assembleDebug
```

`jobq` here is `/usr/bin/python3 ~/.local/lib/herdr-job-queue/jobq.py`. `jobq run` accepts `--est`, `--max`, `--wait`, `--label` and `--auto TOOL`. Other commands: `status [--json]`, `cancel ID`, `promote ID`, `pause`, `resume`.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `JOBQ_WAIT` | Seconds to wait for memory before giving up. |
| `JOBQ_EST` | Memory estimate for the command, for example `3G`. |
| `JOBQ_MAX` | Hard memory cap for the command, for example `6G`. |
| `JOBQ_BYPASS=1` | Skip the queue and run the real command directly. |

Command-line options win over these variables.

## Exit codes

The exit code is the command's own (128+N when it died of signal N). Two codes come from the queue itself: `75` means it gave up waiting for memory (`--wait` / `JOBQ_WAIT` / `wait`), and `130` means the job was cancelled while waiting.

## Config

`~/.config/herdr/plugins/config/zerodice0.job-queue/config.toml` (override with `JOBQ_CONFIG`). Without the file, or on a Python without `tomllib` (before 3.11), built-in defaults apply.

These are the defaults; each key is optional:

```toml
host_reserve = "2G"   # memory kept free for the host and the agents
wait = 240            # seconds to wait before giving up (exit code 75)
swap_limit = 75       # percent of swap in use; above it only jobs with ample room start
small = "512M"        # jobs with an estimate up to this may pass larger waiting jobs
slice = "herdr-jobs.slice"  # systemd user slice that holds the jobs

[tools.cargo]
est = "3G"
max = "8G"
```

`[tools.X]` sets the default `est` and `max` for tool `X`.

## Popup keys

`j`/`k` or the arrow keys select a job, `x` cancels it (a running job is stopped after you confirm with `y`), `t` moves a waiting job to the front, `p` pauses or resumes the queue, `q` or `Esc` closes. The Korean layout keys ㅓ ㅏ ㅌ ㅅ ㅔ ㅂ work too. The popup needs Python 3.9 or newer and uses only the standard library.

## Uninstall

```sh
/usr/bin/python3 install.py uninstall
herdr plugin unlink zerodice0.job-queue
```

## Limits

The queue only controls the commands it runs. Memory used by the agents themselves, and by commands that are not hooked, is not controlled, so `systemd-oomd` can still kill the Herdr server when those use too much. A queued job also cannot know its real memory use in advance: a wrong estimate lets too many jobs start or makes jobs wait for nothing.
