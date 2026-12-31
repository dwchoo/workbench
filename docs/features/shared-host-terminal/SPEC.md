# 공유 Host 터미널 1단계 · s1

[합의 범위 b1](BRIEF.md)와 [근거·예외·실험 절차](PLAN-DRAFT.md)를 따른다. [기존 관리 셸 계약](../../adr/0002-managed-shell-control-wait.md)을 유지한다. 클릭과 입력 권한, 명령 전송과 실제 시작, 원격 출력과 실제 종료를 각각 구분한다. 사용자 입력에 자동 전송을 섞지 않는다. 개입 확인 이전 바이트를 재생하지 않고 다시 입력하도록 알리는 안을 채택한다. 인수 요청과 확인 사이 대상이 바뀌면 전송하지 않는다.

## 수락 조건과 검증 경계

- **AC-T01** · ProductModel.handle_input → pane별 FOCUS·INPUT·PASTE. tracking on/off에서 왼쪽 클릭 즉시 대상에만 문자·Enter·붙여넣기 전달. 앱 press/release 1회, 휠·drag·resize·입력권 보호와 낡은 상태 회귀 확인.
- **AC-T02** · PersistentShell과 TerminalService로 실제 임시 Bash/sh 제어. 수동 반환·인수 후 10~20초 countdown을 최초 실행과 대조한다. 미전송과 미확인, 실제 시작·종료·stop·입력 복귀를 분리하고 재현된 결함을 고친다. 다음 명령은 한 번만 보낸다.
- **AC-T03** · draw → 외부 PTY 좌표와 실제 Paseo 조합창. Pi·OMP의 숨긴 커서 위치를 실제 입력창에 맞춘다. 스크롤·메뉴·종료 예외를 유지하고 ㄱ → 가 → 갈을 resize·출력·포커스 전환과 함께 확인한다.
- **AC-T04** · Host pane과 사용자 입력 및 takeover/handoff. 깨끗한 유휴 프롬프트에서 일반 실행하고 정상 종료 뒤 사용자 입력을 복구한다. 미입력 줄·대기 입력·수동 인수·기존 실험 제어권을 보호한다.
- **AC-T05** · ProductModel과 ui_v1, TUI 클릭·키보드. 에이전트 실행 중 첫 일반 입력에 클릭 가능한 예/아니요를 표시한다. 확인 대상 재검증, 취소와 지연 응답, 단독 Ctrl+C, 키 누출 금지, 입력 보류 이유와 복구 조작을 검증한다.
- **AC-T20** · 격리된 실제 SSH와 로컬 PTY. 기존 원격 셸의 PID·cwd·변수, 입력 가능 여부, 부분 전송·Enter 전후 단절 시 로컬 오입력과 다음 줄을 대조한다. T23 단절 실험만 포함한다. 보장이 없으면 직접 쓰기를 열지 않는다.
- **AC-P1-G** · 최종 작업트리와 실제 환경. 결합된 UI·명령·입력 회귀를 확인하고 실험과 실제 GUI 증거의 한계를 분리한다.

## 검증

모델 입력과 화면은 독립적으로 예상한 대상·좌표와 대조한다. 실제 PTY와 프로세스는 모델 테스트로 대신할 수 없다. GUI 조합은 Paseo에서 관측해야 한다. SSH 실험은 제품 동작 변경 없이 실행하며 실패 대조군과 한계를 보고한다. 동작마다 RED 후 최소 GREEN, 독립 테스트, 고정 후보 검토와 최종 통합 검증을 거친다. 대표 명령은 `PYTHONPATH=src:tests/ui .venv/bin/python -B -m unittest tests.ui.test_product_model tests.terminal.test_held_handoff_control tests.backend.test_flow_terminal_independent_p27cd69c`이다. [PLAN.json](PLAN.json)이 의존성과 작업 범위를 관리한다.
