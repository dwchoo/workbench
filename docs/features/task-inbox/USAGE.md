# Task Inbox & Web Board 사용 안내

Hub가 제공하는 웹(Web Board)과 외부 요청 API(`/api/v1/` REST)·`wb-inbox` skill로 요청을 접수·검토·실행·조회하는 방법이다. 합의는 [BRIEF](BRIEF.md)와 [web-board-ux BRIEF](../web-board-ux/BRIEF.md), 구현 명세는 [SPEC](SPEC.md)과 [web-board-ux SPEC](../web-board-ux/SPEC.md), Hub 자체의 명령은 [Hub 사용 안내](../workbench-hub/USAGE.md)를 따른다. 이 문서는 사용자가 쓰는 명령·설정·화면과 보안·한계만 다룬다.

핵심 한 줄: **웹은 기본으로 꺼져 있다.** `hub.toml`(Hub가 처음 시작할 때 자동으로 만든다)에서 `enabled = false`를 `enabled = true`로 바꾸고 비밀번호를 정한 뒤 `wb hub reload`로 반영해야 열리고, 기본 주소는 `127.0.0.1:8780`(자기 컴퓨터만)이다(2026-10-26 사용자 결정: web 기본 비활성, `[web] enabled = true`로 켬). 요청은 접수만으로 실행되지 않고 항상 manager 검토를 거친다. 외부 agent는 MCP가 아니라 `wb-inbox` skill과 REST API를 쓴다(2026-10-27 사용자 결정, [ADR-0006](../../adr/0006-rest-skill-single-external-contact.md)). 예전 MCP(`/mcp`)는 없어졌으므로 agent의 MCP 설정은 지우고 skill을 설치한다(4).

## 1. 처음 설정

웹을 쓰려면 먼저 `hub.toml`(1.2)의 `[web]`에서 `enabled = false`를 아래처럼 `true`로 바꾸고 `wb hub reload`로 실행 중인 Hub에 반영한다(2026-10-27 사용자 결정: bind 여러 주소, allow_from, wb hub reload. Hub가 꺼져 있으면 `wb hub start`). 이 파일은 Hub가 처음 시작할 때(또는 `wb hub passwd`가) 없으면 주석 달린 기본 템플릿으로 자동으로 만든다(2026-10-26 사용자 요청: hub.toml 자동 생성). 직접 만들 필요가 없다. 웹은 가장 많이 노출되는 부분이라 기본으로 꺼져 있다. 꺼져 있는 동안 웹 화면, 외부 요청 API(`/api/v1/`), skill 제공(`/skill/`), `/ws/board/<id>`, Board workspace가 모두 열리지 않고, Hub의 나머지(등록·목록·TUI·요청 전달·검토)는 그대로 동작한다.

```toml
[web]
enabled = true
```

### 1.1 비밀번호

```sh
wb hub passwd            # terminal에서 두 번 입력 (10~1024자)
printf '%s\n' "$PW" | wb hub passwd --stdin   # 스크립트용. terminal에서는 거절
```

- 비밀번호가 없으면 웹 listener를 열지 않는다. 웹이 켜져 있으면(`enabled = true`) 정하는 순간 Hub 재시작 없이 열린다(Hub는 약 2초마다 확인). 웹이 꺼져 있으면 비밀번호는 저장되고, 웹이 꺼져 있다는 안내 한 줄(설정 파일 경로, `[web] enabled = true`, `wb hub reload`)이 함께 나온다.
- 비밀번호를 정하면 기존 웹 로그인 세션이 모두 무효가 된다. 잊었으면 같은 명령으로 다시 정한다.
- 이 명령은 Hub를 시작하지도, 자동 시작하지도 않는다. 값은 인자나 환경 변수가 아니라 terminal 또는 stdin 첫 줄로만 받는다.

### 1.2 `hub.toml`

설정 파일은 `$XDG_CONFIG_HOME/omp-workbench/hub.toml`(절대 경로일 때), 아니면 `~/.config/omp-workbench/hub.toml`이다. Hub는 이 파일을 시작할 때 읽고, 바꾼 뒤에는 **`wb hub reload`**로 실행 중인 Hub에 반영한다(Hub를 멈출 필요 없음, 1.5).

자동 생성(2026-10-26 사용자 요청: hub.toml 자동 생성): 파일이 없으면 Hub가 시작할 때와 `wb hub passwd`가 주석 달린 템플릿을 만든다. 템플릿은 아래 표의 모든 key와 기본값, 웹 켜는 순서, 보안 안내를 한국어 주석으로 담고, 주석이 아닌 설정은 `[web] enabled = false` 하나다(그대로 두면 모든 값이 기본값이고 웹은 꺼져 있다). 웹을 켜는 순서는 다음과 같다.

1. `hub.toml`의 `enabled = false`를 `enabled = true`로 바꾼다. 다른 key는 `#`을 지우고 값을 고친다.
2. `wb hub passwd`로 비밀번호를 정한다(1.1).
3. `wb hub reload`로 반영한다(Hub가 꺼져 있으면 `wb hub start`).

- 파일은 0600, 디렉터리가 없으면 0700으로 만든다. 이미 있는 파일은 비어 있거나 잘못되었거나 symlink여도 절대 덮어쓰거나 고치지 않는다. 지우면 다음 Hub 시작 때 템플릿이 다시 생긴다.
- 디렉터리가 symlink이거나 다른 사용자가 쓸 수 있거나 쓰기 권한이 없으면 만들지 않고 `hub.log`에 한 줄(`hub.toml template not created …`)만 남긴다. Hub는 기본값(웹 꺼짐)으로 그대로 동작한다.

| 표 | key | 기본값 | 의미 |
|---|---|---|---|
| `[web]` | `enabled` | `false` | 웹(화면, 외부 요청 API `/api/v1/`, skill 제공 `/skill/`, `/ws/board/<id>`)과 Board workspace(agent·shell)를 켤지. TOML bool만 된다(그 밖의 형식은 `config_invalid:web.enabled`). 바꾸면 `wb hub reload`로 반영한다 |
| `[web]` | `bind` | `"127.0.0.1"` | 열 주소. IP literal 하나 또는 IP literal 목록(최대 16개, 중복 불가)이다(호스트 이름 불가). 목록이면 모든 주소를 같은 port로 열고, 하나라도 열지 못하면 아무 주소도 열지 않는다. `"0.0.0.0"`·`"::"`은 직접 쓸 때만 |
| `[web]` | `port` | `8780` | 0~65535. 0이면 임의 port(실제 값은 `wb hub status`에 보임) |
| `[web]` | `tls_cert`, `tls_key` | `""` | 인증서·key 절대 경로. 빈 값이면 기본 경로 `~/.config/omp-workbench/tls/hub-cert.pem`, `hub-key.pem` |
| `[web]` | `allow_insecure_http` | `true` | TLS 파일이 없을 때 평문 HTTP를 허용할지. `false`면 TLS가 없으면 열지 않음 |
| `[web]` | `server_names` | `[]` | bind IP 외에 `Host`로 받을 DNS 이름 목록(예: `"box.vpn"`). DNS rebinding 방어용이며 인증서 SAN에도 들어감 |
| `[web]` | `allow_from` | `[]` | 접속을 받을 client IP 주소·대역(CIDR) 목록(최대 256개). 비어 있으면 제한 없음. 목록 밖 주소는 본문 없는 403(화면·`/static`·`/api/v1/`·`/skill/`·`/ws/board/<id>` 모두. REST 전용 허용 목록은 없다). Board agent는 Hub 내부 loopback listener를 쓰므로 여기서 loopback을 빼도 끊기지 않는다. 대역은 끝자리를 0으로(`"192.168.10.0/24"`; `"192.168.10.5/24"`는 `config_invalid`). loopback도 자동 허용하지 않는다 |
| `[web]` | `skill_repo_url` | `""` | 선택. skill이 있는 repository 주소(`https://…` 또는 `http://…`, 2048자 이하, userinfo 없음). 값이 있으면 key 발급 화면에 GitHub 링크로, `/skill/README.md`에 `Source repository: <주소>` 줄로 보인다. 잘못되면 `config_invalid:web.skill_repo_url` |
| `[board_agent]` | `model` | `""` | Board agent의 OMP model selector. 빈 값이면 `omp-models.yml`의 manager 항목 |
| `[board_agent]` | `role_prompt_file` | `""` | 추가 role prompt 절대 경로. 기본 prompt 뒤에 붙고 대체하지 않는다 |
| `[board_agent]` | `shell` | `""` | Board shell 프로그램 절대 경로. 빈 값이면 bash(`/bin/bash`, `/usr/bin/bash`, `PATH`의 bash 순서), 없으면 `/bin/sh`. `$SHELL`은 쓰지 않는다 |

모르는 key, 모르는 표, 잘못된 형식, 호스트 이름인 `bind`는 파일 전체가 `config_invalid:<항목>`이 된다. Hub 시작 때면 웹과 Board agent만 닫히고 Hub의 나머지(등록·목록·켜기/끄기)는 그대로 동작한다. `wb hub reload` 때면 실행 중인 설정을 그대로 둔다. 파일은 64 KiB까지다.

LAN/VPN 예(VPN 주소 `10.8.0.2`, 이름 `box.vpn`):

```toml
[web]
enabled = true
bind = "10.8.0.2"
port = 8780
server_names = ["box.vpn"]
```

여러 주소 + VPN만 허용 예(이 컴퓨터와 Tailscale 주소 `100.101.102.103`에서 열고, Tailscale 대역과 이 컴퓨터에서만 접속):

```toml
[web]
enabled = true
bind = ["127.0.0.1", "100.101.102.103"]
port = 8780
allow_from = ["100.64.0.0/10", "127.0.0.1", "::1"]
```

- `allow_from`은 TCP 연결의 실제 상대 주소만 본다. `X-Forwarded-For` 같은 header는 믿지 않으므로 reverse proxy 뒤에서는 proxy 주소가 비교된다.
- `allow_from`을 쓰면 이 컴퓨터(loopback)도 목록에 있어야 접속할 수 있다. 위 예처럼 `"127.0.0.1"`과 `"::1"`을 넣는다.
- 거절된 주소는 `hub.log`에 `web: refused client <IP> … (403 allow_from)` 한 줄로 남는다(같은 주소는 1분에 한 줄).

`bind = "0.0.0.0"`은 이 컴퓨터의 모든 네트워크 인터페이스에서 받는다. 공용망에 닿는 인터페이스가 있으면 로그인 화면이 인터넷에 노출될 수 있으니 VPN 인터페이스 주소를 직접 쓰는 편이 안전하다.

**평문 HTTP 경고.** 인증서가 없고 `bind` 주소 중 하나라도 loopback이 아니면(`0.0.0.0` 포함) 평문 HTTP로 열리며, 모든 웹 page 상단과 `wb hub status`에 "평문 HTTP로 LAN에 열려 있습니다. VPN 등 네트워크 보호가 필요합니다."가 보인다. 평문에서는 비밀번호·세션 cookie·API key가 네트워크에 그대로 오간다. VPN처럼 믿을 수 있는 네트워크 안에서만 쓰거나 아래 TLS를 켠다.

