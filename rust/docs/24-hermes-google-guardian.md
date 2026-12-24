# 24 · Hermes의 Google AI Ultra 월간 한도

23번 가디언 계약의 실행 경로는 `hermes`, 프로바이더는 `google`, 한도 그룹은 `Google AI Ultra`, 기간은 `monthly`다. Antigravity의 5시간 및 주간 한도와 독립적으로 보관한다. 같은 계정을 여러 기기에서 보고해도 잔량을 더하지 않는다.

## 지원 조건

Hermes가 설치한 Google 플러그인의 `google-ai-ultra` 프로필이 `account_status`, `fetch_account_usage`, 요청 시 조회 정책을 모두 제공해야 한다. 플러그인의 일반 사용량 조회 기능만 호출한다. 모델 요청, 로그인 변경, 직접 인증 파일 접근은 수행하지 않는다. 공식 플러그인은 필요하면 자체 인증 갱신을 수행할 수 있다.

계정의 로그인 상태, 이메일, Google 주체가 측정 전후에 일치해야 한다. 성공한 측정의 Monthly allowance 사용률을 잔여 비율로 변환한다. 리셋 시각이 없으면 비워 둔다. 조회 불가, 180초를 넘긴 기록, 계정 변경, 구버전 플러그인에서는 제출하지 않는다.

## 실행

신뢰하는 Hermes 설치의 Python 실행 파일과 소스 디렉터리를 사용한다. 아래의 환경 변수는 각 기기의 실제 설치 경로와 승인한 리드 ID로 설정한다. HERMES_HOME은 해당 로그인이 있는 Hermes 홈이다.

```sh
export HERMES_HOME
"$HERMES_PYTHON" -I -B "$ADAPTER" --hermes-src "$HERMES_SRC" --stdio
"$HERMES_PYTHON" -I -B "$ADAPTER" --hermes-src "$HERMES_SRC" --monitor "$CREW_MONITOR" --slots "$SLOTS_DB" --lead "$LEAD_ID"
```

첫 명령은 개인 식별용 이메일을 내보내지 않는다. 출력에 계정별로 고정된 지문이 포함되므로 공개 로그에 저장하지 않는다. 두 번째 명령은 로컬 crew-monitor의 표준 입력으로만 계정과 측정값을 전달한다. 각 호출은 한 번만 조회한다. 플러그인의 요청 시 조회 정책에 따라 상시 폴링을 등록하지 않는다.

오프라인 검사는 저장소에서 `python3 -B adapters/hermes/test_google.py`로 실행한다.
