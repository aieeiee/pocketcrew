# PocketCrew Rust

[원격 워커 자동 대기와 결과 반환](docs/32-remote-worker.md) · [계정·기기 기반 분산 배정](docs/31-worker-distribution.md)

[계정과 기기 통합 장부 · 자동 갱신](docs/30-account-ledger.md)

[리드가 현재 상태를 읽고 인수인계를 갱신하는 방법](docs/29-project-status.md)

[프로젝트별 MCP 시작](docs/27-project-coordination.md) · [기기 연결 수명주기](docs/26-link-and-process-lifecycle.md) · [저장소 경계](docs/28-repository-boundary.md)

[백그라운드 관제](docs/22-background-monitor.md) · [가디언 구독 이력](docs/23-guardian-quotas.md) · [Hermes Google 어댑터](docs/24-hermes-google-guardian.md) · [승계와 작업량 제한](docs/25-supervision-and-admission.md)

[공통 개발 원칙](AGENTS.md) · **코드가 곧 프롬프트다. 코드가 맥락이다.**

[기기 등록 · 자동 재연결 · 워커 실행](docs/17-connected-workers.md) · [작업별 자원 모니터링 설계](docs/18-resource-monitoring.md) · [코드지도·통합 속도·실기기 검증](docs/19-integration-flow.md) · [영역별 책임과 자동 병합](docs/20-domain-ownership.md) · [기존 SSH 장비 연결](docs/15-device-first.md)

## 휴대용 MVP

