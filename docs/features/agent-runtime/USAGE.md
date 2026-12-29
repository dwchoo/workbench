# 역할별 엔진 선택

## 프로젝트 시작과 전환

Worker는 항상 Pi다. 새 프로젝트에서 Manager를 생략하면 OMP를 쓴다. OMP 없이 사용하려면 설치된 Pi로 다음 명령을 실행한다.

```sh
wb setup --manager-engine pi
wb doctor --manager-engine pi
wb start --manager-engine pi
```

Pi는 `--pi`, `WORKBENCH_PI`, PATH 순으로 선택한다. 실행 중에 다시 열면 기존 세션에 붙는다. 전환할 때는 진행 중인 작업을 확인하고 프로젝트를 종료한 뒤 다시 시작한다.

```sh
wb status --json
wb shutdown
wb start --manager-engine omp
```

OMP Manager는 기존 OMP 설치와 로그인을 이용한다. 기존 OMP 설치 검사와 준비에는 `wb setup`을 쓴다. 시작에 성공하면 프로젝트의 `.wb/agent-runtime.json`에 엔진·모델 선택과 프로파일 이름을 저장한다. 이후 `wb start`는 저장된 선택을 따른다. Manager 엔진을 바꾸면 이전 Manager 모델과 프로파일 선택을 초기화한다. 작업 이력을 보존하며 대화 세션은 엔진별로 구분한다.

## 모델과 로그인

`wb start --manager-engine pi --manager-model provider/model:high --worker-model provider/model:low`에서 각 모델을 사용하는 계정의 실제 식별자로 바꾼다. 두 역할이 서로 다른 모델을 사용할 수 있다.

Pi는 기본적으로 `~/.pi/agent/auth.json`을 공유한다. 별도 경로를 쓰면 `WORKBENCH_PI_AGENT_DIR`에 해당 파일이 있는 디렉터리의 절대 경로를 지정한다. 시작 전에 `pi auth check --provider openai-codex --no-refresh`로 선택한 공급자를 확인할 수 있다. 필요하면 `pi auth login openai-codex`로 로그인한다. OMP는 기존 사용자 OMP의 `agent.db`를 사용하며 `omp`에서 `/login`으로 로그인한다. 두 엔진의 OAuth 로그인과 갱신은 각 CLI에서 관리한다.

## 사용자 프로파일

`~/.config/omp-workbench/profiles.toml`에 아래처럼 등록한다. 절대 경로인 `XDG_CONFIG_HOME`을 지정했다면 그 아래의 `omp-workbench/profiles.toml`을 쓴다. 본인이 소유한 일반 파일로 만들고 권한은 `0600`을 권장한다.

```toml
[profiles.lead]
role = "manager"
engine = "pi"
persona = "작업을 위임하기 전에 완료 조건을 한 문장으로 기록한다."

[profiles.fast]
role = "worker"
engine = "pi"
skills = ["to-manager"]

[profiles.triage]
role = "board"
engine = "pi"
persona = "요청에서 재현 방법과 기대 결과를 먼저 확인한다."
skills = ["wb-inbox"]
```

```sh
wb start --manager-engine pi --manager-profile lead --worker-profile fast
```

`model`은 선택 항목이며 `provider/model:high` 형식을 쓴다. `skills`를 생략하면 역할에 허용된 기본 목록을 사용한다. Manager에 필요한 `to-worker`, Worker의 `to-manager`, Board의 `wb-inbox`는 유지해야 한다. 외부 MCP와 임의 확장 로드는 차단한다.

웹 Board의 독립 agent는 생성할 때 엔진과 해당 엔진의 Board 프로파일을 고른다. 기존 agent의 설정을 바꿀 때는 중지한 뒤 새 설정으로 시작한다. 기존 등록에 엔진 정보가 없으면 OMP로 해석한다. 프로젝트 화면은 해당 프로젝트의 실행 설정을 따른다.

## 검증판 제한

Pi Manager에서는 새 중요 로그 자동 요약을 보류한다. 기존 요약과 원본 로그를 계속 조회할 수 있다. OMP 요약이 필요하면 Manager를 OMP로 전환한다. 현재 확인한 조합과 남은 항목은 [검증 기록](RESULTS.md)에 있다.