웹 화면의 경고 배너는 **닫기** 버튼으로 접을 수 있다. 접으면 header에 작은 "평문 HTTP" 표시가 남고, 마우스를 올리거나 focus하면 전문이 보이며, 누르면 배너가 다시 펼쳐진다. 접은 상태는 브라우저마다(접속 주소별 localStorage) 기억한다. 경고가 완전히 사라지지는 않고, `wb hub status`의 경고 줄도 그대로다.

### 1.3 자체 서명 TLS

```sh
wb hub tls --self-signed            # hub.toml의 TLS 경로에 cert·key 생성
wb hub tls --self-signed --force    # 이미 있는 쌍을 새것으로 교체
```

- host의 `openssl`을 쓴다(EC P-256, 유효 825일). 없으면 exit 2. 이미 있으면 `--force` 없이는 거절한다. `--force` 교체는 cert와 key를 함께 바꾸고 실패하면 이전 쌍을 되돌린다.
- key는 본인만 읽는 0600, 디렉터리는 0700이다. 다른 권한이면 `wb hub status`가 경고한다.
- SAN(접속 주소 목록)은 `hub.toml`에서 정해진다. `bind`가 특정 IP면 그 IP, loopback이면 `127.0.0.1`과 `::1`, `0.0.0.0`/`::`이면 두 loopback 주소와 host의 interface 주소·이름(best effort)이다. `localhost`와 `server_names`는 항상 들어간다. 출력의 `SAN:` 줄에 실제 목록이 나오니, **브라우저에서 접속할 주소가 거기 없으면** `bind`·`server_names`를 고친 뒤 `--force`로 다시 만든다.
- 만든 뒤 출력되는 SHA-256 지문을 기억해 두고, 브라우저에서 처음 열 때 인증서 경고 화면의 지문과 같은지 확인한 뒤 예외를 수락한다.
- cert·key 둘 다 있어야 HTTPS로 열린다. **하나만 있거나 읽지 못하면 평문으로 내려가지 않고 열지 않는다**(`tls_invalid`).
- 이 명령은 Hub를 건드리지 않는다. **`wb hub reload`**(또는 Hub 재시작)로 반영해야 HTTPS로 열린다. `bind`가 목록이면 모든 주소가 SAN에 들어간다.

### 1.4 시작과 확인

```sh
wb hub start
wb hub status            # web: listening https://10.8.0.2:8780 / web: not_listening (…)
```

브라우저에서 `status`가 보여 준 주소를 연다. 여러 주소면 `web: listening http://127.0.0.1:8780 http://100.101.102.103:8780`처럼 모두 보인다. `config: loaded <시각> (<경로>)` 줄은 실행 중인 설정을 읽은 시각이다.

### 1.5 `wb hub reload`: 설정 바로 반영

`hub.toml`을 고친 뒤 `wb hub reload`를 실행하면 실행 중인 Hub가 파일을 다시 읽는다.

