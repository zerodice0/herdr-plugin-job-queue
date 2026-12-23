# Herdr 작업 대기열

한국어 · [English](README.md)

`zerodice0.job-queue`는 무거운 빌드 명령을 위한 메모리 기반 작업 대기열이며, 대기열을 보여 주고 관리하는 [Herdr](https://herdr.dev/) 팝업을 함께 제공합니다.

## 만든 이유

RAM과 스왑이 모두 90%를 넘으면 `systemd-oomd`가 Herdr 서버 cgroup 전체를 종료하고, 모든 패널이 함께 사라집니다. 에이전트가 `cargo`, `zig`, `blender`, `bun`, `npm`을 동시에 몇 개만 실행해도 이 상태에 이를 수 있습니다. 이 대기열은 무거운 명령이 메모리가 충분해질 때까지 기다리게 하고, 실행할 때는 `herdr-jobs.slice` 아래의 메모리 상한이 있는 임시 systemd scope에서 실행합니다. 메모리가 충분하면 여러 작업을 동시에 실행합니다. 에이전트 자체는 이동하거나 제한하거나 종료하지 않습니다.

대기열은 Herdr 서버나 상주 프로세스 없이 동작합니다. 연결된 명령이 직접 `jobq.py`를 호출합니다. 대기열을 거치지 않는 무거운 작업도 자동으로 감시할 수 있습니다.

## 작업을 시작할지 정하는 방법

1. 작업에는 메모리 예상치가 있습니다. `--est`나 `JOBQ_EST`를 지정하면 그 값을 쓰고, 지정하지 않으면 같은 프로젝트에서 같은 명령이 최근 다섯 번 쓴 최고 사용량 중 가장 큰 값의 1.2배를 씁니다. 기록이 없으면 도구별 기본값을 씁니다. 예상치가 `small` 이하인 작업은 앞에서 기다리는 큰 작업보다 먼저 시작할 수 있습니다.
2. 실제로 사용 가능한 메모리에서 `host_reserve`를 빼고, 실행 중인 작업이 앞으로 더 쓸 것으로 예상되는 메모리도 뺍니다. 남은 양(슬라이스 한도 안에서)이 지금 시작할 수 있는 크기입니다.
3. 스왑 사용률이 `swap_limit`(%) 이상이면 메모리가 30% 이상 남을 작업만 시작합니다.
4. 예상치가 들어가면 시작하고, 들어가지 않으면 도착 순서대로 기다립니다. 대기 시간 제한까지 기다리며, 팝업에서 대기 중인 작업을 맨 앞으로 옮길 수 있습니다.
5. 실행 중인 작업은 메모리 상한(`--max` 또는 도구별 기본값)이 걸린 scope에서 돕니다. 상한을 넘으면 그 작업만 종료되고, 팝업에는 OOM으로 표시됩니다.

## 필요한 환경

cgroup v2와 systemd 사용자 관리자, `busctl`을 쓰는 Linux, `/usr/bin/python3` 3.9 이상이 필요합니다. `PATH`에서 `~/.local/bin`이 연결할 도구보다 앞에 있어야 하며, 팝업에는 Herdr 0.9.5 이상이 필요합니다. 명령은 Herdr 패널(`HERDR_ENV=1`) 안에서 실행할 때만 자동으로 대기열을 거칩니다. 그 밖에서는 실제 명령을 바로 실행합니다.

`herdr-jobs.slice`는 미리 만들지 않아도 됩니다. 다만 한도가 없으면 작업들이 전체 메모리를 모두 쓸 수 있습니다. 작업 전체의 합계를 제한하려면 다음 명령을 실행합니다.

```sh
systemctl --user set-property herdr-jobs.slice MemoryMax=12G MemorySwapMax=6G
```

## 설치

```sh
git clone https://github.com/zerodice0/herdr-plugin-job-queue.git
cd herdr-plugin-job-queue
/usr/bin/python3 install.py install
herdr plugin link .
```

`install.py install`은 실행 파일을 `~/.local/lib/herdr-job-queue/`에 복사하고, 연결할 도구의 shim을 실제 명령 앞에 둡니다. `herdr plugin link .`은 팝업과 액션을 등록합니다. `~/.config/herdr/config.toml`에 팝업을 여는 키를 지정한 뒤 설정을 다시 불러옵니다.

```toml
[[keys.command]]
key = "prefix+ctrl+j"
type = "plugin_action"
command = "zerodice0.job-queue.open"
description = "job queue"
```

명령 팔레트에서는 `zerodice0.job-queue.pause`, `zerodice0.job-queue.resume` 액션으로 대기열을 일시 정지하거나 다시 시작할 수 있습니다.

## 연결되는 명령

다음 도구의 무거운 하위 명령만 대기열을 거칩니다.

- `cargo` (build, check, test, clippy, run, bench, doc, install 등)
- `zig` (build, test, run 등)
- `blender` (`--version`, `--help` 제외)
- `bun` (test, build, run, install, add, ci)
- `npm` (run, test, ci, install, add)

nvm이나 fnm으로 설치한 도구는 `PATH`로 버전을 바꾸므로 연결하지 않습니다. `npx`와 `./gradlew`는 연결되지 않습니다. 그 밖의 명령은 직접 감쌉니다.

```sh
jobq run --est 3G -- ./gradlew assembleDebug
```

`jobq`는 `install.py install`이 `~/.local/bin`에 함께 설치합니다. `jobq run`은 `--est`, `--max`, `--wait`, `--label`, `--auto TOOL`을 받습니다. 다른 명령은 `status [--json]`, `stats [--days N] [--json]`, `cancel ID`, `promote ID`, `pause`, `resume`입니다.

`jobq stats`는 최근 7일의 기록을 요약합니다. 메모리를 기다린 작업 수와 대기 시간, 시간 초과·취소·강제 종료된 작업 수, 예상량과 실제 최대 사용량의 차이를 보여 줍니다.

## 대기열을 거치지 않는 작업 자동 감시

자동 감시는 기본으로 꺼져 있습니다. cgroup v2와 systemd 사용자 관리자를 쓰는 호스트에서 대기열을 설치한 뒤, 다음 명령으로 감시를 켜거나 상태를 확인하거나 끌 수 있습니다.

```sh
/usr/bin/python3 install.py guard-on
/usr/bin/python3 install.py status
/usr/bin/python3 install.py guard-off
```

감시 프로그램은 현재 사용자의 Herdr 서버가 속한 cgroup을 살핍니다. 무거운 프로세스나 자식 프로세스의 사용량 합계가 `enroll`에 이르면 작업을 메모리 상한이 있는 별도 scope로 옮깁니다. shim으로 연결하지 않은 명령, `JOBQ_BYPASS=1`로 실행한 명령, 에이전트가 시작한 무거운 작업도 대상입니다. 에이전트, Herdr, 대화형 셸 자체는 이동하거나 제한하거나 정지하거나 종료하지 않습니다. 에이전트가 부모 프로세스의 자동 scope를 물려받으면 그 에이전트와 자식 프로세스를 원래 cgroup으로 돌려보냅니다.

사용 가능한 메모리가 `pause_below`보다 적으면 정지할 수 있는 자동 작업 중 가장 늦게 시작한 작업을 잠시 멈춥니다. 다른 정지 가능한 자동 작업이나 대기열 작업이 실행 중일 때만 멈춥니다. 메모리가 `resume_above`보다 많아지거나, 다른 작업이 모두 끝나거나, `pause_limit`에 이르면 작업을 재개합니다. 언어 서버, 편집기, TCP 연결을 받는 서버, X11이나 Wayland에 연결된 프로그램에는 상한만 적용하고 멈추지는 않습니다. 소켓을 확인하려면 `ss`가 필요합니다. 멈춰도 되는지 확인하지 못한 작업은 계속 실행합니다. 작업을 멈춰도 메모리는 반환되지 않으며, 도구의 실행 제한 시간은 계속 흐릅니다.

팝업과 `jobq status`에서는 `[자동]` 또는 `[자동·멈춤]`으로 표시하고, 예상량 대신 현재 사용량과 상한을 보여 줍니다. `jobq cancel ID`는 멈춘 자동 작업을 재개한 뒤 종료합니다. `jobq stats`는 자동 작업 수, OOM 종료 수, 정지 기록을 별도로 집계합니다. 감시를 끄면 멈춘 작업은 재개되지만 scope와 상한은 유지됩니다. `install.py install`은 실행 중인 감시 서비스를 다시 시작하고, `uninstall`은 감시를 끕니다.

## 환경 변수

| 변수 | 의미 |
| --- | --- |
| `JOBQ_WAIT` | 메모리를 기다리다 포기하기까지의 시간(초). |
| `JOBQ_EST` | 명령의 메모리 예상치. 예: `3G` |
| `JOBQ_MAX` | 명령의 메모리 상한. 예: `6G` |
| `JOBQ_BYPASS=1` | 대기열을 거치지 않고 실제 명령을 바로 실행합니다. |

명령줄 옵션이 환경 변수보다 우선합니다.

## 종료 코드

종료 코드는 명령 자신의 값입니다(신호 N으로 종료되면 128+N). 대기열이 직접 내는 코드는 두 가지입니다. `75`는 메모리를 기다리다 포기했다는 뜻이고(`--wait`, `JOBQ_WAIT`, `wait`), `130`은 기다리는 중에 작업이 취소됐다는 뜻입니다.

## 설정 파일

`~/.config/herdr/plugins/config/zerodice0.job-queue/config.toml`입니다(`JOBQ_CONFIG`로 바꿀 수 있음). 파일이 없거나 `tomllib`가 없는 Python(3.11 미만)이면 내장 기본값을 씁니다.

아래 값은 기본값이며 키는 모두 생략할 수 있습니다.

```toml
host_reserve = "2G"   # 호스트와 에이전트를 위해 비워 두는 메모리
wait = 240            # 포기하기까지 기다리는 시간(초), 포기하면 종료 코드 75
swap_limit = 75       # 스왑 사용률(%)이 이 값 이상이면 여유가 클 때만 시작함
small = "512M"        # 예상치가 이 값 이하인 작업은 먼저 시작할 수 있음
slice = "herdr-jobs.slice"  # 작업을 모아 두는 systemd 사용자 slice

[tools.cargo]
est = "3G"
max = "8G"

[guard]
enroll = "300M"       # 대기열을 거치지 않은 작업을 옮길 사용량 기준
max = "6G"            # 작업당 상한, 슬라이스의 메모리 상한을 넘지 않음
interval = 0.5        # 확인 간격(초)
pause_below = "2G"    # 사용 가능 RAM이 이 값보다 적으면 멈춤
resume_above = "3G"   # 사용 가능 RAM이 이 값보다 많으면 재개
pause_limit = 240     # 최대 정지 시간과 시간 초과로 재개한 뒤 다시 멈추지 않는 시간(초)
agents = []           # 자동 등록에서 제외할 에이전트 프로세스 이름
keep = []             # 상한은 적용하되 멈추지 않을 프로세스 이름
```

`[tools.X]`는 도구 `X`의 기본 `est`와 `max`를 정합니다.

## 팝업 키

`j`/`k` 또는 방향키로 작업을 고르고, `x`로 취소합니다(실행 중인 작업은 `y`로 확인하면 중단됩니다). `t`는 대기 중인 작업을 맨 앞으로 옮기고, `p`는 대기열을 일시 정지하거나 다시 시작하며, `q` 또는 `Esc`로 닫습니다. 한글 자판 상태의 ㅓ ㅏ ㅌ ㅅ ㅔ ㅂ도 같은 키로 동작합니다. 팝업은 Python 3.9 이상과 표준 라이브러리만 필요합니다.

## 제거

```sh
/usr/bin/python3 install.py uninstall
herdr plugin unlink zerodice0.job-queue
```

## 한계

자동 감시를 끄면 대기열은 자신이 실행한 명령의 메모리만 제어합니다. 감시를 켜도 확인 간격보다 빠르게 메모리가 늘면 작업을 놓칠 수 있습니다. scope로 옮기기 전에 할당한 메모리는 계속 Herdr 쪽 사용량으로 남습니다. 자동 작업이 상한에 걸려 종료되면 해당 작업에서는 `jobq` 메시지가 나오지 않으므로 팝업이나 통계를 확인하세요. 대기열과 감시 프로그램은 에이전트를 제한하거나 `systemd-oomd` 설정을 변경하지 않으므로 `systemd-oomd`가 여전히 Herdr 서버를 종료할 수 있습니다. 대기열 작업의 예상치가 틀리면 너무 많은 작업이 시작되거나 필요 이상으로 기다릴 수 있습니다.
