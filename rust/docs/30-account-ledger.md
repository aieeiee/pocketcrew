# 계정과 기기 통합 장부

리드는 등록한 작업 루트의 새 MCP 연결에서 `account_ledger`를 호출한다. 리드 임대, 워커 연결, 계정 전환은 발생하지 않는다. 슬롯 화면의 기기 이름으로 검색하면 그 기기에서 확인된 계정을 볼 수 있다. 기존 연결의 실행 상태와 여러 기기에서 수집한 관측은 분리한다.

## 일치 기준

- 신뢰하는 기기에서 공식 CLI로 확인한 이메일을 제공자별 지문으로 바꾼다. 원문 이메일과 프로필 경로는 장부로 전송하지 않는다. 같은 이메일에 복수 조직이 붙는 경우 조직별 결제 주체를 구분하지 못한다.
- `observed_logins`와 `device_pins`를 대조하고 일치하면 슬롯을 재사용한다. 신규 계정만 제공자별 다음 번호를 받는다. 신원 불명, API helper, 설치 흔적, 과거 실행만으로는 슬롯을 만들지 않는다.
- 하나의 슬롯을 여러 기기·프로필에서 관측할 수 있다. 로그인 전환은 현재 연결에만 반영한다. 다른 기기와 이전 계정의 한도 이력은 유지한다. `fleet`의 기존 실행 경로와 예약은 이 절차로 바뀌지 않는다.
- 수집 오류와 연결 실패는 로그인 해제로 계산하지 않는다. 기기 실패 시 마지막 연결은 last_slot으로 표시한다. 마지막 확인 후 20분이 지나거나 리셋 시각이 지났거나 없으면 현재 잔량을 null로 반환한다. last_remaining은 마지막 측정값이다.
- 기존 Guardian 보고는 승인된 peer ID로 연결한다. 같은 제공자 계정의 중복 보고는 한 잔량으로 표시한다. 계정이나 기기의 표시 이름은 배정 권한이 아니다.

## 설치

Rust 실행 파일과 Python 어댑터를 신뢰하는 저장소 외부의 사용자 전용 위치에 설치한다. 기존 슬롯 장부가 필요하다. 새 장부는 PocketCrew를 먼저 실행해 초기화한다.

~~~sh
cargo build --release --locked --bin crew-accounts --bin crew-dashboard --bin crew-project
~~~

`tools/account_sync.py`, `tools/account_probe.py`, `tools/claude_meter.py`를 설치한다. 컨트롤러는 Python 3.13, 원격 조회는 Python 3.9 이상을 권장한다. Windows용 Claude 계측은 winpty와 tzdata가 필요하다. 외부 장치의 SSH 호스트 등록과 정상적인 비대화형 접속이 선행돼야 한다. 새 SSH 인증을 시도하거나 호스트 키를 자동 신뢰하지 않는다.

아래 `devices.json`의 경로와 이름은 예시다. name은 기기의 socket.gethostname() 결과와 일치해야 한다. id는 최초 등록한 뒤 유지하는 기기별 고유 식별자다. 기등록된 Guardian은 해당 연결 ID를 peer에 넣는다. 로컬 기기는 ssh를 생략한다.

~~~json
{
  "registry": "/private/data/slots.db",
  "binary": "/private/bin/crew-accounts",
  "probe": "/private/bin/account_probe.py",
  "devices": [
    {"id":"first","name":"desktop","python":"/usr/bin/python3"},
    {"id":"second","name":"builder.local","ssh":"builder","python":"python3"}
  ]
}
~~~

기본 프로필과 기존 사용자 홈의 별도 Claude·Codex 프로필, 기존 AGY 조회용 프로필을 확인한다. Grok은 설치 여부만 관측한다. 암호화된 연결 목록, API 키, 인증 파일이나 대화 본문은 조회하지 않는다. CLI는 자체 캐시를 갱신할 수 있다.

Claude 주간 사용량을 조회할 경우에만 같은 폴더에 `devices.meters.json`을 추가한다. 기기 ID별 프로필 하나당 이미 신뢰한 작업 디렉터리를 지정한다. 계정당 대표 경로 하나면 충분하다.

~~~json
{"first":{".claude":"/work/example"}}
~~~

계측기는 새 임시 터미널에서 공식 /usage 메뉴만 열고 닫는다. 기존 세션 재개, 워크스페이스 승인, 로그인, 모델 프롬프트는 수행하지 않는다. 계정을 전후로 대조하고 일치하는 장부 연결에만 기록한다. 영어 주간 화면의 시간대와 리셋을 판독할 수 없는 경우 미확인 상태를 유지한다. 실패한 경로는 한 시간 쉬고, 최근 10분 안에 받은 주간 기록은 재사용한다.

## 실행과 점검

~~~sh
python3 -I -B account_sync.py --config /private/devices.json --dry-run
python3 -I -B account_sync.py --config /private/devices.json
crew-accounts read /private/data/slots.db
~~~

dry-run은 기기에 접속해 상태를 조회한다. 슬롯과 한도 기록은 쓰지 않으며 Claude 터미널 계측을 건너뛴다. 설정을 검증한 뒤 Windows에서는 `Register-AccountSync.ps1 -Config <설정 절대 경로> -Python <pythonw.exe 절대 경로>`로 사용자 로그인 시와 15분 간격 실행을 등록한다. 다른 운영체제는 같은 단발 명령을 사용자 스케줄러에 연결한다. 리드 컴퓨터가 꺼지거나 로그아웃하면 예약 조회도 멈춘다.

장부 옆의 `slots.db.sync.json`에는 마지막 실행 시각, 기기별 조회 수, 계측 성공·유예 수가 남는다. partial은 일부 프로필 신원 미확인을 뜻한다. 예약 작업 성공만으로 모든 기기의 인증을 추정하지 않는다. 리드에게 전달되는 정보에 계정 지문, 터미널 본문, SSH 주소는 포함되지 않는다.

~~~sh
python3 -I -B tools/account_ledger_flow.py --bin target/release
python3 -I -B tools/account_probe_flow.py
python3 -I -B tools/account_sync_flow.py
python3 -I -B tools/claude_meter_flow.py
~~~
