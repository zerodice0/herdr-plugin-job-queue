# Herdr Job Queue

[한국어](README.ko.md) · English

`jobq` runs heavy build commands in their own memory-capped systemd scopes, so that one of them cannot take a whole [Herdr](https://herdr.dev/) server down. Despite the name of the repository, it no longer keeps a queue.

## Why

When RAM and swap both pass 90%, `systemd-oomd` can kill the whole Herdr server cgroup, and every pane with it. One runaway script or a few parallel builds started by agents are enough to get there. In its own capped scope, a command that uses too much memory is the only one that dies. Agents themselves are never limited or killed.

## What happens to a command

1. If less than `min_available` memory is free on the host, or in the jobs slice if it has a limit, the command waits. On a small host or slice the threshold is a quarter of its memory instead.
2. As soon as enough is free, the command starts in its own scope with a memory cap. There is no order and no estimate; commands that start at the same moment do not know about each other.
3. If memory stays low until the wait limit, the command does not run and the exit code is 75.
4. If the command goes over its cap, only its own processes are killed. `jobq` says so on stderr, and `jobq status` lists the last five such kills.

If `jobq` itself fails before the command starts, it prints a warning and runs the command without a cap.

## Requirements

Linux with cgroup v2, a systemd user manager and `busctl`, `/usr/bin/python3` 3.9 or newer, and `~/.local/bin` ahead of the hooked tools in `PATH`. Commands are capped automatically only inside Herdr panes (`HERDR_ENV=1`); elsewhere the shims run the real command directly.

The jobs run under `herdr-jobs.slice`, which needs no setup. To limit their total as well, which also bounds commands that start at the same moment:

```sh
systemctl --user set-property herdr-jobs.slice MemoryMax=12G MemorySwapMax=6G
```

## Install

```sh
git clone https://github.com/zerodice0/herdr-plugin-job-queue.git
cd herdr-plugin-job-queue
/usr/bin/python3 install.py install
```

This copies the runtime to `~/.local/lib/herdr-job-queue/` and puts shims for the hooked tools in front of the real commands. The checkout is only needed again to update or uninstall. Run the same command to update.

Versions up to 0.1.0 were also a Herdr plugin with a popup. When you update from one, run `herdr plugin unlink zerodice0.job-queue` and remove its key bindings from `~/.config/herdr/config.toml`.

## What is hooked

Only the heavy subcommands of these tools are capped automatically:

- `cargo` (build, check, test, clippy, run, bench, doc, install, ...)
- `zig` (build, test, run, ...)
- `blender` (except `--version` and `--help`)
- `bun` (test, build, run, install, add, ci)
- `npm` (run, test, ci, install, add)

Not hooked: `npx`, `./gradlew`, Python scripts, and tools from nvm or fnm, which switch versions through `PATH`. Wrap any other command yourself:

```sh
jobq run -- ./gradlew assembleDebug
jobq run --max 10G --wait 600 -- python3 bake.py
```

`jobq status` shows the free memory, the running jobs with their use and cap, and the last kills. To stop a job, stop its command.

## Optional guard for everything else

The guard is off by default. Install first, then run:

```sh
/usr/bin/python3 install.py guard-on
/usr/bin/python3 install.py status
/usr/bin/python3 install.py guard-off
```

The guard scans the cgroups of your Herdr servers. It moves heavy processes and groups of smaller child processes that reach `enroll` into their own capped scopes in the jobs slice. This includes commands that do not use a shim, commands run with `JOBQ_BYPASS=1`, and heavy work launched by an agent. It does not move, cap or kill the agents, Herdr, or interactive shells. If an agent inherits an automatic scope from its parent, the guard moves it and its subtree back to the source cgroup.

`jobq status` marks these jobs with `[자동]` (automatic). Turning the guard off does not remove existing scopes or caps. `install.py install` restarts an already running guard, and `uninstall` turns it off.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `JOBQ_WAIT` | Seconds to wait for memory before giving up. |
| `JOBQ_MAX` | Memory cap for the command, for example `10G`. |
| `JOBQ_BYPASS=1` | Make the shims run the real command directly. |

`--wait` and `--max` win over these variables.

## Exit codes

The exit code is the command's own (128+N when it died of signal N; 137 after a kill at the cap, unless the command handled the loss of a child process itself). Two codes come from `jobq`: `75` means it gave up waiting for memory, and `130` that it was interrupted while waiting.

## Config

`~/.config/herdr/plugins/config/zerodice0.job-queue/config.toml` (override with `JOBQ_CONFIG`). Without the file, or on a Python without `tomllib` (before 3.11), built-in defaults apply.

These are the defaults; each key is optional:

```toml
min_available = "3G"  # start a command only with this much memory free
wait = 240            # seconds to wait before giving up (exit code 75)
slice = "herdr-jobs.slice"  # systemd user slice that holds the jobs

[tools.cargo]
max = "8G"            # also zig 8G, blender 6G, bun 4G, npm 4G; anything else 6G

[guard]
enroll = "300M"       # usage at which a process is moved
max = "6G"            # cap of a moved process
caps = { rust-analyzer = "8G" }  # caps of single programs, by process name
interval = 0.5        # seconds between scans
agents = []           # extra agent process names that must never be captured
```

A scope may also use swap: half of its cap, at most 2G.

## Uninstall

```sh
/usr/bin/python3 install.py uninstall
```

## Limits

Without the guard, only the commands that go through `jobq` are capped. With the guard, very fast memory growth can still go undetected between scans, and memory allocated before a move stays charged to Herdr. A process the guard moved gets no message when it is killed at its cap; check `jobq status`. Nothing here limits the agents or changes `systemd-oomd`, so it can still kill the Herdr server when the agents themselves use up the memory.
