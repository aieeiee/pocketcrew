# 새 PC에서 PocketCrew 시작하기

Windows x64는 PocketCrew.exe를 실행합니다. Apple Silicon macOS와 Linux x64는 해당 압축을 풀고 터미널에서 `./PocketCrew`를 실행합니다. 전체 패키지는 `crew-dashboard`를 실행합니다. 브라우저가 열리지 않으면 터미널에 표시된 로컬 주소로 접속하세요. 배포용 서명과 Apple 공증을 거치지 않은 시험 빌드입니다.

## 기기 두 대 연결

1. 양쪽 기기에서 실행하고 **기기**를 엽니다. 운영체제, CPU 아키텍처, 기기 이름, 네트워크 주소와 설치된 도구를 자동으로 확인합니다. SSH, Docker, Git, Python, Node.js, AI 계정 없이 시작할 수 있습니다.
2. 상태를 볼 쪽에서 같은 네트워크의 주소로 **초대 만들기**를 누릅니다. 초대는 3분 동안 유효합니다. 신뢰하는 상대에게만 전달하세요.
3. 새 PC에서 초대 코드를 붙여넣고 **연결 요청**을 누릅니다. 초대한 쪽에서 기기 이름과 식별값을 대조하고 승인합니다. 이 과정에서 워커나 리드 역할은 지정되지 않습니다.
4. 승인 후 약 1분 간격으로 도구 설치 여부, 지원 CLI의 로그인 여부와 계정 식별값 일부, 세션 상태를 갱신합니다. 탐색에 시간이 더 걸릴 수 있습니다. 도구가 없으면 필요한 항목의 설치 안내를 열고 해당 기기에서 설치와 로그인을 진행합니다.

## 연결 범위

- 양쪽에 직접 통신 가능한 사설 IPv4 또는 링크 로컬 경로가 필요합니다. 여러 주소 중 OS의 기본 경로를 우선 표시합니다. 127.0.0.1은 같은 PC에서만 쓸 수 있습니다. VPN 전용 공유 주소 대역과 공인 주소는 지원하지 않습니다. 연결이 안 되면 양쪽 시계와 네트워크, 방화벽의 수신 허용 여부를 확인하세요.
- 대시보드는 로컬에서만 열립니다. 초대할 때만 선택한 주소에서 임시 포트를 엽니다. 연결 요청 단계에서는 기기 식별정보를 교환합니다. 승인한 기기의 상태만 암호화된 채널로 수신합니다. 로그인 토큰, 대화 본문과 명령은 보내지 않습니다.
- 직접 연결은 동시에 한 대만 읽을 수 있습니다. 양쪽 프로세스가 살아 있어야 합니다. 연결을 끊으면 실시간 정보가 사라집니다. 최근 기기에는 ID, 이름, 운영체제, 아키텍처와 마지막 갱신 시각만 남습니다. 재연결에는 새 초대와 승인이 필요합니다.
- 직접 연결로 원격 명령을 실행할 수 없습니다. 원격 작업을 배정할 때는 전체 패키지에서 기존 SSH 연결을 별도로 설정하세요. 계정 로그인과 역할 배정은 자동으로 이루어지지 않습니다.
- 단독 실행판은 사용자 홈의 `.pocketcrew/data`에 장부를 보관합니다. 전체 패키지는 기본적으로 실행 폴더의 `data`를 사용합니다. 기기 ID는 사용자 홈 기준입니다. 같은 장비의 다른 사용자나 초기화한 홈에는 별도 ID가 생길 수 있습니다.

---


# PocketCrew Rust 기기 연결 가이드

## 기기에서 시작하기

