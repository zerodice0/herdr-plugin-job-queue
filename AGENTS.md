# Agent instructions

## Working on this repository

- `jobq.py` runs one command in its own memory-capped systemd scope, after a short wait if memory is low, and prints the status. It has no daemon, no queue order and no estimates. Keep it that way: estimates were tried and removed because they delayed jobs that needed little memory.
- `guard.py` is the optional systemd user daemon that moves heavy Herdr workloads that did not go through `jobq` into capped scopes. `install.py install` does not enable it.
- `shims/shim.sh` is the template of the command shims. It decides without starting a subprocess, because light commands pass through it too.
- `install.py` installs, updates and removes the shims and the runtime copy. A command name must never be missing, not even for a moment.
- A failure of `jobq` before a command starts must run the real command anyway. Only a wait timeout (exit code 75) or an interrupt while waiting (130) may skip it.
- `jobq` and the guard must not move into a capped scope, limit or kill the agents or the Herdr server. Return an agent that inherits an automatic scope to its source cgroup.
- The installed commands use the copy in `~/.local/lib/herdr-job-queue/`, not this checkout. To deploy changes to `jobq.py`, `guard.py` or the shim, run `/usr/bin/python3 install.py install`.
- Use Python 3.9+ and the standard library only.
- Update `README.md` and `README.ko.md` together; they describe the same behavior in English and Korean.

```sh
/usr/bin/python3 -m unittest discover -s tests
```

The tests use their own state directory, a fake meminfo file and a private slice. The guard tests also use a private source scope. Never point a test guard at the live Herdr cgroup.

## Commit messages

Every commit follows [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/) and is written in English: `<type>[optional scope][!]: <description>`, at most 72 characters, imperative mood, lowercase description, no trailing period.