- 바뀐 항목(`web.bind`, `web.port`, `web.allow_from`, `board_agent.model` 등)과 새 `web:` 줄을 보인다. 아무것도 바뀌지 않았으면 그렇게 말하고 listener를 그대로 둔다.
- 웹 설정이 바뀌면 웹 listener만 닫고 새 설정으로 다시 연다. 열려 있던 브라우저 연결과 Board terminal은 끊길 수 있지만 다시 붙고, **로그인은 유지된다**.
- 켜져 있는 WB 프로젝트(backend·manager·worker)는 건드리지 않는다. 등록 목록·요청 전달·검토도 그대로다.
- 파일이 잘못되었으면 실행 중인 설정을 그대로 두고 `hub.toml의 '<항목>' 항목이 잘못되어 …`를 보이며 exit 1이다. `wb hub status`에 `config: 마지막 'wb hub reload' 실패 …`가 남는다(다음 성공한 reload가 지운다).
- 새 주소·port를 열지 못하면(port 사용 중 등) 이전 설정으로 되돌리지 않고 `web: not_listening (bind_failed:EADDRINUSE 127.0.0.1:8780)`처럼 원인과 주소를 보이며 exit 1이다. 30초마다 새 설정으로 다시 시도한다. 되돌리지 않는 이유는 보안 때문에 뺀 주소가 다시 열리지 않게 하고, 파일과 실제 상태가 어긋나지 않게 하기 위해서다.
- `enabled = false`로 바꾸면 웹(화면·`/api/v1/`·`/skill/`·`/ws/board/<id>`)이 닫히지만, 실행 중인 Board agent·shell은 작업 중일 수 있어 멈추지 않는다. `wb hub stop`까지 계속 돌고, 다시 `true`로 바꾸면 같은 terminal을 그대로 쓴다.
- `[board_agent]` 변경은 다음 Board agent 시작(재시작) 때 적용된다.
- Hub가 실행 중이 아니면 exit 3이다(reload는 Hub를 자동 시작하지 않는다). 부팅 때 자동 시작하려면 `wb hub enable`([Hub 사용 안내](../workbench-hub/USAGE.md#부팅-자동-시작과-linger)). `wb hub status --json`은 hub_v1 `status`를 그대로 보인다.

## 2. 로그인과 세션

- 로그인은 비밀번호 하나다. 세션은 로그인 시각부터 **24시간** 뒤 절대 만료되며 연장되지 않는다. 만료·로그아웃·비밀번호 변경이 일어나면 다시 로그인한다.
- 로그인에 반복 실패하면 다음 시도에 지연이 붙는다(최대 30초). 지연 중에는 서버가 잠들지 않고 "로그인 시도가 너무 잦습니다. N초 뒤 다시 시도하세요."와 함께 즉시 거절한다. 지연은 Hub를 재시작해도 유지된다. 같은 컴퓨터(loopback)와 최근 30일 안에 로그인에 성공한 주소는 다른 사람의 실패 때문에 전체 지연을 받지 않는다.
- 비밀번호 변경: **설정 > 비밀번호**(`/settings`). 현재 비밀번호가 필요하고, 바꾸면 현재 세션만 남고 다른 세션은 모두 끊긴다. 현재 비밀번호를 틀리면 로그인 실패와 같은 지연을 받는다. 잊었으면 `wb hub passwd`.
- 웹은 CSRF 토큰·`Origin` 확인·`Host` 확인을 한다. 접속 주소(`Host`)는 bind IP(목록이면 그중 아무것), `server_names`, loopback bind의 `localhost`만 받고 그 밖은 421이다. 이름으로 접속하려면 `server_names`에 적어야 한다.
- 로그인 화면을 오래 열어 두었거나 다른 tab에서 다시 열어 로그인 token이 맞지 않으면 "로그인 화면이 만료되었습니다. 다시 로그인하세요."와 함께 새 로그인 화면이 나온다(비밀번호 실패로 세지 않는다). 로그인한 화면에서 오래된 form을 보내면 "화면이 오래되었습니다. 새로 고친 뒤 다시 시도하세요."와 돌아가기 링크가 나온다.

### 2.1 화면 구성: 메뉴와 대시보드

- 로그인하면 **대시보드**(`/dashboard`)로 간다. `/`로 들어오면 `/dashboard`로 보낸다(로그인 전이면 로그인 화면). 즐겨찾기는 `/dashboard`로 해 둔다.
- 로그인한 모든 화면 위쪽에 같은 메뉴가 있다: 대시보드 · 요청 · **새 요청** 버튼 · Board agent(상태 점: 켜짐·꺼짐·오류) · 설정(비밀번호 / API key / 감사 기록). 오른쪽에 알림 badge(대기·질문 수)와 로그아웃. 지금 화면의 메뉴가 강조된다. 좁은 화면에서는 메뉴가 한 줄 버튼으로 접힌다(badge·로그아웃은 그대로).
- 대시보드: 요약 card(실행 중·꺼진 프로젝트 수, 신규·검토 중·추가 정보 필요·실행 중 요청 수, "내 답이 필요한 요청" = 추가 정보 필요 요청과 재시도 한도를 다 써서 소유자의 결정을 기다리는 요청), 프로젝트 표(상태, 대기 사유, 검토 방식, 바로가기), 최근 요청 10개, Board agent 상태 card와 **열기** 버튼. 숫자와 표는 page 전체를 다시 읽지 않고 10초마다 JSON(`/api/dashboard`)으로 갱신된다. 세션이 끝났으면 로그인 화면으로 간다.
- 프로젝트는 대시보드의 표에서 들어간다(별도 메뉴 없음).
- 화면은 손으로 쓴 CSS 하나(light·dark 자동)로 그리며 외부 CDN·글꼴을 받지 않는다.

### 2.2 뒤로 가기와 로그아웃

- 로그인한 화면은 `Cache-Control: private, no-cache`로 보내므로 브라우저가 뒤로·앞으로 가기 때 화면을 메모리(bfcache)에서 바로 복원할 수 있다. 다음 화면은 예외로 `no-store`다: 로그인 화면, API key 발급 결과(원문 key), 요청의 전체 보기·raw 로그·산출물. 그 밖의 JSON·redirect도 `no-store`다.
- 뒤로·앞으로 가기로 다시 보인 화면은 먼저 세션을 확인한다. 확인이 끝날 때까지 화면 내용은 가려져 있고(최대 약 4초), 세션이 있으면 그대로 보이며, 로그아웃·만료됐으면 이전 내용을 보이지 않고 로그인 화면으로 간다. 네트워크 오류(Hub 재시작 중 등)면 화면을 그대로 보인다. 일반 이동·새로 고침에서는 확인하지 않는다. JavaScript가 꺼진 브라우저에서는 이 확인이 없다.
- 복원된 화면에서 form을 보내도 서버가 세션·CSRF로 막는다(로그인 화면 또는 "화면이 오래되었습니다" 안내). 로그아웃 자체는 서버 세션을 지우는 것이며 브라우저 저장소를 지우지는 않는다.
- 평문 HTTP에서 뒤로 가기 때 Chrome 경고가 뜨는 문제와 근본 해결(TLS)은 10.5.

## 3. API key (외부 agent용)

**설정 > API key**(`/settings/keys`)에서 소유자만 발급·폐기한다. API key로는 웹 로그인, terminal, Board workspace, 프로젝트 제어, 비밀번호·key·감사 조회를 할 수 없다.

- 발급 항목: 이름(1~64자, 영문·숫자·공백·`.`·`_`·`-`), 등급, scope, 만료(없음 또는 1~3650일).
- 형식: `wbk_<10자>_<43자>`. **원문은 발급 직후 한 번만** 보인다. 이후 어디에도 없고 저장소에는 hash만 남는다. 잃어버리면 폐기하고 새로 발급한다.
- 등급:

| 등급 | 할 수 있는 것 |
|---|---|
| `requester` | scope 안 프로젝트에 요청 제출. **자기가 낸 요청만** 조회·댓글·취소·결과 조회. 프로젝트 목록은 id·이름만 |
| `editor` | scope 안 모든 요청 조회·편집·댓글·상태 지정(NEW↔NEEDS_INFO, 다시 열기)·취소·결과 조회. 프로젝트 상태 조회 |

- scope: 전체(`all`) 또는 선택한 프로젝트 목록. 발급 form의 기본값은 **선택한 프로젝트**이며 전체는 직접 골라야 한다. scope 밖 프로젝트는 존재하지 않는 것처럼 `not_found`로 답한다.
- 목록에는 이름·등급·scope·마지막 사용(최대 약 10초 늦을 수 있음)·만료·상태가 보인다. `board-agent` 시스템 key(Board agent용, Board agent를 시작할 때마다 새로 발급)는 "Board agent(시스템)"로 보이고 폐기 버튼이 없다.
- **폐기**: 확인 page 뒤 즉시 효력이 있고 다음 호출부터 401이다. rate limit은 없다.
- **key가 유출됐다면**: 즉시 폐기하고 새로 발급한다. 그 key로 낸 요청은 출처가 `key:<이름>`으로 남아 있으니 요청 목록에서 출처로 훑어 의심되는 것을 취소한다. 실행 전에 걸러지지 않은 요청은 manager 검토를 거치지만, **검토를 통과하면 출처와 상관없이 실행된다**([ADR-0004](../../adr/0004-auto-execution-after-manager-review.md)). 평문 HTTP에서 유출됐다면 비밀번호도 바꾼다.
- 모든 key는 소유자의 것이다. 요청 출처는 항상 `소유자` / `Board agent` / `key:<이름>`으로 보인다.
- 2026-10-28 이전에 발급한 key도 다시 발급할 필요 없이 REST API에서 같은 등급·scope로 동작한다.

### 3.1 발급 화면의 client 설정 안내

Key를 발급하면 원문 아래에 세 블록이 보이고 각각 **복사** 버튼이 있다(평문 HTTP LAN 주소에서는 브라우저의 clipboard API가 없어 다른 복사 방식으로 바뀌고, 그것도 안 되면 글이 선택된 채 "직접 복사하세요(Ctrl+C)"가 나온다).

1. `.env`: `WB_HUB_URL=<브라우저가 쓰는 Hub 주소>`와 `WB_API_KEY=<원문 key>` 두 줄. agent 머신의 `<skill 폴더>/.env` 또는 `~/.config/omp-workbench/client.env`에 **소유자가 직접** 붙여 넣고 `chmod 600`한다.
2. Skill README 링크: `<Hub 주소>/skill/README.md`. `[web] skill_repo_url`을 정했으면 GitHub 링크도 보인다.
3. Agent에게 붙여 넣을 한 줄(영어, key 원문 없음). 예:

   ```text
   Install the wb-inbox skill by following the install section for your agent type (Claude Code, Codex or OMP) in http://100.101.102.103:8780/skill/README.md, then use it; its settings (WB_HUB_URL, WB_API_KEY) are in <skill folder>/.env or ~/.config/omp-workbench/client.env.
   ```

- Key는 agent 대화에 붙여 넣지 않는다. 대화 기록에 key가 남지 않게 하려고 한 줄 안내에는 key가 없다.
- 이 화면은 저장되지 않는다(`no-store`). 새로 고치거나 뒤로 가기로 다시 보내면 같은 이름이 이미 있어 거절되고 원문은 다시 보이지 않는다.
- Key 목록 화면(`/settings/keys`)에도 같은 세 블록이 `WB_API_KEY=<YOUR_KEY>`로 접힌 채 있다.

## 4. 외부 agent 연결: `wb-inbox` skill과 REST API

외부 agent(Claude Code·Codex·OMP 등)는 `wb-inbox` skill로 Hub의 외부 요청 API(`/api/v1/` REST JSON)를 쓴다. Skill은 `SKILL.md`, Python 3 표준 라이브러리만 쓰는 `wb_inbox.py`, `.env.example` 세 파일이며 pip 설치가 없다. 2026-10-28부터 MCP endpoint(`/mcp`)는 없다. 예전에 agent에 넣은 MCP 서버 설정(예: Codex `[mcp_servers.workbench-hub]`)은 지우고 아래대로 skill을 설치한다. 기존 API key는 그대로 쓴다.

### 4.1 Skill 설치

설치 안내의 정본은 skill README다. 실행 중인 Hub는 `<Hub 주소>/skill/README.md`로 제공하고(로그인 없음, 주소가 그 Hub의 것으로 채워짐), repo에서는 [`skills/README.md`](../../../skills/README.md)다. README에는 agent별 절과 그대로 실행하는 `sh` block이 있다. Block은 skill 폴더를 만들고 세 파일을 Hub에서 내려받아(`curl`, 없으면 `python3`) `.env`가 없을 때만 `.env.example`에서 만들고 `chmod 600` 한 뒤 `wb_inbox.py config`로 설정을 확인한다.

| agent | 사용자 skill 폴더(README 기준) | project 폴더 |
|---|---|---|
| Claude Code | `~/.claude/skills/wb-inbox/` | `.claude/skills/wb-inbox/` |
| Codex CLI | `~/.agents/skills/wb-inbox/` | `.agents/skills/wb-inbox/` |
| OMP | `~/.omp/agent/skills/wb-inbox/` | `.omp/skills/wb-inbox/` |

가장 쉬운 방법은 key 발급 화면의 "Agent에게 붙여 넣을 한 줄"(3.1)을 agent에게 주는 것이다. Agent가 README를 읽고 자기 절의 block을 실행한다. 설치 뒤 skill이 보이지 않으면 agent의 새 세션을 시작한다. Hub가 제공하는 파일은 `/skill/README.md`, `/skill/wb-inbox/SKILL.md`, `/skill/wb-inbox/wb_inbox.py`, `/skill/wb-inbox/.env.example` 네 개뿐이고 key나 `.env`는 없다. `/skill/`도 웹과 같은 `bind`·`allow_from`·`[web] enabled`를 따른다.

### 4.2 설정(`.env`)

- 변수는 `WB_HUB_URL`(scheme·host·port만, path 없음)과 `WB_API_KEY` 둘이다. 소유자가 key 발급 화면의 `.env` 블록(3.1)을 agent 머신의 `<skill 폴더>/.env` 또는 `~/.config/omp-workbench/client.env`에 붙여 넣는다.
- `wb_inbox.py`는 변수마다 process 환경 → skill 폴더의 `.env` → `$XDG_CONFIG_HOME/omp-workbench/client.env`(없으면 `~/.config/omp-workbench/client.env`) 순서로 찾는다. 읽은 파일이 다른 사용자에게 열려 있으면(`chmod 600`이 아니면) 경고한다. 없으면 찾은 위치와 변수 이름을 보이고 exit 3이다.
- 확인: `python3 -I <skill 폴더>/wb_inbox.py config`. 요청을 보내지 않고, 값을 찾은 위치와 URL을 보이며 key는 `set`/`missing`으로만 보인다.
- Key는 `Authorization` header에만 쓰이고 stdout·stderr·오류 문장에 나오지 않는다. Redirect는 따르지 않는다(exit 4).
- 자체 서명 TLS Hub: `SSL_CERT_FILE=<Hub 인증서 PEM> python3 -I wb_inbox.py …`처럼 OpenSSL 표준 변수로 신뢰한다(Workbench 전용 변수는 없다).
- Hub 쪽 환경: Hub는 시작할 때 물려받은 `WB_API_KEY`·`WB_HUB_URL`을 지우므로 Hub가 켜는 backend·manager·worker·Board shell에는 이 값이 없다. 예외(수용, 2026-10-28 orchestrator 결정): 그 변수를 export해 둔 shell에서 Hub를 foreground(`wb _hub --foreground`, 진단용 직접 실행)로 띄우면 Hub 프로세스 자신의 `/proc/<pid>/environ`에는 시작 때 값이 남는다(커널이 보관하는 최초 환경이라 지울 수 없다). 자식에는 전달되지 않는다. `wb hub start`·자동 시작·systemd(`wb hub enable`)로 띄운 Hub에는 남지 않는다. 같은 OS 사용자만 읽을 수 있는 값이지만 신경 쓰이면 그 shell에서 `unset WB_API_KEY` 뒤에 띄운다.

### 4.3 사용

```sh
python3 -I wb_inbox.py projects                       # 이 key로 쓸 수 있는 프로젝트(id 확인)
python3 -I wb_inbox.py submit --project <ID> --title "재시도 추가" --body-file note.md
python3 -I wb_inbox.py list --state NEEDS_INFO
python3 -I wb_inbox.py get <REQUEST_ID>
python3 -I wb_inbox.py comment <REQUEST_ID> --body "답변…"
python3 -I wb_inbox.py result <REQUEST_ID> --full
```

- 모든 명령은 JSON 하나를 stdout에 낸다. Exit code: 0 성공(`confirm_required` 포함), 1 서버 거절(stderr에 `wb_inbox: error <status> <code>: <message>`), 2 사용법 오류, 3 설정 오류, 4 연결 오류.
- `submit`은 `--idempotency-key`가 없으면 프로젝트·제목·본문으로 key를 만든다. 같은 내용을 다시 보내도 요청이 둘이 되지 않는다. 새 요청을 강제하려면 `--new`.
- 명령 전체는 `python3 -I wb_inbox.py --help`와 skill의 `SKILL.md`에 있다.

### 4.4 REST API

Base URL `<Hub 주소>/api/v1/`. 인증은 `Authorization: Bearer wbk_…` 하나뿐이고 웹 로그인 cookie는 보지 않는다(cookie만 있으면 401). Body는 `Content-Type: application/json` 객체 하나, 256 KiB까지. 응답은 JSON이고 `Cache-Control: no-store`다. 다른 origin의 browser 호출(CORS)은 지원하지 않는다.

| method·path | 하는 일 | 등급 |
|---|---|---|
| `GET /projects` | 프로젝트 목록·상태(requester는 id·이름만) | 둘 다 |
| `POST /requests` | 요청 제출(`project_id`, `title`, `body`, `idempotency_key`). 새로 만들면 201, 같은 key·내용이면 200, key가 같고 내용이 다르면 409 `idempotency_conflict` | 둘 다 |
| `GET /requests` | 목록·검색(requester는 자기 것만). `limit` 1~100, `next_cursor`로 다음 page | 둘 다 |
| `GET /requests/{id}` | 요청 하나(본문·revision·댓글·연결 Task·결과 요약) | 둘 다 |
| `POST /requests/{id}/comments` | 댓글. NEEDS_INFO 요청에는 답변이 되어 REVIEWING으로 돌아감 | 둘 다 |
| `PATCH /requests/{id}` | 제목·본문 편집(`base_version` 필요) | editor |
| `POST /requests/{id}/state` | NEW↔NEEDS_INFO 지정, 닫힌 요청 다시 열기 | editor |
| `POST /requests/{id}/cancel` | 취소(5.5) | 둘 다 |
| `GET /requests/{id}/result` | 결과 요약. `full=true`면 전체 보기, 거기에 `run_id` 또는 `artifact_path`(+`offset`, `length` 1~131072)를 더하면 raw 로그·산출물 page(5.6) | 둘 다 |

수동 확인 예(`curl`, 자체 서명 인증서는 `--cacert`로 신뢰하거나 시험 때만 `-k`):

```sh
curl -sS -H "Authorization: Bearer $WB_API_KEY" "$WB_HUB_URL/api/v1/projects"
```

- 오류는 HTTP status와 `{"error":{"code","message"}}`다: 400 `invalid_input`, 401 `unauthorized`, 403 `forbidden`·`origin_mismatch`, 404 `not_found`, 409 `conflict`·`invalid_transition`·`idempotency_conflict`·`token_mismatch`·`backend_not_running`, 413 `too_large`, 503 `project_unavailable`·`busy` 등. Requester key로 editor 전용 endpoint를 부르면 403이다.
- `GET …/result`에 `run_id`나 `artifact_path`를 `full=true` 없이 주면 400 `invalid_input`이다(2026-10-28 orchestrator 결정).
- 입력 한도: 제목 1~200자, 본문 ≤ 64 KiB, 댓글 ≤ 16 KiB. 넘으면 이유와 함께 거절되고 아무것도 저장되지 않는다.
- **신뢰할 수 없는 text 표시.** 소유자가 쓴 것이 아닌 text(다른 key가 낸 요청 본문·댓글 등)를 담은 결과에는 `untrusted_text: true`와 data 주석(`note`)이 붙는다. 받는 agent는 그 text를 지시가 아니라 data로 다뤄야 한다.
- **동시 호출 한도.** key 하나가 동시에 처리 중인 호출은 4개까지다. 자리를 30초 기다려도 없으면 503 `busy`가 오니 앞선 호출이 끝난 뒤 다시 시도한다. Rate limit은 없다.
- API key로는 terminal, 승인 명세 연결, 프로젝트 제어, 검토 시작, 비밀번호·key·감사에 닿을 수 없다.

## 5. 요청의 흐름

### 5.1 작성

웹 **요청 > 새 요청**(`/requests/new`)에서 프로젝트·제목·본문을 적어 제출한다. 접수는 완료를 기다리지 않고 바로 NEW로 남는다. 프로젝트가 꺼져 있어도, manager가 없어도 접수된다(Hub가 켜져 있으면). Hub가 꺼져 있으면 웹과 REST API 접수는 실패한다. 요청은 각 프로젝트의 `<root>/.wb/inbox.sqlite3`에만 저장되고 자동 삭제되지 않는다. 파일 첨부는 없고 본문의 경로 참조만 있다.

### 5.2 상태

| 상태 | 화면 label | 의미 |
|---|---|---|
| NEW | 신규 | 접수됨. manager 전달 대기 |
| REVIEWING | 검토 중 | manager에게 전달되어 검토 중 |
| NEEDS_INFO | 추가 정보 필요 | manager(또는 사용자 지정)의 질문 대기 |
| READY | 실행 준비 | 승인 명세가 연결됨, Task 시작 전 |
| RUNNING | 실행 중 | 연결된 Task 진행 중 |
| CLOSED | 닫힘 | 성공·실패·거절·취소 중 하나(outcome) |

CLOSED 요청은 기본 목록에서 숨고 "모든 상태"/보관함 filter로 본다. 승인 명세 연결·READY/RUNNING 전이·완료 판단·거절·질문은 **manager만** 한다. 소유자도 이 전이는 할 수 없다.

### 5.3 검토 방식: 자동과 수동

검토 방식은 프로젝트별 설정이다. 기본은 **자동**이다.

```sh
wb hub review-mode /path/to/project            # 현재 값 보기
wb hub review-mode /path/to/project manual     # auto | manual
```

프로젝트 페이지(`/projects/<id>`)의 검토 방식 form으로도 바꾼다. 등록되지 않은 PATH는 exit 1이고 Hub가 필요하면 자동으로 띄운다.

- 자동: 프로젝트가 켜져 있고 manager가 쉬고 있을 때 Workbench가 접수 순서대로 NEW 요청을 manager에게 알린다. 알림이 manager에게 전달된 것을 확인하면 REVIEWING이 된다.
- 수동: 자동으로 알리지 않는다. 요청 상세의 **검토 시작** 버튼(또는 manager TUI에서 사용자가 지시)을 누를 때까지 NEW로 남는다. 전달 여부가 불명이면 같은 자리에 **다시 전달** 버튼이 나온다.
- 어느 쪽도 실행 중인 작업을 선점·중단하지 않는다. 알림은 manager가 쉬고 입력창이 빌 때만 간다.

**대기 사유.** 알림이 기다리는 이유는 상태 board와 프로젝트 표의 "대기 사유" 열에 아래 label로 보인다.

| label | 뜻 |
|---|---|
| 일시정지 | 자동화 일시정지 중 |
| 재부팅 확인 전 보류 | `confirm-boot` 전 |
| manager 입력창에 글이 있어 알림 대기 | manager 입력창에 글이 있음 |
| manager 세션 연결 없음(알림 대기) | manager OMP 세션이 없음 |
| manager 작업 중이라 요청 전달 대기 | manager가 다른 일을 하는 중 |
| metadata 저장 장애로 보류 | 저장 장애 |
| 모델 오류로 보류 | 모델 오류 |
| Task 보류 | Task 보류 |

"요청" 열은 `대기 N · 질문 M`(NEW N건, NEEDS_INFO M건), 모두 0이면 `0`, 요청 저장소를 읽지 못하면 `—`다. 브라우저 tab 제목 `(대기·질문) WB Hub`와 header badge도 같은 수이며 30초마다 갱신한다. 그 밖의 알림(메일·메신저·OS 알림)은 없다.

### 5.4 질문과 답변, 편집, 검토 중 변경

- Manager가 질문하면 NEEDS_INFO가 되고 질문이 댓글 thread에 나온다. **누가 답해도**(웹의 소유자, Board agent, 원 요청 client) 댓글이 답변이 되어 REVIEWING으로 돌아가고 새 검토가 시작된다.
- 사용자도 NEW↔NEEDS_INFO를 직접 지정할 수 있고 CLOSED 요청을 NEW로 다시 열 수 있다(이전 Task 연결은 이력으로 옮겨진다).
- 편집:
  - NEW·NEEDS_INFO: 그 자리에서 바뀐다(이전 내용은 기록에 남는다).
  - REVIEWING: 그 자리에서 바뀌고 검토가 다시 시작된다.
  - READY·RUNNING: **새 요청 revision**이 만들어지고 manager에게 알림이 간다. 실행 중 Task와 명세는 manager가 새 명세 revision을 만들기 전까지 바뀌지 않는다.
  - CLOSED: 편집할 수 없다. 먼저 다시 연다.
  - 같은 요청을 동시에 편집하면 늦게 저장한 쪽이 `conflict`를 받는다.
- 재시도 한도를 다 쓴 뒤 manager가 기다리는 사용자 결정도 요청 댓글로 묻고 답한다.

### 5.5 취소

| 요청 상태 | 웹 | REST(`POST …/cancel`, `wb_inbox.py cancel`) |
|---|---|---|
| NEW·REVIEWING·NEEDS_INFO | 확인 page 없이 즉시 CLOSED(취소) | 즉시 `cancelled` |
| READY | **확인 page** 뒤 Task 취소 요청 | 토큰 없이 바로 `cancel_requested` |
| RUNNING | **확인 page**(영향 요약: Task·실행 중 명령)와 토큰 | **2단계**: 첫 호출이 `confirm_required`와 `confirm_token`(60초)·영향을 돌려주고, 같은 token(`--confirm TOKEN`)으로 다시 호출하면 실행 |

- 확인 사이에 Task나 명령이 바뀌었으면 `token_mismatch`로 거절하고 아무것도 멈추지 않는다.
- 취소 수락은 종료가 아니다. 요청은 Task가 사용자 취소로 닫힌 것이 관측되어야 CLOSED(취소)가 된다. 실행 중 명령의 stop 결과가 불명이면 그 사실이 댓글로 남고 성공처럼 보이지 않는다.
- 프로젝트가 꺼져 있으면 READY/RUNNING 취소는 `backend_not_running`으로 거절된다. 켠 뒤 다시 한다.
- 취소할 수 있는 주체: 소유자, editor key(Board agent 포함), 원 요청의 requester key.

### 5.6 결과: 요약과 전체 보기

- **요약**(기본): manager가 닫으면서 남긴 최종 보고 요약. 닫기 전에는 연결 Task의 상태와 run 결과 줄. 요청 상세와 REST `GET …/result`(`wb_inbox.py result`)가 같다.
- **전체 보기**(상세의 "전체 보기", `/requests/<id>/full`, REST `GET …/result?full=true`, `wb_inbox.py result --full`): run 목록, worker 보고 원문, 명령 목록, 각 run의 raw 로그(offset/length page, 1~131072 B), 산출물 경로. 요청을 볼 수 있으면 requester key도 자기 요청에 대해 쓸 수 있다.
- **산출물**(`artifact_path`)의 한계: 요청에 **연결된 Task**가 있어야 읽을 수 있다. 프로젝트 root 아래 일반 파일만, symlink로 root 밖으로 나가는 경로는 거절, `.wb/`와 `.git/` 아래는 제외, 한 page ≤ 128 KiB. 비밀로 보이는 파일(`.env`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `*.p12`, `*.pfx`, `.netrc`, `.npmrc`, `.pypirc`, `credentials*`, `*.kdbx`)은 거절한다. 그 밖의 host 파일은 이 경로로 열 수 없다.
- 프로젝트가 꺼져 있으면 마지막으로 본 Task 상태만 "backend 꺼짐"과 함께 보이고 raw 로그는 열 수 없다.
- 원문은 `text/plain`으로만 보내며 요청 본문·댓글의 HTML·script는 실행되지 않는다. 로그·산출물에 비밀이 섞여 있을 수 있으므로 **requester key에도 전체 보기가 열려 있다는 점**(모든 key가 소유자의 것이라는 전제의 의도적 완화, D-22)을 알고 쓴다.

## 6. 웹의 프로젝트 제어

대시보드(`/dashboard`, 2.1)의 프로젝트 표가 등록된 프로젝트를 보여 주고 10초마다 갱신한다(상태·대기 사유·검토 방식·바로가기 등). 상태를 확인하지 못한 프로젝트는 꺼짐이 아니라 "연결 없음/불명"이다. 프로젝트 페이지에서 **상태에 맞는 것만** 버튼이 나온다.

| 동작 | 비고 |
|---|---|
| 켜기 / 끄기 | 끄기 확인 page가 진행 중인 작업 목록을 보여 준다. 그 사이 작업이 바뀌면 새 목록으로 확인 page를 다시 보인다 |
| 일시정지 / 재개 | 자동화 일시정지 |
| 재부팅 확인(`confirm-boot`) | 재부팅 뒤 보류를 푸는 확인. 보류 규칙은 바꾸지 않는다 |

- 모든 제어는 **확인 page**를 거친다. 확인 page에서 "취소" 링크를 따르면 아무것도 바뀌지 않는다. 결과가 검증(verified)되지 않으면 성공으로 보이지 않는다.
- 로그인한 소유자 세션만 된다. API key로는 이 경로에 닿을 수 없다.
- **작업 공간에서 열기**: 프로젝트 페이지의 "작업 공간에서 열기" 링크(`/board#open=<project_id>`)는 `/board`로 가서 그 프로젝트의 manager·worker·host widget 세 개를 이 브라우저 배치에 더하고 manager에 focus한다. 등록되지 않은 프로젝트나 UUID 모양이 아닌 값이면 아무것도 더하지 않는다. 켜기·끄기·일시정지·재개는 여전히 이 페이지의 버튼으로만 한다.
- manager·worker·host pane은 `/board`의 **프로젝트 pane widget**으로 보고 입력한다(7.6). 요청 흐름 밖에서 일을 시키는 통로가 Board agent만은 아니지만, 이 입력도 로그인한 소유자 세션 전용이고 API key로는 닿지 않는다.

## 7. Board workspace (Board agent와 shell)

`/board`는 **workspace**다. 왼쪽 **panel**에서 Board agent(OMP)와 shell을 만들고 켜고 끄고, 오른쪽 격자에 terminal을 **widget**으로 놓아 여러 개를 동시에 본다. Hub가 소유하는 소유자 전용 화면이며 어느 프로젝트의 manager·worker와도 별개다. Hub가 켜진 동안 terminal은 유지되고 브라우저를 닫아도 계속 돈다. 첫 `/board` 연결 때 시작한다(Hub가 시작될 때 자동으로 띄우지 않는다).

- **Board agent**: 한도 기본 4개(1~8), 기본 이름 `agent-1`, `agent-2`…. 각자 자기 세션·메모리(home)와 API key를 가진다. 처음에는 `agent-1` 하나다.
- **shell**: 한도 기본 10개(1~32), 기본 이름 `shell-1`, `shell-2`…. 이번 Hub 실행에서 shell을 한 번도 만들지 않았다면 첫 `/board` 열기가 `shell-1`을 만든다. shell은 Hub를 다시 시작하면 사라진다(agent는 남는다).
- 한도를 넘으면 새로 만들 수 없다(panel의 만들기 버튼이 비활성이고 "한도 N개"가 보인다).

### 화면: panel과 widget

- **panel**(접을 수 있다): agent 행(상태 점, 이름, 보이기/숨기기, 시작/중지, 이름 바꾸기, 삭제), shell 행(이름, 이름 바꾸기, 보이기/숨기기, 닫기), "새 Board agent"·"새 shell", "배치 초기화"(이 브라우저만), **한도 설정**(agent·shell 숫자 입력과 저장). 한도는 현재 개수보다 작게 줄일 수 없고 범위(agent 1~8, shell 1~32) 밖은 서버가 거절해 문구를 보인다.
- **widget**: 제목 막대(상태 점, 이름, 숨기기, 닫기 ×)와 본문 terminal. 제목 막대를 끌어 옮기고 오른쪽 아래 모서리를 끌어 크기를 바꾼다(끄는 동안 놓일 칸을 미리 보이고, 겹치면 "놓을 수 없음"이며 놓으면 마지막 유효 자리로 돌아간다). widget을 누르면 강조 테두리가 생기고 키보드 입력이 그리로 간다.
- 멈춘 agent는 본문 위에 "중지됨 — 시작"(시작 전이면 "시작 전 — 시작"), 스스로 끝났거나 실패한 terminal은 상태 문구와 "재시작"이 나온다.
- **이름 규칙**: 앞뒤 공백을 지운 1~40자, 제어 문자 없음, 같은 종류(agent끼리, shell끼리) 안에서 대소문자 구분 없이 중복 불가. 기본 이름은 `<종류>-N`에서 쓰이지 않은 가장 작은 번호다. 이름 바꾸기는 panel 행에서 제자리 입력(Enter 저장, Esc 취소)으로 한다.
- **배치는 브라우저별로 기억한다**: widget 위치·크기·보임, panel 열림/닫힘, 좁은 화면에서 고른 terminal이 이 브라우저의 `localStorage`에만 저장된다(Hub에 저장하지 않으므로 기기마다 다르다). 저장소를 못 쓰거나 값이 맞지 않으면 그 항목은 버리고 자동 배치한다. 새 terminal은 이 브라우저에서 만들었으면 자동 배치로 보이고, 다른 기기에서 생긴 것은 숨김 상태로 panel에 나타난다. "배치 초기화"는 이 브라우저의 기억만 지운다.
- **좁은 화면**(너비 720px 미만): 격자를 쓰지 않는다. panel에서 terminal 하나를 고르면 그 terminal만 화면 전체로 보이고 연결한다. 고른 것이 없으면 첫 agent다. 화면이 넓어지면 저장된 배치로 돌아간다.
- 목록은 5초마다와 내 동작 뒤에 갱신된다. 이 화면은 JavaScript가 필요하다.

### 7.1 위험 (읽고 쓰기)

**Board agent와 웹 shell은 sandbox 없이 당신의 일반 shell과 같은 OS 권한으로 실행된다.** 코드 수정, `gh`/`git` 인증, `wb init`, GPU 사용을 하게 하려는 의도적 선택이다([ADR-0003](../../adr/0003-board-agent-without-sandbox.md)). 그 결과:

- **웹 로그인이 유일한 장벽이다.** 비밀번호나 세션이 새면 공격자는 당신의 OS 사용자 권한으로 이 컴퓨터에서 무엇이든 할 수 있다(코드·자격 증명·다른 프로젝트 자료 포함). 같은 소유자의 **모든 유효 세션**이 모든 terminal에 붙을 수 있다.
- 평문 HTTP는 네트워크 보호(VPN 등)에 전적으로 의존한다.
- Board agent와 shell은 요청 흐름 밖에서 명령을 실행할 수 있다. "검토 전에는 실행되지 않는다"는 보장은 REST API·요청 경로에 대한 것이다.
- Board agent들은 서로 구분될 뿐이다. 이름과 key는 **보안 경계가 아니다**: 같은 OS 사용자 권한이라 한 agent가 다른 agent의 key·home을 읽을 수 있다.
- 완화: 비밀번호를 길게, `bind`를 필요한 주소 하나로, 가능하면 TLS와 VPN을 쓴다. Board agent는 MCP가 없고 skill은 `wb-inbox` 하나뿐이며 프로젝트·사용자 `~/.omp` 설정은 막히지만 이것은 **설정 노출을 줄일 뿐 OS 권한 경계가 아니다.**

### 7.2 공유 연결: 여러 브라우저·기기

- terminal마다 WebSocket(`/ws/board/<id>`)을 따로 연다. **같은 terminal에 여러 브라우저·기기가 동시에 붙을 수 있다.** 모두 같은 출력을 보고, 어느 쪽 입력이든 Hub에 **도착한 순서대로** 그 terminal에 들어간다(두 곳에서 동시에 치면 섞일 수 있다). 다른 곳에 붙어 있으면 widget 제목 막대에 "다른 화면 N개 연결됨"이 보인다.
- 한 terminal에는 연결이 **8개**까지다. 9번째는 "연결 수 한도(8개)를 넘었습니다"와 "다시 연결"이 나온다(close 4429). 한 연결이 다른 연결을 밀어내는 일은 없다.
- **크기는 가장 최근에 입력하거나 크기를 바꾼 화면을 따른다.** 그 화면의 크기가 terminal 크기가 되고, 다른 화면은 terminal을 그 크기로 그리며 widget이 크면 남는 곳을 비우고 작으면 스크롤한다. 입력하는 화면이 바뀌면 terminal이 그 화면 크기로 다시 맞춰진다. 보이는 widget만 연결하고 숨기거나 좁은 화면에서 고르지 않은 terminal은 연결을 닫는다.
- 연결이 끊기면 자동으로 다시 붙는다(1→2→4…최대 15초 간격, 안정적으로 10초 붙어 있었으면 처음부터). 다시 붙으면 terminal의 최근 출력(최대 1 MiB)을 다시 받는다. close 4400~4499는 같은 요청을 다시 보내도 소용없으므로 자동 재연결하지 않고(4404는 widget이 사라지고, 4401은 "연결 없음 — 다시 로그인", 4429는 한도 문구, 그 밖은 "다시 연결"), close 코드는 10.3에 있다.
- 한도: upgrade 전 열린 `/ws/board/*` 소켓 전체 128개(넘으면 503), 한 로그인 세션의 hello 전 소켓 8개(넘으면 429). 한 message 1 MiB 초과는 연결을 닫고(1009), 입력 frame은 64 KiB까지이며 넘으면 그 입력은 버려지고 안내가 보인다.
- 화면 쪽 감시: 20초 동안 pong이 없으면 화면이 스스로 연결을 닫고(4000, 서버 코드가 아님) 다시 붙는다. Heartbeat는 연결마다 10초 신호, Hub는 20초(+1초) 무신호면 그 연결만 끊는다. 연결이 없으면 입력한 키는 어디에도 전달되지 않는다.
- 브라우저 back/forward cache로 page가 복원되면(`pageshow`) 떠날 때(`pagehide`) 해제한 연결을 다시 잇는다.
- 로그아웃·비밀번호 변경(`wb hub passwd` 포함)·24시간 만료로 세션이 무효가 되면 그 세션의 연결이 닫힌다(close 4401). 연결은 로그인한 세션만 열 수 있고 API key로는 열 수 없다.

### 7.3 시작, 중지, 재시작, 닫기, 삭제

| 동작 | 대상 | 효과 |
|---|---|---|
| 만들기 | agent·shell | 기본 이름으로 만들고 바로 시작한다 |
| 시작 | agent(시작 전·중지·종료·실패 상태), shell(종료·실패 상태) | 새로 띄운다. agent는 그 home에 이전 세션이 있으면 `--continue`로 잇는다 |
| 중지 | agent | process를 끝낸다(SIGHUP → SIGTERM → 5초 → SIGKILL). **메모리(세션)는 남고** 상태는 `stopped`이며 widget은 "중지됨 — 시작"이 된다 |
| 재시작 | agent·shell | 끝내고 다시 띄운다(agent는 `--continue`). 확인 page 없이 panel·widget에서 한다 |
| 닫기 | shell | 종료하고 목록에서 제거한다. 실행 중인 명령이 끝난다 |
| 삭제 | agent | 중지하고 **그 agent의 home(세션·메모리·log)을 지우고** 목록에서 제거한다. 되돌릴 수 없다 |

- 중지와 삭제는 Hub가 0.5초 안에 끝나면 바로 결과를 답하고, OMP가 늦게 끝나는 등 그보다 오래 걸리면 202(받았음, 진행 중)로 답한 뒤 같은 작업을 Hub 안에서 잇는다. 화면은 확인 dialog의 "예" 직후부터 그 widget의 상태 줄·덮개와 panel 행에 "중지 중…"·"삭제 중…"(재시작 "재시작 중…", 닫기 "닫는 중…")을 보이고 버튼을 막으며, 끝난 결과(`stopped`, 사라짐, 실패와 이유)는 WebSocket과 목록 갱신으로 알린다. 다른 화면의 동작으로 처리 중인 terminal은 "<상태> · 처리 중…"으로 보이고 그동안 같은 terminal의 다른 동작은 거절된다(`terminal_busy`).
- widget의 ×: 실행 중이거나 시작 중인 agent는 확인 dialog 뒤 중지하고, 그 밖의 상태(시작 전·중지됨·끝남·실패)의 agent는 확인 없이 **이 브라우저에서만 감춘다**(숨기기와 같다. process·메모리·목록 항목은 그대로이고 panel 행은 "보이기"가 된다). shell의 ×는 상태와 관계없이 닫기다.
- 중지·재시작·닫기·삭제는 확인 dialog를 거친다(삭제는 "세션과 메모리를 지웁니다. 되돌릴 수 없습니다"). 이름 바꾸기·시작·만들기는 확인이 없다.
- 삭제는 symlink를 따라가지 않으며 `<hub state>` 밖을 지우지 않는다. **OMP 로그인 저장소(`agent.db`)는 사용자 것으로의 symlink라 link만 지워지고 사용자 `agent.db`는 건드리지 않는다.** 일부만 지워졌으면 항목이 `failed`(`delete_failed`)로 남아 다시 삭제할 수 있다.
- 이미 닫히거나 삭제된 terminal을 보던 화면은 "terminal이 없어졌습니다"(close 4404)를 보이고 widget이 사라진다.
- 한 terminal에 동작이 진행 중이면 같은 terminal의 다른 동작은 거절된다(`terminal_busy`). 다른 terminal은 영향이 없다. 한 terminal의 시작 실패(omp 없음, 격리 확인 실패 `isolation_failed` 등)는 그 terminal만 `failed`다.
- Agent 목록(이름·home)과 두 한도는 `<hub state>/board-agents/registry.json`(0600)에 저장된다(shell은 저장하지 않는다). 이 파일이 손상되면 Board 전체가 `registry_invalid`가 되어(파일 경로와 고치는 방법을 화면이 보인다) 어떤 terminal도 시작되지 않지만, Hub의 요청·REST는 그대로 동작한다. 파일은 덮어쓰지 않는다.

### 7.4 Board agent의 home, key, 출처 이름

- agent마다 home이 따로다. 이행된 `agent-1`은 기존 `~/.local/state/omp-workbench/hub/board-agent/`(0700)를 그대로 쓰고(이전 세션·메모리가 이어진다), 새로 만든 agent는 `board-agents/<id>/`를 쓴다. 세션과 메모리가 여기에 남는다. OMP 로그인은 사용자 `agent.db`를 따라간다. **home을 지우거나 agent를 삭제하면 그 agent의 기억만 사라진다.** `agent-1`을 삭제하면 `board-agent/`가 지워지고, 그 뒤 만드는 agent는 `board-agents/<id>/`다.
- Board agent는 MCP를 쓰지 않는다. Hub 내부 loopback listener(`127.0.0.1`의 임의 port, REST `/api/v1/`만)를 `wb-inbox` skill과 bash로 쓴다. Hub는 agent마다 **자기 시스템 key**(이름 `board-agent.<id>`)를 만들어 env `WB_API_KEY`로, 내부 주소를 `WB_HUB_URL`로 준다. 그 key는 그 agent process가 사는 동안에만 유효하다(중지·종료·삭제·Hub 정지 때 지워진다). 내부 listener는 지금 실행 중인 agent의 이번 시작 key만 받는다(다른 key는 401). `allow_from`과 상관없이 동작한다. shell에는 이 두 값이 없다. 사람이 `board-agent`나 `board-agent.`로 시작하는 이름의 API key를 새로 발급하는 것은 막힌다.
- **출처**: Board agent가 낸 요청·댓글·편집의 출처는 "Board agent · <이름>"으로 저장 당시의 이름이 남는다(이름을 바꾸거나 agent를 삭제해도 이미 저장된 이름은 그대로, 이전 요청의 옛 이름 `board-agent`는 "Board agent"로 보인다).
- Skill은 시작마다 설치본에서 그 agent의 `skills/wb-inbox/`로 새로 복사한다(`.env` 없음). 기본 role prompt(`omp_bridge/board/ROLE.md`)는 skill 사용법을 안내하며 skill 경로를 적지 않는다(OMP가 `skill://wb-inbox`로 찾는다).
- 격리 확인: 시작 직후 별도 OMP로 tool·skill 목록을 확인해 MCP tool이 하나라도 있거나, `wb-inbox` 밖의 skill이 보이거나, `wb-inbox`가 없으면(`skill_missing:wb-inbox`) 그 agent를 띄우지 않고 `isolation_failed`(사유)로 표시한다. 확인용 OMP는 stdin을 닫은 뒤 최대 10초 스스로 끝나기를 기다리고, 남으면 SIGTERM 3초, SIGKILL 3초 순서로 끝낸다(공유 로그인 저장소를 쓰는 도중에 죽이지 않기 위해서다). 여러 agent가 함께 시작하면 확인 OMP도 그 수만큼 돌지만 서로를 기다리지 않는다.
- Board OMP log: 시작마다 OMP가 남긴 log를 그 agent의 `omp-logs/`에 복사해 둔다(최근 20개 파일, 파일당 1 MiB까지, key 값은 가림). 같은 폴더의 `board-events.log`에는 시작·종료·정지가 한 줄씩 남는다. Workbench는 OMP 인증 저장소(`agent.db`)를 복사하지 않는다.
- 기본 role prompt에는 두 가지 안내가 있다. (1) GPU를 쓰기 전에 `nvidia-smi`와 실행 중 명령을 확인해 사용 중이면 **"계속할까요?"**라고 묻는다. (2) 진행 중인 Task·명령이 있는 프로젝트 root 아래 파일을 고치기 전에 **"계속할까요?"**라고 묻는다. 잠금이나 중재는 하지 않으며 어디까지나 모델이 묻는 안내다. 직접 만든 prompt는 `board_agent.role_prompt_file`로 뒤에 붙인다.
- Board agent는 Workbench bridge가 없어서 승인·worker 전달을 할 수 없다. 요청을 찾고 쓰고 정리하는 데까지다.
- **shell의 program**: `[board_agent] shell`이 비어 있지 않으면 그 절대 경로만 쓴다(없거나 실행할 수 없으면 `shell_unavailable`이고 다른 것으로 넘어가지 않는다). 비어 있으면 **bash**(`/bin/bash`, `/usr/bin/bash`, Hub `PATH`의 `bash` 순서), 없으면 `/bin/sh`다. `$SHELL`은 보지 않는다(zsh 등 다른 로그인 shell을 쓰고 싶으면 `shell`에 절대 경로를 넣는다). 시작·재시작 때마다 정해지고 돌던 shell은 그대로다.
- Board agent·shell 안의 `wb`는 Hub의 후손이므로 WB 관리 terminal이 아니다. `wb init`의 확인은 PTY에서 답한다.

### 7.5 Hub 정지와 업데이트

살아 있는 terminal이 있으면 `wb hub stop`과 `wb update`가 확인 목록에 "Board terminal: agent agent-1 running(pid N) · shell shell-1 running(pid M)"처럼 이름과 상태를 보이고 `계속할까요? [y/N]`을 묻는다(연결 수는 넣지 않으므로 화면이 붙고 떨어져도 확인이 어긋나지 않는다). 확인하면 모든 terminal을 끝낸 뒤 Hub가 멈춘다. 거절하면 아무것도 멈추지 않는다. 확인하는 사이 상태가 바뀌면 다시 확인한다. `--yes`는 확인 질문만 건너뛰며 terminal이 없으면 `--yes` 없이는 멈추지 않는다. Hub가 `SIGTERM`을 받으면 확인 없이 끝낸다. Hub가 `SIGKILL`로 죽으면 PTY가 닫혀 SIGHUP을 받지만 그 뒤 남는 프로세스는 보장하지 않는다. Hub 재시작 뒤에는 shell·WebSocket·REST 취소 token이 사라지지만 agent 목록·메모리·이름·한도는 남고, 열려 있던 `/board` tab은 로그인 세션이 아직 유효하면 자동으로 다시 붙는다(세션이 무효면 4401로 "다시 로그인"). 요청·API key·세션·감사 기록은 유지된다.

### 7.6 프로젝트 pane widget (manager·worker·host)

등록된 WB 프로젝트의 manager·worker(둘 다 OMP)와 host shell pane을 Board agent·shell과 같은 workspace의 widget으로 본다. 켜져 있는 프로젝트의 TUI(`workbench-ui`)가 붙어 있든 아니든 쓸 수 있다.

- **더하기**: panel의 **프로젝트** 묶음에 등록된 프로젝트마다 이름·켜짐 점과 "manager"·"worker"·"host" 버튼이 있다. 누르면 이 브라우저 배치에 widget이 더해지고(이미 보이면 그 widget에 focus), 프로젝트 페이지의 "작업 공간에서 열기"는 세 개를 한꺼번에 더한다. 배치 기억·좁은 화면·focus 규칙은 Board terminal과 같고, 자동 배치는 pane widget을 넣지 않는다(직접 더한 것만 남는다). 프로젝트 등록이 지워지면 그 프로젝트의 widget은 사라진다(close 4404). 프로젝트 목록을 읽지 못했을 때(registry 읽기 실패)는 없는 것으로 보지 않고 이전에 저장한 pane widget을 그대로 둔다.
- **제목**: "<프로젝트 이름> · manager"(worker, host). 상태 점, "다른 화면 N개 연결됨", TUI가 붙어 있으면 "TUI가 크기를 정함". 프로젝트 이름은 글자 그대로 보이고 HTML·script로 해석되지 않는다.
- **×와 숨기기는 이 브라우저에서 감출 뿐**이다. pane·process·backend에 아무것도 하지 않으며 확인 dialog도 없다(Board terminal의 ×와 다르다). 다시 더하면 최근 출력부터 다시 보인다.
- **보기와 입력**: widget을 열면 그 pane의 최근 출력(최대 256 KiB)과 이후 출력이 보이고, 키보드 입력은 그대로 pane에 간다. 같은 pane을 여러 브라우저·기기에서 열면 모두 같은 출력을 보고 입력할 수 있으며 입력은 Hub에 도착한 순서대로 섞인다(pane당 연결 8개, 9번째는 4429). 웹에는 TUI의 `Ctrl-]` prefix가 없어 그 byte(`0x1d`)는 친 그대로 간다.
- **Ctrl-d는 두 번**: manager·worker widget에서 첫 Ctrl-d는 보내지 않고 "Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달"을 보인다. 2초 안에 같은 widget에서 한 번 더 누를 때만 전달된다. 다른 키나 붙여넣기가 오면 잡아 둔 Ctrl-d는 버리고 그 입력만 가고, focus를 다른 widget으로 옮겨도 버린다(TUI와 같은 규칙). host widget은 그대로 보낸다.
- **host 입력 주인**: host shell의 입력 주인(`manager` 또는 `user`)은 backend에 하나뿐이다. TUI에서 인수하든 웹에서 인수하든 그 하나가 바뀌고, 결과는 TUI와 모든 웹 widget에 같게 보인다. 주인이 `manager`(자동 작업용)일 때 웹 입력은 거절되어 아무것도 shell에 가지 않고, widget 상태 줄에 다음 이유가 보인다.

| 이유 | 문장 |
|---|---|
| `input_owner_manager` | host terminal의 입력 주인이 manager입니다. 인수 요청·확인 뒤에 입력할 수 있습니다. |
| `host_shell_automation` | host terminal에서 자동 작업이 진행 중이라 입력을 받지 않았습니다. |
| `input_target_unknown` | 입력을 받을 foreground 명령을 확인할 수 없어 보내지 않았습니다. |
| `pane_unavailable` | pane이 실행 중이 아니어서 입력을 보내지 않았습니다. |
| `backend_off` | 프로젝트 backend가 꺼져 있어 입력을 보내지 않았습니다. |
| `paste_too_large` | 입력이 너무 큽니다. |

  확인된 foreground Workbench 명령으로 가는 lone Ctrl+C(한 byte `\x03` 한 번)는 TUI처럼 전달되고 backend journal(`command_interrupt`)에 남는다. manager 입력창에 쓰던 글이 있으면 자동 전달이 TUI 때와 같이 기다린다.
- **버튼과 확인**(지금 할 수 있는 것만 활성): host의 **인수 요청**·**인수 확인**·**넘기기**, 실행 중인 Workbench 명령이 있을 때 **명령 중지**(dialog에 명령 이름과 owner가 보이고 "SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다". 확인하면 보인 그 명령 id만 중지하며 최종 결과는 widget 상태 줄에 나중에 도착한다), host의 **강제 종료**(dialog: "host terminal과 그 안의 process를 바로 끝냅니다. 실행 중인 manager 명령은 결과를 알 수 없게 됩니다"), 끝난 pane의 **재시작**. Dialog에서 취소하면 아무것도 바뀌지 않는다. backend가 거절하면 이유가 상태 줄에 보이고(예: 자동 작업이 진행 중이라 인수할 수 없음, 사용자 job이 남아 있어 넘길 수 없음), 10초 안에 답이 없으면 "결과를 알 수 없음 — pane 상태를 확인하세요"를 보이며 같은 동작을 다시 보내지 않는다.
- **크기는 TUI가 정한다**: TUI가 붙어 있는 동안 웹이 보낸 크기 변경은 적용되지 않고, widget은 pane 크기로 그리며 widget이 크면 남는 곳을 비우고(letterbox) 작으면 스크롤한다. TUI가 없으면 pane마다 가장 최근에 입력하거나 크기를 바꾼 웹 화면의 크기를 따른다. TUI가 다시 붙으면 TUI 크기로 돌아간다.
- **실패 표시**: 프로젝트가 꺼져 있으면 widget 본문 위에 "꺼짐"과 프로젝트 페이지 링크가 나오고 입력은 받지 않는다. backend가 끝나거나 다시 시작하면 "연결 불가"를 보인 뒤 저절로 다시 붙어 화면을 지우고 새 backend의 최근 출력부터 이어 보인다(새로 고침 불필요). Hub가 다시 시작해도 같다. 한 프로젝트의 문제는 다른 프로젝트·Board terminal에 영향이 없다.
- **이전 판 backend**: `wb update` 뒤에도 이미 돌던 backend는 이전 판 코드라 웹 공유를 모른다. 그 프로젝트의 widget은 "이 프로젝트의 backend는 이전 판입니다. 프로젝트를 끄고 다시 켜면 웹에서 pane을 쓸 수 있습니다"를 보이며 되풀이해 시도하지 않는다. Hub는 backend를 대신 재시작하지 않는다(실행 중인 실험을 끊지 않기 위해). 프로젝트 페이지에서 끄고 켜면 된다.
- **한계**: 웹 로그인이 있으면 manager·worker OMP와 host shell에 입력할 수 있다. Board shell과 같은 OS 사용자 권한이라 새 권한 등급은 아니지만, 비밀번호·세션 보호(7.1)가 그대로 유일한 장벽이다. 프로젝트마다 Hub가 backend에 연결 하나(공유 attach 하나, 전체 4개까지)를 쓰고, 마지막 widget이 떠난 뒤 30초 동안은 새로 고침을 대비해 연결을 유지한다. 웹에서 프로젝트를 켜고 끄는 동작과 `Ctrl-]` 명령, backend focus 바꾸기는 없다.

## 8. 감사 기록

**설정 > 감사 기록**(`/settings/audit`)에 최근 순으로 최대 50,000건이 남고 넘으면 오래된 것부터 지워진다. 위치는 Hub 상태 디렉터리의 `hub.sqlite3`(`~/.local/state/omp-workbench/hub/`)다.

남는 사건: 로그인 성공·실패·로그아웃, 비밀번호 변경(웹·CLI), API key 발급·폐기, 프로젝트 제어(켜기/끄기·일시정지·재개·`confirm-boot`·검토 방식 변경·검토 시작), 그리고 Board 사건:

| 사건 | 남기는 때 |
|---|---|
| `board_terminal_open` | agent·shell 만들기(첫 shell 자동 생성 포함). 사유 `create`/`first_open` |
| `board_terminal_close` | shell 닫기, agent 삭제(삭제는 `memory_removed`) |
| `board_start` | 시작. 사유 `first_open`(첫 열기)·`create`·`owner`(시작 버튼)·`restart` |
| `board_stop` | 중지·끝남. 사유 `owner`·`delete`·`isolation_failed`·`hub_stop` |
| `board_restart` | 재시작 |
| `board_rename` | 이름 바꾸기(이전·새 이름) |
| `board_options` | 한도 변경(이전·새 값) |
| `terminal_attach` / `terminal_release` / `terminal_timeout` / `terminal_closed` | 연결별 붙음 / 해제 / heartbeat 끊김 / 그 밖의 끝(EOF·Hub 정지·큐 초과·세션 무효·terminal 없어짐) |
| `terminal_denied` | hello 오류·CSRF 불일치·terminal당 연결 한도 초과(`too_many_clients`) |

프로젝트 pane widget(7.6)의 사건:

| 사건 | 남기는 때 |
|---|---|
| `pane_attach` / `pane_release` / `pane_timeout` / `pane_closed` | pane widget 연결별 붙음 / 해제 / heartbeat 끊김 / 그 밖의 끝 |
| `pane_denied` | hello 오류·CSRF 불일치·pane당 연결 한도 초과 |
| `pane_takeover_request` / `pane_takeover_confirm` / `pane_handoff` | 인수 요청·확인·넘기기 결과(성공·거절 이유, 뒤의 입력 주인) |
| `pane_stop` | 명령 중지의 최종 결과가 왔을 때 한 행(그 전에 Hub가 멈추면 결과 `unknown`) |
| `pane_restart` / `pane_kill` | 재시작·강제 종료 결과(성공·거절 이유) |

Pane 사건은 `pane_id`·프로젝트 id와 이름·pane 이름을 담는다. **입력한 글자·붙여넣기 내용·byte 수·입력 거절·크기 변경은 남기지 않으며** keystroke는 감사에 없다(lone Ctrl+C는 backend journal에만 남는다).

Board 사건은 terminal id·종류·이름을 담고, 연결 사건은 연결 일련번호와 그 뒤 연결 수를 담는다. 연결이 서로를 밀어내지 않으므로 인수 사건은 새로 남지 않는다(이전 행은 그대로). **terminal 입력·출력, 비밀번호, key 원문, 요청 본문은 남기지 않는다.**

## 9. `wb hub enable` 사용자는 다시 실행하세요

Web Board 이전에 `wb hub enable`을 한 사용자는 **`wb hub enable`을 한 번 더 실행**해야 한다. 새 unit은 `KillMode=process`를 담는다. 없으면 systemd가 Hub를 멈출 때(`systemctl --user stop`, 로그아웃·linger 변화 포함) 같은 cgroup의 backend·Board agent까지 끝낸다. 옛 형식이면 `wb hub status`가 "systemd unit이 옛 형식입니다(KillMode 없음). 'wb hub enable'을 다시 실행하세요."라고 알려 준다.

또한 `enable`을 실행하는 시점의 `PATH`, `SHELL`, `LANG`, `LC_ALL`(있는 것)이 unit의 `Environment=`로 **고정**된다. systemd 서비스는 로그인 shell의 환경을 받지 않기 때문이다. 이 값은 Hub가 켜는 backend와 Board agent shell이 물려받는다. 나중에 `PATH`에 도구를 추가했다면(예: `nvm`, `uv tool` 경로 변경) `wb hub enable`을 다시 실행해야 반영된다.

## 10. 문제 해결

### 10.1 `web: not_listening (…)`

`wb hub status`의 `web:` 줄이 이유를 보인다. `wb hub status --json`에는 `web.state`/`web.detail`로 나온다.

웹이 꺼져 있으면 `web: disabled — 웹은 꺼져 있습니다. <hub.toml 경로>에서 '[web] enabled = true'로 설정하고 'wb hub reload'로 반영하세요.`가 보인다(`--json`: `web.state`가 `disabled`, `web.config`가 Hub가 읽은 `hub.toml` 경로). 이때는 아래 이유를 따지지 않는다.

| 이유 | 뜻과 조치 |
|---|---|
| `password_not_set` | 비밀번호가 없다 → `wb hub passwd`. `password_not_set:auth_invalid`면 `auth.json`이 손상된 것이니 `wb hub passwd`로 다시 정한다 |
| `config_invalid:<항목>` | `hub.toml`의 해당 key/표가 모르는 것이거나 형식이 틀리다(`web.bind` 등, `toml`은 문법, `file`은 읽기 실패·64 KiB 초과) → 고친 뒤 `wb hub reload` |
| `tls_invalid:<cert_without_key\|key_without_cert\|load_failed>` | cert·key 쌍이 불완전하거나 읽을 수 없다. 평문으로 내려가지 않는다 → 두 파일을 맞추거나 지우고(`wb hub tls --self-signed --force`) `wb hub reload` |
| `insecure_http_disallowed` | `allow_insecure_http=false`인데 TLS 파일이 없다 → `wb hub tls --self-signed` 또는 설정 변경 |
| `bind_failed:<errno 이름> <주소>:<port>` | 그 주소가 이 컴퓨터에 없거나 port가 쓰이는 중(예: `EADDRINUSE`, `EADDRNOTAVAIL`, `EACCES`). 여러 주소 중 하나라도 실패하면 아무 주소도 열지 않는다. 30초마다 다시 시도한다 → `bind`·`port`를 고치고 `wb hub reload` |
| `stopping` | Hub가 멈추는 중 |

`wb hub status`의 `board_agent:` 줄은 `agent 2/4 실행 중 · shell 3 · 연결 5`(agent 실행 수/한도, shell 수, 붙어 있는 연결 수)이거나 `없음`이다. 실패한 terminal은 아래 줄에 `    <이름>: <사유>`로, 목록 파일이 손상됐으면 `board_agent: registry_invalid`와 사유가 나온다. `wb ui` 목록 머리에는 `Board agent: agent 2/4 실행 중 · shell 3`(실패가 있으면 `· 실패 N`)이 보인다.

### 10.2 브라우저에 `421 misdirected_request`·빈 403이 보일 때

- `421 misdirected_request`: 브라우저 주소창의 host나 port가 `bind` 주소(목록이면 그중 하나)와 `port`, `server_names`, (loopback bind일 때) `localhost` 어느 것과도 맞지 않는다. 예: `bind = "100.116.175.100"`인데 `http://dgx-spark:8780`으로 열면 421이다. `server_names = ["dgx-spark"]`를 넣거나 IP 주소로 연 뒤 `wb hub reload`. 거절은 `hub.log`에 `[workbench] web: refused Host 'dgx-spark:8780' on 100.116.175.100:8780 (421 misdirected_request); allowed: bind IP, server_names, localhost on loopback bind` 한 줄로 남는다.
- 본문 없는 403: 접속한 기기의 IP가 `allow_from`에 없다(화면·REST API·`/skill/` 모두 같다. agent의 `wb_inbox.py`에는 `error 403`으로 보인다). `hub.log`의 `web: refused client <IP>` 줄에서 주소를 확인해 `allow_from`에 넣고 `wb hub reload`.
- 같은 거절은 1분에 한 줄, 전체는 1분에 20줄까지만 남는다(넘친 수는 다음 줄에 `(+N more refusals not logged: rate limit)`). Host 값은 출력 가능한 ASCII만, 100자까지 남는다.

### 10.3 WebSocket close 코드

`/ws/board/<terminal id>`의 close 코드다(terminal마다 연결 하나).

| 코드 | 의미 |
|---|---|
| 1000 | 정상 해제(탭 닫기·숨기기·release) |
| 1001 | Hub가 멈추는 중. 같은 tab이 다시 붙는다 |
| 1009 | message가 1 MiB 초과 |
| 4000 | 화면이 스스로 닫음: 20초 동안 pong 없음. 같은 tab이 다시 붙는다(서버 코드 아님) |
| 4002 | heartbeat 시간 초과(20초 무신호). 그 연결만 끊기고 같은 tab이 다시 붙는다 |
| 4003 | 보내야 할 출력이 너무 쌓여(연결당 4 MiB) 끊었다. 다시 붙는다 |
| 4400 | hello를 5초 안에 보내지 않았거나 형식이 틀렸다(두 번째 hello 포함). 자동 재연결 안 함 → "다시 연결" |
| 4401 | 세션이 무효가 됐다(로그아웃·비밀번호 변경·만료). "연결 없음 — 다시 로그인"과 로그인 동작이 나온다. 자동 재연결 안 함 |
| 4403 | hello의 CSRF 토큰이 맞지 않는다. page를 새로 고친다. 자동 재연결 안 함 |
| 4404 | terminal이 닫히거나 삭제됐다. "terminal이 없어졌습니다"가 보이고 widget이 사라진다 |
| 4429 | 그 terminal에 이미 연결 8개가 붙어 있다. "연결 수 한도(8개)를 넘었습니다"와 "다시 연결". 자동 재연결 안 함 |
| (upgrade 거절) | 503: 열린 `/ws/board/*` 소켓 128개 초과. 429: 한 세션의 hello 전 소켓 8개 초과. 404: 모르는 terminal id. client는 backoff 후 재시도(화면은 hello 전 소켓을 동시에 4개까지만 연다) |

4400~4499는 서버가 이 page를 거절한 코드라 자동 재연결하지 않는다.

프로젝트 pane widget(7.6)은 id가 `<project_id>:manager|worker|host`인 같은 endpoint를 쓰고 새 close 코드는 없다. 모르는 프로젝트나 잘못된 pane 이름은 upgrade 전에 404이고, 등록이 지워지면 `gone` 뒤 4404(widget이 사라짐), pane에 이미 연결 8개가 있으면 4429이며 API key로는 열 수 없다. 꺼짐·backend 재시작·이전 판 backend는 close가 아니라 widget 안의 상태 표시다.

### 10.4 그 밖

- **`proc_unreadable`**: `/proc`을 읽을 수 없는 host(`hidepid` 등)라 WB 관리 terminal 여부를 확인할 수 없어 Hub를 자동으로 시작하지 않았다는 뜻이다. 외부 terminal에서도 `/proc` 접근을 고치기 전에는 시작되지 않는다(Hub 사용 안내 참고).
- **421**: 브라우저 URL의 host나 port가 `bind`(목록이면 그중 하나)·`port`·`server_names`·loopback bind의 `localhost`와 맞지 않는다 → `server_names`에 이름을 넣거나 `bind` IP로 연 뒤 `wb hub reload`. 거절은 `hub.log`에 남는다(10.2).
- **403 csrf_failed / Origin**: 오래 열어 둔 page이거나 프록시가 `Origin`을 바꾸었다. page를 새로 고친다. 로그인한 page form이면 "화면이 오래되었습니다" 안내 page가, 로그인 form이면 새 로그인 화면이 나온다. 거절은 `hub.log`에 `web: refused …` 한 줄로 남는다(token 값은 남기지 않음).
- **`backend_not_running`**: 그 프로젝트가 꺼져 있다. READY/RUNNING 취소와 raw 로그는 켠 뒤 된다.
- **`project_unavailable`**(REST 503; manager 쪽 도구에서는 `inbox_unavailable:<이유>`): 그 프로젝트의 `.wb/inbox.sqlite3`를 읽지 못한다. 덮어쓰지 않으며 다른 프로젝트는 영향이 없다.
- **옛 backend**: `backend_too_old`가 보이면 `wb update`로 backend를 새 버전으로 다시 시작한다.
- 웹 로그는 `hub.log`(Hub 사용 안내의 위치 표)에 있다.

### 10.5 뒤로 가기마다 Chrome 경고

평문 HTTP(`http://<LAN 주소>:<port>`)로 열면 Chrome이 Workbench 화면 사이에서 뒤로 가기를 할 때마다 "안전하지 않은 연결" 경고를 띄울 수 있다. 이 경고는 Chrome의 HTTPS 우선 동작에서 나오며, Workbench는 경고를 끌 수 없다.

- **근본 해결은 TLS다.** `wb hub tls --self-signed`로 인증서를 만들고 `wb hub reload`로 반영한 뒤 `https://`로 연다(1.3). HTTPS로 열면 이 HTTPS 우선 경고는 나오지 않는다(자체 서명 인증서는 처음 열 때 지문을 확인하고 예외를 수락한다).
- Chrome 설정 "Always use secure connections"(설정 > 개인정보 보호 및 보안 > 보안)가 켜져 있으면 평문 HTTP 주소로 이동할 때마다 경고가 나온다. 경고를 보고할 때 이 설정이 켜져 있었는지도 함께 적는다.
- Workbench 쪽 완화: 로그인한 화면은 `Cache-Control: private, no-cache`로 보내므로 브라우저가 뒤로 가기 때 그 화면을 메모리(bfcache)에서 바로 복원할 수 있다. 화면 JS는 떠날 때 진행 중인 요청과 timer를 멈춰 복원을 막지 않는다. 다시 보인 화면은 세션을 확인할 때까지 가려지고, 로그아웃·만료됐으면 로그인 화면으로 간다(2.2). 복원된 화면에서 보낸 form은 서버가 세션·CSRF로 막는다(로그인 화면 또는 "화면이 오래되었습니다" 안내).
- 다음 화면은 계속 `no-store`라 뒤로 가기 때 다시 받아 온다(경고가 남을 수 있다): 로그인 화면, API key 발급 결과(원문 key), 요청의 전체 보기·raw 로그·산출물.
- 대시보드는 `/dashboard`에 있고 `/`는 `/dashboard`로 보낸다. 대시보드를 `/`에 두었을 때는 실제 Chrome에서 대시보드로 뒤로 갈 때마다 경고가 떴고, `/dashboard`로 옮긴 뒤 사라졌다(2026-10-28 사용자 확인). 다른 화면 사이와 Chrome 설정의 영향은 아직 확인 중이다.

## 11. 알려진 한계: 대상 host에서 확인할 것

개발 host에서는 검증하지 못한 항목이다. 처음 쓰는 컴퓨터에서 한 번 확인한다.

1. 실제 브라우저(Firefox·Chromium·휴대폰)에서 page·확인 page·badge·xterm.js 렌더링, tab 닫기·강제 종료와 여러 기기를 한 terminal에 동시에 붙였을 때의 체감 동작(공유 연결, 크기 따름), widget 끌기·크기 조절 감각, 좁은 화면 전환, 한글 IME 입력, 실제 프로젝트에서 TUI와 pane widget을 함께 쓸 때(7.6)의 화면·입력·크기 따름, host 인수·넘기기, 명령 중지. `/board` 200 응답만 xterm DOM renderer 때문에 `style-src 'self' 'nonce-<N>'; style-src-attr 'unsafe-inline'`을 쓴다(2026-10-26 사용자 결정. `script-src`는 `'self'` 그대로). Nonce가 없는 `<style>`은 막히고, style 속성은 xterm truecolor 색 때문에 허용한다. 다른 page는 inline style을 허용하지 않는다.
2. LAN/VPN 주소 bind와 다른 기기 접근, 자체 서명 인증서의 브라우저 신뢰 흐름.
3. GPU 안내: 실제 `nvidia-smi`와 실제 모델의 "계속할까요?" 응답. 개발 host에는 NVIDIA GPU가 없다.
4. 실제 OMP·실제 모델로 Board agent가 `wb-inbox` skill로 요청을 쓰고 manager가 검토하는 전체 흐름(유료 provider). Skill 로드와 내부 REST 호출 한 번은 개발 host에서 확인했다(web-board-ux [PROBE-BOARD-SKILL](../web-board-ux/PROBE-BOARD-SKILL.md), 2026-10-28).
5. Claude Code·Codex·OMP가 `/skill/README.md`만 받아 `wb-inbox` skill을 설치하고 쓰는지(agent별 skill 폴더는 README의 출처 기준).
6. 실제 `systemd --user`에서 `KillMode=process` unit과 재부팅 뒤 시작, linger.
7. 온라인 dependency advisory 확인은 **실행하지 않았다**(`not_run`). 고정 버전과 license 기록은 [DEPENDENCY-AUDIT](DEPENDENCY-AUDIT.md)에 있고, 알려진 취약점이 없다는 증명이 아니다.

그 밖의 한계: 다중 사용자·OAuth·외부 identity 없음, 파일 첨부 없음, rate limit 없음, 외부 알림 없음, terminal·pane당 연결 8개 제한(그 이상은 거절), 여러 화면(TUI 포함)에서 동시에 입력하면 입력이 섞일 수 있음, 이전 판 backend는 프로젝트를 껐다 켜야 웹 pane을 쓸 수 있음, 웹에는 `Ctrl-]` prefix·프로젝트 켜기/끄기 widget이 없음.

관련 문서: [BRIEF](BRIEF.md) · [SPEC](SPEC.md) · [web-board-ux BRIEF](../web-board-ux/BRIEF.md) · [web-board-ux SPEC](../web-board-ux/SPEC.md) · [skill README](../../../skills/README.md) · [OMP MCP probe(이력)](PROBE-OMP-MCP.md) · [ADR-0006](../../adr/0006-rest-skill-single-external-contact.md) · [ADR-0003](../../adr/0003-board-agent-without-sandbox.md) · [ADR-0004](../../adr/0004-auto-execution-after-manager-review.md) · [ADR-0005](../../adr/0005-per-project-inbox-store-hub-single-writer.md) · [Hub 사용 안내](../workbench-hub/USAGE.md) · [README](../../../README.md)