1. 쓰기 가능한 폴더에 압축을 푼다. Windows에서는 PocketCrew.cmd를 연다. 기존 서버와 함께 실행하려면 PowerShell에서 `.\crew-dashboard.exe --port 47870`을 실행하고 동일 PC의 브라우저에서 http://127.0.0.1:47870/ 을 연다.
2. **기기 등록**에서 연결 경로로 **이 컴퓨터** 또는 SSH 별칭을 고르고 **연결하고 등록**을 누른다. 등록된 기기 목록에는 확인한 기기의 실제 이름과 OS, 설치 ID 앞 8자리만 표시한다. SSH에 연결되고 도구가 없는 경우 **설치하고 등록**을 누르면 선택한 계정에 연결 도구를 설치한 뒤 기기를 다시 확인한다. SSH 연결에 실패하거나 설치 결과가 불확실하면 **다시 확인**을 누른다. 설치 위치와 기존 파일 보존 방식은 ⓘ에서 확인할 수 있다.
3. 탐지된 프로바이더와 프로필, 로그인 상태, 계정 식별값을 확인한다. 필요한 행의 **연결**을 누르면 Claude 1, Claude 2, AGY 1처럼 프로바이더별 번호가 붙는다. 같은 기기의 같은 CLI 프로필을 두 번 눌러도 한 슬롯이다. 로그인과 역할 배정은 별개다.
4. 로그인이나 설치 상태가 바뀌면 **다시 확인**을 누른다. 10분이 지난 탐색 결과는 다시 확인해야 연결할 수 있다. 연결된 계정이 달라지면 자동 배정을 멈춘다. 새 계정을 의도했다면 이전 연결을 해제하고 다시 연결한다.
5. 리드가 연결된 MCP의 `devices`로 마지막 기기 확인 결과를 읽고 `fleet`으로 배정 가능 여부를 확인한다. 워커를 가동하기 전에는 연결만으로 작업을 실행하지 않는다.

ⓘ에 마우스를 올리거나 Tab 키로 이동하면 도움말이 표시된다. 터치 화면에서는 아이콘을 누른다. Esc 키로 닫는다.

## 무엇을 식별하나

- **기기**는 OS 사용자 홈의 `~/.pocketcrew/node-id.db`에 보관한 임의 ID로 구분한다. 동일 장비라도 사용자 홈이 다르면 구분된다. 이 파일을 다른 장비에 복제하지 않는다. 장비명이 같아도 SSH 별칭과 ID가 다르면 별개다.
- **원격 연결**은 현재 사용자의 `~/.ssh/config` 본문에 나오는 명시적 Host 별칭만 제시한다. Include 파일, 와일드카드와 미등록 장비는 자동 탐색하지 않는다. 기존 SSH 호스트 신뢰와 비대화형 인증이 필요하다. 원격 설치 버튼은 Apple Silicon macOS와 x86_64 Linux에서 /usr/bin/python3로 패키지의 SHA-256을 확인하고 ~/.pocketcrew/bin/crew-run을 새로 만든다. 기존 파일은 교체하지 않는다.
- **계정**은 공식 CLI가 알려 준 로그인 정보를 프로바이더별로 해시해 앞 12자리로 표시한다. 로그인된 이메일이나 키를 입력할 필요가 없다. Codex와 Claude는 기본 프로필과 ~/.pocketcrew/profiles 아래 프로바이더별 별도 프로필 최대 8개를 확인한다. AGY와 Grok은 기본 사용자 환경을 본다. 연결 가능한 CLI라도 로그인이나 잔량, 자동 실행 권한이 확인되지 않을 수 있다. Grok의 계정 식별은 지원하지 않는다.
- **세션**은 Claude CLI가 보고하는 활성 항목, 파일명과 CLI 목록에서 확인한 과거 기록, 현재 사용자 프로세스로 구분한다. 프로바이더별 세션과 프로세스는 각각 최대 24건이다. 프로필이 같아도 과거 대화의 계정을 현재 로그인으로 추정하지 않는다. 대화 본문과 프로세스 명령줄은 수집하지 않는다. 대시보드를 열어도 세션에 접속하거나 종료하지 않는다.

## 참고한 원본과 적용 범위

