# Herdr 작업 메모리 상한

한국어 · [English](README.md)

`jobq`는 무거운 빌드 명령을 메모리 상한이 있는 별도 systemd scope에서 실행합니다. 명령 하나가 메모리를 다 써도 [Herdr](https://herdr.dev/) 서버 전체가 함께 종료되지 않게 하는 도구입니다. 저장소 이름과 달리 이제 대기열은 관리하지 않습니다.

## 만든 이유

RAM과 스왑이 모두 90%를 넘으면 `systemd-oomd`가 Herdr 서버 cgroup 전체를 종료할 수 있고, 그러면 모든 패널이 함께 사라집니다. 메모리를 계속 늘리는 스크립트 하나나 에이전트가 동시에 실행한 빌드 몇 개만으로도 이 상태에 이를 수 있습니다. 상한이 있는 별도 scope에서 실행하면 메모리를 너무 많이 쓴 명령만 종료됩니다. 에이전트 자체는 제한하거나 종료하지 않습니다.

## 명령을 실행하는 방법

1. 호스트에 남은 메모리가 `min_available`보다 적으면 기다립니다. 작업 slice에 한도가 있으면 slice에 남은 메모리도 확인합니다. 메모리가 작은 호스트나 slice에서는 전체의 4분의 1을 기준으로 삼습니다.
2. 메모리가 확보되면 바로 메모리 상한이 걸린 scope에서 시작합니다. 순서와 예상량은 없으며, 같은 순간에 시작하는 명령끼리는 서로를 고려하지 않습니다.
3. 대기 시간 제한까지 메모리가 부족하면 명령을 실행하지 않고 종료 코드 75를 냅니다.
4. 명령이 상한을 넘으면 그 명령의 프로세스만 종료됩니다. `jobq`가 표준 오류로 알리고, `jobq status`에서 최근 다섯 건을 볼 수 있습니다.

명령을 시작하기 전에 `jobq` 자체에 문제가 생기면 경고를 표시하고 상한 없이 명령을 실행합니다.

## 필요한 환경

cgroup v2와 systemd 사용자 관리자, `busctl`을 쓰는 Linux와 `/usr/bin/python3` 3.9 이상이 필요합니다. `PATH`에서 `~/.local/bin`이 연결할 도구보다 앞에 있어야 합니다. 명령은 Herdr 패널(`HERDR_ENV=1`) 안에서 실행할 때만 자동으로 상한이 걸립니다. 그 밖에서는 실제 명령을 바로 실행합니다.

작업은 `herdr-jobs.slice` 아래에서 실행되며, 이 slice는 미리 만들지 않아도 됩니다. 작업 전체의 합계도 제한하려면 다음 명령을 실행합니다. 이 한도는 같은 순간에 시작한 명령들의 합계도 제한합니다.

```sh
systemctl --user set-property herdr-jobs.slice MemoryMax=12G MemorySwapMax=6G
```

## 설치

```sh
git clone https://github.com/zerodice0/herdr-plugin-job-queue.git
cd herdr-plugin-job-queue
/usr/bin/python3 install.py install
```

실행 파일을 `~/.local/lib/herdr-job-queue/`에 복사하고, 연결할 도구의 shim을 실제 명령 앞에 둡니다. 그 뒤 이 폴더는 업데이트하거나 제거할 때만 필요합니다. 업데이트할 때도 같은 명령을 실행합니다.

0.1.0까지는 팝업이 있는 Herdr 플러그인이기도 했습니다. 이 버전에서 업데이트할 때는 `herdr plugin unlink zerodice0.job-queue`를 실행하고 `~/.config/herdr/config.toml`에서 해당 단축키를 지웁니다.

## 연결되는 명령

다음 도구의 무거운 하위 명령에만 자동으로 상한이 걸립니다.

- `cargo` (build, check, test, clippy, run, bench, doc, install 등)
- `zig` (build, test, run 등)
- `blender` (`--version`, `--help` 제외)
- `bun` (test, build, run, install, add, ci)
- `npm` (run, test, ci, install, add)

`npx`, `./gradlew`, Python 스크립트는 연결되지 않습니다. nvm이나 fnm으로 설치한 도구도 `PATH`로 버전을 바꾸므로 연결하지 않습니다. 그 밖의 명령은 직접 감쌉니다.

```sh
jobq run -- ./gradlew assembleDebug
jobq run --max 10G --wait 600 -- python3 bake.py
```

`jobq status`는 남은 메모리, 실행 중인 작업의 사용량과 상한, 최근에 상한을 넘어 종료된 작업을 보여 줍니다. 작업을 멈추려면 해당 명령을 종료합니다.

## 그 밖의 작업을 위한 자동 감시

자동 감시는 기본으로 꺼져 있습니다. 설치한 뒤 다음 명령으로 감시를 켜거나 상태를 확인하거나 끌 수 있습니다.

```sh
/usr/bin/python3 install.py guard-on
/usr/bin/python3 install.py status
/usr/bin/python3 install.py guard-off
```

감시 프로그램은 현재 사용자의 Herdr 서버가 속한 cgroup을 살핍니다. 무거운 프로세스나 자식 프로세스의 사용량 합계가 `enroll`에 이르면 작업 slice 안의 상한이 있는 별도 scope로 옮깁니다. shim으로 연결하지 않은 명령, `JOBQ_BYPASS=1`로 실행한 명령, 에이전트가 시작한 무거운 작업도 대상입니다. 에이전트, Herdr, 대화형 셸 자체는 이동하거나 제한하거나 종료하지 않습니다. 에이전트가 부모 프로세스의 자동 scope를 물려받으면 그 에이전트와 자식 프로세스를 원래 cgroup으로 돌려보냅니다.

`jobq status`에서는 이런 작업을 `[자동]`으로 표시합니다. 감시를 꺼도 이미 만든 scope와 상한은 유지됩니다. `install.py install`은 실행 중인 감시 서비스를 다시 시작하고, `uninstall`은 감시를 끕니다.

## 환경 변수

| 변수 | 의미 |
| --- | --- |
| `JOBQ_WAIT` | 메모리를 기다리다 포기하기까지의 시간(초). |
| `JOBQ_MAX` | 명령의 메모리 상한. 예: `10G` |
| `JOBQ_BYPASS=1` | shim이 실제 명령을 바로 실행합니다. |

`--wait`와 `--max`가 환경 변수보다 우선합니다.

## 종료 코드

종료 코드는 명령 자신의 값입니다. 신호 N으로 종료되면 128+N이며, 상한을 넘어 종료되면 137입니다. 다만 명령이 자식 프로세스의 종료를 직접 처리했으면 그 명령이 정한 값이 나옵니다. `jobq`가 직접 내는 코드는 두 가지입니다. `75`는 메모리를 기다리다 포기했다는 뜻이고, `130`은 기다리는 중에 중단됐다는 뜻입니다.

## 설정 파일

`~/.config/herdr/plugins/config/zerodice0.job-queue/config.toml`입니다(`JOBQ_CONFIG`로 바꿀 수 있음). 파일이 없거나 `tomllib`가 없는 Python(3.11 미만)이면 내장 기본값을 씁니다.

아래 값은 기본값이며 키는 모두 생략할 수 있습니다.

```toml
min_available = "3G"  # 메모리가 이만큼 남아 있을 때만 명령을 시작함
wait = 240            # 포기하기까지 기다리는 시간(초), 포기하면 종료 코드 75
slice = "herdr-jobs.slice"  # 작업을 모아 두는 systemd 사용자 slice

[tools.cargo]
max = "8G"            # zig 8G, blender 6G, bun 4G, npm 4G, 그 밖은 6G

[guard]
enroll = "300M"       # 프로세스를 옮길 사용량 기준
max = "6G"            # 옮긴 프로세스의 상한
caps = { rust-analyzer = "8G" }  # 프로세스 이름별 상한
interval = 0.5        # 확인 간격(초)
agents = []           # 자동 등록에서 제외할 에이전트 프로세스 이름
```

scope는 상한의 절반까지, 최대 2G의 스왑을 더 쓸 수 있습니다.

## 제거

```sh
/usr/bin/python3 install.py uninstall
```

## 한계

자동 감시를 끄면 `jobq`를 거친 명령에만 상한이 걸립니다. 감시를 켜도 확인 간격보다 빠르게 메모리가 늘면 작업을 놓칠 수 있고, scope로 옮기기 전에 할당한 메모리는 계속 Herdr 쪽 사용량으로 남습니다. 감시가 옮긴 프로세스는 상한에 걸려 종료돼도 안내가 나오지 않으므로 `jobq status`를 확인하세요. 에이전트를 제한하거나 `systemd-oomd` 설정을 바꾸지는 않으므로, 에이전트들이 메모리를 다 쓰면 `systemd-oomd`가 여전히 Herdr 서버를 종료할 수 있습니다.