[시작 방법과 운영 범위](docs/13-portable-launch.md) · [인수 검사](docs/14-portable-acceptance.md) · [원본의 사용성 제안 #9](https://github.com/aieeiee/pocketcrew/issues/9)

처음 등록한 프로바이더부터 직접 연결한다. 현재 채팅에서 MCP의 status를 호출하면 비어 있는 리드를 맡는다. dispatch로 승인한 일감은 별도 워커가 배정하고 독립 검수한다. 파일 변경은 운영자가 지정한 실기기 검사를 통과해야 전용 통합 브랜치에 반영된다.

~~~powershell
.\crew-run.exe mcp-config --actor my-chat --format toml
.\PocketCrew.cmd
# 워커는 별도 터미널에서 실행
.\Workers.cmd
~~~

화면에서 직접 승인하고 거절할 수 있다. 하나의 일감에 질문을 여러 개 남길 수 있고 수정한 질문만 이전 질문을 대체한다. 결과물 요청과 승인된 본문 버전은 다음 리드도 볼 수 있다. 대시보드를 열지 않아도 장부와 워커는 동작한다.

## 슬롯과 작업 대시보드

[프로바이더별 슬롯과 실행 방법](docs/12-provider-slots.md)

슬롯은 등록할 때마다 프로바이더별로 1부터 증가한다. 슬롯 목록은 개인이 관리하며 프로젝트별 작업과 독립적이다. 어떤 계정도 미리 등록하거나 리드와 워커로 지정하지 않는다.

Windows 패키지에서는 PocketCrew.cmd를 실행한다. 소스에서 직접 실행할 때는 아래 명령을 쓴다.

~~~sh
cargo run --locked --release --bin crew-dashboard -- --open
~~~

화면은 필요할 때만 로컬에서 연다. 등록할 슬롯이 없더라도 MCP는 독립적으로 실행할 수 있다. 별도 프로젝트 장부는 --db, 공통 슬롯 목록은 --slots로 지정한다.

## Antigravity 자원 관리

로컬 또는 SSH로 공식 CLI의 모델 목록과 그룹별 한도를 함께 갱신한다. 운영 계정은 기본으로 등록하지 않는다.

## 리드 승계와 작업 관리

현재 대화 도구에서 로컬 stdio MCP를 호출한다. 각 역할의 MCP 프로세스가 같은 PC의 전용 SQLite 장부를 사용한다. 리드 승계, 업무 수령과 독립 검수, 예외만 모은 요약, Git 현황 조회를 제공한다. 기존 HTTP 서버 없이 실행할 수 있다.

~~~powershell
cargo build --release --locked --bin crew-run --bin crew-dashboard --bin crew-mcp --bin crew-owner --bin crew-agy
py -3.13 tools/mcp_flow.py --bin target/release
py -3.13 tools/dashboard_flow.py --bin target/release
py -3.13 tools/handoff_flow.py --bin target/release
py -3.13 tools/inbox_flow.py --bin target/release
py -3.13 tools/runner_flow.py --bin target/release
~~~

mcp_flow.py의 통합 시험에만 Python MCP SDK가 필요하다. dashboard_flow.py는 표준 라이브러리와 실제 실행 파일을 쓴다.

## 프로젝트 어댑터

[프로젝트별 리드 인수인계](docs/27-project-coordination.md)에서 별도 장부 설정과 승계 검사를 확인한다. 운영 프로젝트의 어댑터, 계정, 업무 기록, 기기 설정은 제품 저장소 밖에서 관리한다.

## 기존 HTTP 프로토타입

Windows용 로컬 프로토타입이다. 서버가 SQLite 상태와 모바일 크기 대시보드를 관리한다. crew-node는 표준 입력에서 JSON 한 건을 읽는 워커 클라이언트다. 현재 요청은 호출자가 시작한다. 실제 AI 구독에 접속하거나 AI를 자동 실행하지 않는다.

### Windows 빠른 시작

압축을 푼 디렉터리에서 PowerShell로 실행한다. 아래 예시는 일회용 토큰을 만든다. 재시작 때 같은 계정으로 이어가려면 별도 보호된 저장소에서 동일한 토큰을 제공한다. 토큰을 Git에 저장하지 않는다.

~~~powershell
$owner = [guid]::NewGuid().ToString('N')
$worker = [guid]::NewGuid().ToString('N')
$review = [guid]::NewGuid().ToString('N')
$env:CREW_USERS = @{owner=$owner; dev=$worker; qa=$review} | ConvertTo-Json -Compress
$env:CREW_HOME = Join-Path $env:LOCALAPPDATA 'PocketCrewRust'
$owner
.\crew-server.exe
~~~

http://127.0.0.1:8788 에서 출력된 owner 토큰을 입력한다. 기본은 루프백 전용이다. CREW_PORT로 포트를 바꾼다. 외부 공개용 구성이 아니다. 서버 프로세스는 종료할 때 Ctrl+C를 누른다.

워커는 별도 터미널에서 CREW_TOKEN에 해당 토큰을 설정한다. heartbeat는 120초 이내에 갱신하고 300초 임대는 만료 전에 renew한다. reset은 Unix 초다. 현재 한도는 워커가 직접 보고하므로 신뢰할 수 있는 시험용 입력만 쓴다.

~~~powershell
@{op='heartbeat';machine='pc';provider='test';remaining=70;reserve=20;reset=[DateTimeOffset]::UtcNow.AddHours(1).ToUnixTimeSeconds()} | ConvertTo-Json -Compress | .\crew-node.exe
'{"op":"claim"}' | .\crew-node.exe
~~~

작업 제출과 검수 요청 예시는 tools/flow.py에 있다. CREW_TRUSTED_REPO가 없으면 검수 통과 후 merge_ready에서 대기한다. 이 옵션은 로컬에서 코드를 실행하므로 신뢰한 시험 저장소에서만 사용한다. Git 2.38 이상, 커밋 작성자 설정, 체크아웃되지 않은 전용 crew-integration 브랜치, Cargo와 잠긴 의존성 캐시가 필요하다. 검증은 cargo test --locked --offline이다. 별도 샌드박스나 시간 제한은 없다. 원격 푸시와 실제 배포는 수행하지 않는다.

## 소스 검증

Rust 2024 지원 최신 stable과 Git, Python 3.13을 사용한다. 첫 빌드에서 의존성을 내려받는다.

~~~powershell
cargo build --locked
cargo fmt --check
cargo test --locked --offline
cargo clippy --locked --offline --all-targets -- -D warnings
py -3.13 tools/flow.py
py -3.13 tools/upstream_smoke.py $env:POCKETCREW_UPSTREAM
~~~

flow.py는 임시 Git·DB와 실제 실행 파일로 검증한다. CHECK_MOBILE=1이면 Playwright와 Edge로 360px 화면도 검사한다. upstream_smoke.py는 기준 커밋의 Python 일반·데모 테스트를 임시 폴더에서 실행한다. 기존 claim과 공용 큐는 별도 계약이다. 기존 Python DB를 연결하지 않는다.

[원격 개발과 독립 검수](docs/33-development-workers.md)에서 프로젝트별 허용 범위, 실기기 빌드와 로컬 자동 머지 절차를 확인할 수 있다.

[원본 PocketCrew](https://github.com/aieeiee/pocketcrew/tree/4536f819d2de3c727d8c206e1933fb215aff6a1f)의 MIT 고지는 third_party/PocketCrew-LICENSE에 있다. 신규 코드의 공개 및 배포 조건은 미정이다.
