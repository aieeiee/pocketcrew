# 계정과 기기를 함께 예약하는 분산 배정

[계정 장부](30-account-ledger.md)의 기기 목록과 동일한 설정을 사용한다. 프로젝트 저장소에는 기기 정보나 운영 장부를 저장하지 않는다. 작업을 배정하는 리드와 워커는 동일한 중앙 장부와 프로젝트 desk를 사용하는 `crew-project`에 접속한다. 서로 다른 컴퓨터에서 같은 Git 원격을 사용하는 것만으로는 desk가 공유되지 않는다. SQLite 파일을 네트워크로 공유하지 않는다.

## 수집

설치된 account_sync.py 옆에 capacity_sync.py와 capacity_probe.py를 둔다. 갱신된 crew-accounts 실행 경로는 기존 설정에서 가져온다. 등록된 로컬 및 SSH 경로에서 표준 라이브러리만 사용하는 짧은 수집기를 실행한다. 기존 CLI 세션이나 모델은 호출하지 않는다.

```text
python -I -B capacity_sync.py --config <absolute-devices.json>
```

최초 수집 이후 시작한 MCP에 배정 도구가 표시된다. Windows에서는 같은 디렉터리의 Register-CapacitySync.ps1에 -Config와 -Python으로 절대 경로를 넘기면 로그인 시와 2분마다 현재 사용자의 제한 권한으로 실행한다. 다른 환경에서는 동일 명령을 2분 주기로 실행한다. 동시 실행은 차단한다. 장부 옆 .capacity.json에는 성공과 실패 건수만 기록한다.

## 배정 순서

1. 리드가 `worker_pool`로 후보와 기기별 제외 사유 집계를 읽는다. device에 기기 ID를 지정하면 제외한 조합의 수치도 표시한다. 이 조회는 리드 임대를 획득하지 않는다. eligible_pairs는 계정과 기기 조합 수다. ready는 이 프로젝트에서 대기 의사를 밝힌 워커다. 둘 다 실제 착수 수와 구분한다.
2. 신뢰하는 워커 클라이언트는 `crew-project <profiles.json 절대경로> <고유 actor> worker`로 연결한다. 현재 실행 환경에 대응하는 device, provider, number를 선택해 `worker_ready`를 호출한다. 장부와 대조하지만 원격 프로세스의 신원을 증명하지는 않는다. 대기 중 90초 안에 갱신하고 같은 연결에서 `task_claim`을 확인한다.
3. 리드는 `status`에서 mine과 epoch를 확인한다. `task_add`로 독립된 업무를 등록하고 `worker_distribute`에 epoch와 선택적 limit(1~32)을 전달한다. 쓰기마다 고유 request_id를 사용한다. 전송 오류 재시도에만 같은 ID와 같은 인수를 사용한다. 재시도 응답은 과거 기록이다.
4. 검수를 우선하고 점수가 높은 후보부터 예약한다. 같은 actor나 구현 계정에는 검수를 주지 않는다. 같은 장부 전체에서 기기당 1건, 계정당 1건을 예약한다. 이 제한은 해당 배정 경로에 적용된다. 외부 도구에서 직접 시작한 작업까지 잠그지는 않는다.
5. assigned는 수신 대기다. 워커의 `task_claim`이 현재 자원과 계정 조건을 다시 확인한 뒤 running 또는 reviewing으로 바꾼다. 90초 내에 수신하지 않은 예약은 다음 분산 배정 때 반환한다. 수신한 작업은 `task_renew`로 유지한다. 수신 이후 만료되면 리드가 실제 상태 확인 후 `task_decide`로 처리할 때까지 예약을 유지한다.
6. `task_report` 또는 `task_review`가 성공하면 예약을 반납한다. 다음 업무를 받으려면 다시 대기 등록한다. 기존 수동 claim과 별도 실행기용 dispatch는 기존 절차를 유지한다. 분산 배정은 프로세스 실행, 로그인, 모델 호출, 병합, 배포 권한을 부여하지 않는다.

## 판단 기준

- 로그인·한도는 20분, 자원 표본은 3분까지 유효하다. 미래 시각, 미확인 계정, 미확인 잔량, 지난 리셋, 오프라인, 사용 중인 슬롯과 피어는 제외한다.
- CREW_MAX_CPU_PERCENT 기본 95 미만, CREW_MIN_MEMORY_MIB 기본 1024 이상, CREW_MIN_DISK_MIB 기본 2048 이상을 요구한다. Windows 커밋 여유도 메모리 하한을 적용한다. 디스크는 홈과 임시 경로 중 작은 값이다. 별도 작업 볼륨은 실행 직전에 확인한다.
- CREW_WORKER_RESERVE_PERCENT 기본 20을 초과해야 한다. Codex와 Claude는 공통 한도, AGY는 Gemini Models를 대상으로 유효한 한도 중 최소 잔량을 사용한다. AGY의 리셋이 없는 100% 단기 창은 단독 근거로 쓰지 않는다. 특수 모델의 개별 접근 권한은 별도 확인한다.
- 점수는 잔량 정수 백분율의 두 배에 CPU 유휴 백분율을 더한다. 실행 중인 프로세스의 미래 소비량을 예측하지 않는다.
- `tools/dispatch_flow.py --bin target/release`는 임시 장부와 독립 MCP 프로세스에서 중복 배정, 재시도, 부하 상승, 검수 분리, 만료 복구를 검사한다.