| 원본 | 확인한 구현 | PocketCrew Rust 적용 |
|---|---|---|
| Paseo | [서버 ID](https://github.com/getpaseo/paseo/blob/98427725ee1cc1c3610fc5afd2f56f30f3792e3e/packages/server/src/server/server-id.ts#L35-L80), [프로바이더 레지스트리](https://github.com/getpaseo/paseo/blob/98427725ee1cc1c3610fc5afd2f56f30f3792e3e/packages/server/src/server/agent/provider-registry.ts#L86-L103), [세션 가져오기](https://github.com/getpaseo/paseo/blob/98427725ee1cc1c3610fc5afd2f56f30f3792e3e/packages/server/src/server/agent/provider-session-import.ts#L15-L75) | 영속 ID와 경로 분리, 설치된 CLI 탐지, 원본 세션 ID 유지 |
| T3 Code | [SSH 후보](https://github.com/pingdotgg/t3code/blob/50c5d78c747b71fcb0223ecfb134a109915ed584/apps/web/src/state/desktopSshHosts.ts), [인스턴스](https://github.com/pingdotgg/t3code/blob/50c5d78c747b71fcb0223ecfb134a109915ed584/apps/server/src/provider/ProviderInstanceRegistry.ts#L287), [세션 식별](https://github.com/pingdotgg/t3code/blob/50c5d78c747b71fcb0223ecfb134a109915ed584/apps/server/src/project/AgentSessionImporter.ts#L230) | 호스트 선택, 기기·CLI·프로필별 연결과 세션 구분 |
| ADHDev | [노드 표시](https://github.com/vilmire/adhdev/blob/bea8920f6ac52715ed9446e876c50b5106b0b7a3/packages/daemon-core/src/mesh/mesh-node-identity.ts), [노드 상태 조회](https://github.com/vilmire/adhdev/blob/bea8920f6ac52715ed9446e876c50b5106b0b7a3/packages/daemon-core/src/commands/high-family/mesh-node-state.ts#L53-L77) | 기기 이름·ID와 변하는 상태 분리, 확인 시각 표시 |

세 프로젝트의 소스에서 확인한 설계 원칙을 Rust로 구현했다. CLI가 공개하지 않은 계정과 현재 대화 사이의 소유 관계까지 자동 판정하는 기능은 포함하지 않았다.

## Windows에서 MCP와 워커 연결


1. 실행 폴더의 PowerShell에서 아래 명령 중 대화 도구가 지원하는 형식을 골라 실행한다. 각 도구에 표시할 별칭을 바꿀 수 있다.

~~~powershell
.\crew-run.exe mcp-config --actor chat-a --format toml
.\crew-run.exe mcp-config --actor chat-b --format json
~~~

표시된 내용을 클라이언트의 로컬 stdio MCP 설정에 추가한다. 같은 장부를 쓰는 다른 대화창에도 각각 연결할 수 있다. 이미 열려 있던 대화는 클라이언트의 MCP 재연결이 필요할 수 있다. 프로그램이 기존 설정 파일을 덮어쓰지 않는다. 두 형식을 파일로 받으려면 같은 폴더의 PowerShell에서 다음을 실행한다.

~~~powershell
.\Make-Examples.ps1 -Actor chat-a -Role lead
~~~

2. 자동 업무를 처리할 때 **Workers.cmd**를 실행해 둔다. 창을 닫거나 Ctrl+C로 중단할 수 있다. 진행 중인 작업을 확인한 뒤 종료한다. 기본적으로 텍스트 작업만 배정한다. 작업이 없을 때는 모델을 호출하지 않는다. 연결한 슬롯의 로그인, 현재 모델과 잔량은 주기적으로 조회한다.
3. 연결한 대화창에서 아래와 같이 요청한다. 상태만 확인할 때는 모델을 워커로 호출하지 않는다. 업무를 실제 배정하면 연결한 구독의 사용량을 소비할 수 있다.

> PocketCrew status로 내 리드 권한과 이전 체크포인트를 확인해. fleet으로 지금 쓸 수 있는 계정과 리셋 시각을 확인하고, inbox에서 결정 대기 중인 질문과 결과물 요청을 요약해.

> 내가 리드면 dispatch로 첫 텍스트 업무를 등록해. 제목은 ‘배포 준비’, 범위는 ‘출시 안내’, 완료 기준은 ‘오프라인에서 확인할 사항을 세 가지로 정리하고 별도 계정이 검수’야. 작업자와 모델은 지금 사용 가능한 슬롯에서 골라. 검수 결과를 task_get으로 확인해.

## macOS와 Linux

압축을 풀고 해당 플랫폼의 실행 폴더로 이동한다. 로컬에서 공식 CLI가 실행 가능한 계정으로 아래 명령을 사용한다. SSH 노드 용도면 대시보드와 로컬 장부를 별도로 실행할 필요가 없다. Apple Silicon 및 x86_64 Linux용이다. 배포 파일은 자체 빌드이며 macOS 공증과 Windows 코드 서명을 하지 않았다.

~~~sh
./crew-run mcp-config --actor chat-a --format json
./crew-dashboard --open
# 별도 터미널
./crew-run watch
~~~

화면 접속 주소는 실행 터미널에 나온다. 기본 주소는 http://127.0.0.1:47866/ 이며 본인 컴퓨터에서만 연다. 포트가 이미 사용 중이면 `--port 0`으로 가용 포트를 할당한다. 15분 동안 요청이 없으면 웹 서버는 종료된다. 워커와 MCP는 독립적으로 작동한다. 모바일 폭의 반응형 화면을 지원한다. 휴대폰 외부 접속이나 공개 웹 서버는 구성하지 않는다.

## 리드 승계와 독립 작업

- 자동 승계용 설정은 `--auto-lead`를 사용한다. 새 대화에서 `status`를 호출하면 비어 있거나 기한이 지난 리드 권한을 얻는다. 기존 리드가 활성 상태면 `mine=false`가 반환된다. 이때 기존 리드를 밀어내지 않는다.
- 기본 유효 시간은 90초다. 활성 리드는 `status` 또는 `lead_sync`로 갱신한다. 살아 있지만 토큰 한도로 멈춘 프로세스는 스스로 권한을 갱신하지 않는다. 후임이 승계한 뒤 이전 연결의 쓰기를 차단한다. 새 대화에서 실제 호출이 있어야 승계된다.
- 진행 요약과 다음 행동은 `checkpoint`로 남긴다. 대화 원문과 모델 내부 상태는 복제하지 않는다. 인수자는 `status`, `inbox`, `tasks`, `task_get`으로 확인한다. 자발적으로 넘길 때는 `lead_release`를 사용한다.
- 등록된 슬롯은 공용이다. 프로젝트마다 다른 절대 경로의 `--db`를 지정하고 동일한 `--slots`를 지정하면 중복 배정을 막을 수 있다. 같은 프로젝트에서는 대시보드, MCP 설정 생성, 워커 실행에 같은 두 경로를 사용한다. 기본은 실행 폴더 하위 `data/desk.db`와 `data/slots.db`다. SQLite 파일을 여러 기기에서 직접 공유하지 않는다.
- 자율 실행은 `dispatch`다. 리드가 업무마다 프로바이더, 번호, 모델을 지정하거나 생략한다. `task_add`는 직접 연결한 MCP 워커가 `task_claim`을 호출하는 수동 경로다. MCP 연결만으로 임의의 채팅 클라이언트를 강제 실행하지 않는다.
- 기본 워커 수는 2, 예비 잔량은 5%, 조회 주기는 240초다. `policy.example.json`을 복사해 바꿀 수 있다. `slots`가 비어 있으면 연결한 실행 가능 슬롯 전체를 대상으로 한다. 특정 프로젝트에서만 제한하려면 `[{"provider":"등록한 이름","number":1}]` 형태로 지정한다. 독립 검수 슬롯도 허용 목록에 있어야 한다.
- 최신 잔량과 리셋 시각, 모델 목록, 동일 계정 사용 여부를 확인한다. 관측이 오래됐거나 모델이 사라졌거나 잔량을 알 수 없으면 배정을 보류한다. 호출 직전에 계정과 잔량을 다시 검사한다. API 제공 여부와 구독으로 실제 호출 가능한 모델은 다를 수 있다. 실패한 시도를 무한 반복하지 않는다.

## 사용자 결정과 결과물

[원본 이슈 #9](https://github.com/aieeiee/pocketcrew/issues/9)를 반영했다. 처음에는 대시보드에서 기기와 작업 탭을 확인하고, 작업이 생기면 요약의 숫자나 일감 제목을 눌러 상세를 연다.

- `decision_ask`는 질문 하나를 만든다. 독립적인 질문은 같은 일감에서도 함께 남는다. 기존 질문을 고칠 때만 `supersedes_id`를 넣는다. 답변과 승인·반려는 로컬 대시보드에서 처리한다. 이미 처리했거나 대체된 질문은 HTTP 409로 거절하고 최신 상태를 다시 읽는다.
- `output_request`는 요청 번호와 시각을 남긴다. 별도의 유료 작업을 자동 생성하지 않는다. 대화 중인 리드나 담당 워커가 `inbox`를 읽고 실제 수신·착수 시 `output_progress`를 호출한다. 지연된 요청은 6시간 후 명시적으로 재요청한다. 확인되지 않은 진행 상태를 만들지 않는다.
- `output_submit`은 하나의 새 본문 버전을 저장한다. 요청 응답이면 `followup_job_id`를 넣는다. 정상 제출 보고도 버전으로 남기며 코드 작업에는 후보 Git SHA를 붙인다. 최신 두 버전 또는 원하는 두 본문을 비교할 수 있다. 5개를 넘으면 **모두 보기**로 펼친다.
- 특정 버전을 승인하려면 질문 생성 시 `version_id`를 지정한다. 이후 다른 결과가 올라와도 승인 대상이 바뀌지 않는다. 사용자 질문에 대한 응답은 업무 검수·병합과 분리된다. 결정이 선행 조건인 작업은 응답 후 리드가 배정한다.
- 요약은 결정 대기, 6시간 이상 정체, 새 결과물, 지난 방문 후 완료를 구분한다. 방문 시점과 중복 안내 억제는 이 브라우저와 장부 기준이다. 별도 푸시나 메시지 발송은 없다. 본문 비교는 텍스트 기준이다.

## CLI 계정 연결

| 공식 CLI | 이 버전에서 가능한 작업 |
| --- | --- |
| Codex | 로그인, 모델, 한도·리셋 조회 및 제어된 자동 실행. 별도 프로필 로그인·로그아웃 |
| Antigravity | 실시간 모델 목록과 공개 한도 창 조회, 제어된 자동 실행. 별도 OS 사용자로 분리한 SSH 노드에서 전용 로그인 절차 지원 |
| Claude Code | 공식 로그인 상태와 선택한 로컬 프로필의 상태줄 사용량 표시. 본인 Claude Code에서 리드나 수동 MCP 워커로 사용 |
| Grok | 설치된 공식 CLI가 제공하는 로그인·모델·사용량 정보 표시. 값을 제공하지 않는 항목은 미확인 |

기본 로그인은 실행 기기의 공식 CLI에서 관리한다. 연결 해제는 장부의 연결만 해제한다. 비밀키, 인증 코드와 토큰을 업무 본문, 계정 표시명, 파일 정책에 넣지 않는다. 여러 계정을 사용할 때는 프로바이더가 허용하는 별도 프로필이나 별도 OS 사용자를 사용한다. 사용량 제한을 우회하는 계정 전환을 제공하지 않는다.

이미 설치된 프로필은 기기 화면에서 선택한다. 새 격리 프로필을 수동으로 준비하는 CLI 예시에서는 `--profile`을 지정한다. 아래 프로바이더 이름은 예시이고 실제 등록한 이름과 번호로 바꾼다.

~~~powershell
.\crew-run.exe register --provider Codex
.\crew-run.exe bind --provider Codex --number 1 --driver codex --profile work
.\crew-run.exe login --provider Codex --number 1
.\crew-run.exe probe --provider Codex --number 1
.\crew-run.exe list
~~~

이 프로필로 시작된 다른 작업이 없을 때만 `logout`을 실행한다. 기본 공유 프로필에 대해 PocketCrew 로그인·로그아웃을 허용하지 않는다.

Claude 구독을 자동 호출하는 워커는 제공하지 않는다. [공식 인증 및 사용 정책](https://code.claude.com/docs/en/legal-and-compliance)과 [상태줄 형식](https://code.claude.com/docs/en/statusline)을 참고한다. 상태줄 연동은 사용자가 해당 프로필에서 직접 선택한다. 아래 명령을 공식 statusLine의 command로 설정하면 표준 입력의 사용량 중 제공되는 5시간·7일 잔량과 초기화 시각만 기록한다. 기존 상태줄을 자동으로 바꾸지 않는다. 대상 슬롯에 대해 최근 10분 이내 로그인 상태 조회가 필요하다. 상태줄에는 계정 식별 근거가 없어 사용자가 지정한 프로필에 귀속하고 수신 시각을 분리해 표시한다. 워커 자동 배정에는 쓰지 않는다.

~~~text
"실행 폴더의 절대 경로/crew-run.exe" claude-status --provider Claude --number 1 --slots "실행 폴더의 절대 경로/data/slots.db"
~~~

## 기기 연결

먼저 원하는 원격 사용자의 SSH 별칭과 호스트 키를 운영자가 확인한다. 신뢰하는 기기에서 같은 버전의 해당 OS용 바이너리를 준비한다. 원격 macOS 또는 Linux 사용자 계정의 홈 기준 `.pocketcrew/bin/crew-run`에서 실행 가능해야 한다. 별도 위치는 리드 PC 환경변수 `CREW_REMOTE_BIN`에 공백 없는 원격 절대 경로를 지정한다. 연결은 기존 OpenSSH의 비대화형 인증과 호스트 키 검증을 사용한다. 인증 파일을 리드로 복사하지 않는다.

~~~powershell
.\crew-run.exe register --provider AGY
.\crew-run.exe bind --provider AGY --number 1 --driver agy --ssh my-mac
.\crew-run.exe probe --provider AGY --number 1
~~~

기존 작업이 없는 별도 OS 사용자에서만 AGY 전용 로그인을 사용한다. SSH 노드에 공식 agy와 Python 3가 필요하다. 운영 중인 공유 로그인은 공식 CLI에서 관리한다. 본인 브라우저에서 인증한 코드는 열린 전용 터미널에만 붙여넣는다. 입력은 별표로 표시한다. 직접 만든 로그인으로 확인되는 경우만 전용 로그아웃을 허용한다.

~~~powershell
.\crew-run.exe login --provider AGY --number 1 --dedicated
.\crew-run.exe logout --provider AGY --number 1 --dedicated
~~~

## 코드 작업과 실기기 검사

소유자가 신뢰하는 저장소와 검사 명령을 직접 지정한 경우만 허용한다. 작업 파일만 모델에 전달하지만 선택한 커밋의 Git 트리는 원격 검사 장비로 전송된다. 해당 소스를 받아도 되는 장비를 사용한다. Git에 포함된 민감 자료는 먼저 제거한다. 검사 명령은 실제 OS 사용자 권한으로 실행되므로 신뢰하는 코드와 별도 저권한 계정을 권장한다. 임시 디렉터리는 보안 샌드박스가 아니다.

1. 대상 저장소에서 기준 커밋을 확인한 뒤 한번만 `git branch crew-integration HEAD`로 통합 브랜치를 만든다. 기존 브랜치를 덮어쓰거나 체크아웃하지 않는다.
2. 예시의 저장소, 변경 허용 파일, 호스트 별칭과 실제 검사 명령을 수정한다. 실행 폴더의 `data/policy.json`으로 UTF-8 저장한다. 소스 저장소와 워커 정책을 분리한다. 시작할 때 읽으므로 정책 변경 후에는 실행 중인 업무를 확인하고 워커를 다시 시작한다.
3. Windows의 Workers.cmd는 인수 없이 실행하면 이 정책을 읽는다. 직접 지정할 때는 `crew-run watch --config 절대경로`로 시작한다. macOS와 Linux에서는 `./crew-run watch --config /absolute/policy.json`을 사용한다.

~~~json
{
  "repository": "D:/work/example",
  "files": ["src/", "README.md"],
  "checks": [
    {"os":"windows","arch":"x86_64","command":["cargo","test","--locked","--offline"],"timeout":240},
    {"host":"my-mac","os":"macos","arch":"aarch64","command":["cargo","test","--locked","--offline"],"timeout":240}
  ],
  "workers": 2,
  "reserve_percent": 5
}
~~~

검사 기기에는 Git과 해당 검사 도구, 오프라인 의존성이 준비돼 있어야 한다. SSH의 비대화형 PATH가 다르면 명령 첫 항목에 실제 실행 파일의 절대 경로를 사용한다. 워커가 정한 명령을 셸로 실행하지 않는다.

4. 리드가 `dispatch`할 때 `paths`에 변경할 파일을 정확히 적는다. 허용한 일반 UTF-8 파일 최대 64개, 제한된 본문 크기만 지원한다. 대규모 변경은 작은 파일 단위로 나눈다. 이 버전은 파일 생성과 수정 중심이다.
5. 별도 계정이 변경 전후와 후보 SHA를 검수한다. 승인과 모든 기기 검사를 통과하고 기준 커밋이 그대로일 때만 `refs/heads/crew-integration`을 갱신한다. 작업 트리, main, 원격 저장소, 실제 배포에는 자동 반영하지 않는다.

## 실패와 재개

- 대기 시 작업의 사유, `fleet`의 로그인·리셋·모델과 예비 잔량을 확인한다. `probe`로 수동 갱신할 수 있다. 슬롯이 가용으로 보여도 정책 예비분이나 독립 검수 조건으로 대기할 수 있다.
- 기기 검사만 실패했다면 리드가 `task_get`으로 현재 일감 번호와 lease를 확인하고 `task_decide`의 `retry_gate`로 같은 후보만 다시 검사한다. 새 모델 호출은 없다. 검수 거절에는 이 경로를 쓸 수 없다.
- 통합 도중 프로세스가 끊겼다면 보관된 검사 증거, 정책, 커밋과 실제 브랜치를 대조한다. 모두 일치하면 기한이 지난 작업을 완료 상태로 복구한다. 불일치는 사람이 확인한다. 명령 시간 초과 시 별도 하위 프로세스가 남을 수 있어 재시작 전 해당 기기의 작업을 확인한다.
- 미배정 작업은 리드가 취소할 수 있다. 중단된 작업을 재배정하기 전에 기존 시도의 결과와 부작용을 확인한다. `once`는 준비된 단계 하나를 처리하고 종료한다.
- 업그레이드는 새 폴더에 풀고 같은 로컬 장부 경로를 명시한다. 한 장부를 다른 개정의 실행 파일로 동시에 열지 않는다. 장부에는 질문과 본문이 저장되므로 개인 데이터로 관리한다.

실행 방식 참고 자료는 [Codex 비대화형 모드](https://learn.chatgpt.com/docs/non-interactive-mode), [Antigravity CLI](https://antigravity.google/docs/cli/headless/), [Grok CLI](https://docs.grok.com/build/cli/reference)다. 설치 버전과 구독 플랜에 따라 지원 범위가 달라진다.
