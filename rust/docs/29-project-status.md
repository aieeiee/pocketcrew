# 리드의 현재 상태 조회

새 대화는 `project_status`부터 호출한다. 이 기능은 등록한 작업 디렉터리에서 리드 모드로 시작한 `crew-project`에만 나타난다. 현재 권한을 유지하고, 업무 장부를 열거나 체크포인트를 쓰지 않는다. 기존 `status`는 임대를 얻을 수 있다.

| 호출 | 확인할 사항 |
| --- | --- |
| project_status | 기준 커밋, 막힌 조건, 누락된 증거 수와 앞 8개, 다음 판단 |
| project_work | 업무별 담당·세션·브랜치·진척·결과 ID, 첫 128건과 전체 집계 |
| project_git | 후보와 로컬의 HEAD·트리·작업 사본, 과거 게시판과 차이 |
| project_evidence | 빌드·시험·검수·배포의 대상, 시각, 리비전, 증거 일치 여부 |
| project_goals | 목표별 필수 증거와 충족 여부, 유효 결정과 대체된 ID |
| project_handoff | 현재 요약, 최근 상태를 확인할 업무 최대 12개, 목표·결정 개정값과 재확인 순서 |

모든 호출은 인자 없이 새로 수집한다. 여러 호출의 HEAD가 다르면 새 후보에서 다시 조회한다. 상시 프로세스나 별도 DB를 추가하지 않는다. 서로 다른 루트가 같은 소스를 읽어도 기존 작업 장부와 리드 임대는 루트별로 독립적이다.

## 연결

[프로젝트별 등록](27-project-coordination.md)을 마친 뒤 프로젝트 밖의 신뢰하는 사용자 전용 설정 폴더에 `profiles.json`과 나란히 `project-sources.json`을 둔다. 절대 경로는 설치 환경에 맞춘다. 예시는 Python 3.13을 이용하며 독립 실행 파일로 대체할 수 있다.

```json
[{"root":"/work/example","project":"sample","program":"/usr/bin/python3","args":["-I","-B","/private/project_probe.py","/private/source.json"],"ttl":900}]
```

저장소의 `tools/project_probe.py`를 신뢰하는 위치로 복사한다. 다음은 `source.json` 예시다.

```json
{"project":"sample","repository":"/work/example","records":"/private/records.json"}
```

선택 항목 `t3`에는 로컬 SQLite 경로, `t3_project`에는 프로젝트 ID, `assignments`에는 업무별 `{"task":{"thread":"1234abcd","branch":"feature"}}` 형식을 쓴다. 스레드 접두사가 유일할 때만 연결한다. 프로젝트 ID를 지정하면 보관·삭제한 스레드를 빼고 마지막 실행 상태를 집계한다. 대화 본문은 조회하지 않는다. 실행 종료는 업무 인수와 구분한다.

## 증거 계약

기본 어댑터는 Git에서 현재 상태를 읽는다. 빌드·검수·배포 시스템은 별도로 아래 형태의 `records.json`을 갱신한다. 다음 예시는 비어 있는 초기 상태이며 판정은 UNKNOWN이다.

```json
{"project":"sample","jobs":[],"proofs":[],"required":[{"id":"smoke","kind":"test","target":"host"}],"goals":[{"id":"start","requires":["smoke"]}],"decisions":[],"gate":null}
```

- 시각은 UTC Unix 초다. 식별자는 영문·숫자·점·밑줄·하이픈 1~96자다. 경로나 메시지 본문, 개인정보, 인증 정보는 넣지 않는다.
- jobs는 id, worker, session, state, at, progress_at, branch, receipt를 쓴다. 최근 running 보고와 진척이 모두 있어야 실행 중으로 센다. branch는 refs/heads/를 포함한 이름의 SHA-256 앞 20자다. 관측할 수 없는 연결은 null이다.
- gate에는 head, at, target, blocks, mismatch, notices를 넣는다. 마지막 세 항목은 ID 배열이다. 현재 후보에 대한 최신 검사만 사용한다.
- proofs는 required의 id·kind·target 외에 head, tree, result, at, artifact를 쓴다. 깨끗한 후보의 전체 커밋·트리와 일치하는 최신 pass, 40자 또는 64자 16진 증거 해시가 필요하다. 원본 파일을 직접 읽어 해시를 산출하는 책임은 어댑터에 있다. Rust는 해시 형식과 대응 관계를 확인하며 임의의 생산자 진술을 인증하지 않는다.
- decisions는 id, at, state와 선택 항목 goal, supersedes를 쓴다. 동일 범위에서 후속 approved가 명시적으로 가리킨 이전 결정을 대체한다. hold와 rejected는 보류한다. 미해석 지시는 검토 대상으로 둔다.
- 사용자 정의 어댑터는 위 레코드에 at, gaps, repo를 추가해 stdout에 JSON 하나만 출력한다. 전체 계약은 [Rust 입력 형식](../src/bin/crew_project/situation.rs)과 [동작 검사](../tools/situation_flow.py)에 있다. 신뢰한 프로그램만 지정한다. 실행 인자는 로컬 설정에서만 읽는다. 출력 상한은 512 KiB, 제한 시간은 25초다.

로컬 미병합 수는 각 HEAD에 도달하지 못하는 로컬 브랜치 수다. 오래된 순서로 최대 64개만 보여 준다. 7일 기준은 끝 커밋의 시각이며 대기 시작 시각과 다를 수 있다. 원격 fetch, merge, prune은 실행하지 않는다.

HOLD는 확인된 차단, UNKNOWN은 확인 부족, REVIEW는 다음 검토가 가능한 상태다. 모든 경우 실행·배포 권한은 부여하지 않는다. 실제 서비스 응답은 대상 기기에서 수집한 별도 증거가 필요하다.

```sh
cargo build --locked --bin crew-project
python -I -B tools/situation_flow.py --bin target/debug
```
