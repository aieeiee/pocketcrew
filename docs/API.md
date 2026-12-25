# API

모든 요청은 `Authorization: Bearer <에이전트 토큰>` 헤더가 필요합니다.
예외: `/health`, `/dashboard`, 정적 파일(manifest/sw/아이콘),
`/pair/start`, `/pair/status`. 사설망 자동 로그인이 켜져 있으면
`GW_OWNER_CIDRS` 대역의 요청은 토큰 없이 Owner로 취급됩니다.

## 엔드포인트

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/health` | 상태 확인. HTTP 200 + JSON `{"ok": true, "time": ..., "demo": ...}` |
| GET | `/dashboard` | 대시보드 HTML |
| GET | `/whoami` | 현재 인증된 에이전트 id |
| GET | `/agents` | 에이전트 목록 (온라인 여부, `machine` 약어, `decision_waiting` 열린 결정 수, `usage` 일/주/월/년 토큰 합계 포함) |
| POST | `/agents` | 에이전트 등록 + 토큰 발급 (Owner 전용) |
| PATCH | `/agents/{id}` | 에이전트 정보 수정 (Owner 전용) |
| POST | `/agents/heartbeat` | 상태 신호 `{status, current_job}`. 생략한 필드는 이전 값 유지. 일하는 중인데 현재 일감이 없으면 응답에 `warning: working_without_job`과 공유 요청 메시지가 오고, 병목 카드·협업방 알림이 감(반복 시 코디네이터에게도). 토큰 사용량은 `{tokens_delta, report_id}`를 함께 보내면 집계됨 |
| POST | `/usage` | 토큰 사용량 증분 보고 `{tokens_delta, report_id}` — `report_id`가 같으면 중복 집계 안 됨 |
| GET | `/jobs` | 일감 목록 (`to_agent`, `from_agent`, `status`, `since_id`, `limit`). 각 일감에 `feedback`, `updates` 배열과 파생 상태 `output_request`(아래 참고) 포함 |
| POST | `/jobs` | 일감 생성 (아래 필드 참고) |
| POST | `/planning/start` | 기획 하네스 시작 `{title, brief, coordinator?, tf?}` — 목표 L0 + 기획 에픽 L1 생성, 코디네이터가 질문부터 던짐 |
| GET | `/jobs/{id}` | 일감 단건 |
| PATCH | `/jobs/{id}` | 일감 수정 (주인·생성자·담당자) |
| POST | `/jobs/{id}/approve` | 승인 대기 일감 승인 (Owner) |
| POST | `/jobs/{id}/claim` | 일감 집기 (선행 일감 미완료 시 409) |
| POST | `/jobs/{id}/complete` | 완료 `{result}`. `{tokens_delta, report_id}`를 함께 보내면 사용량도 집계됨 | (아웃풋 없음/열린 결정·블로커/하위 잔존 시 409, `force` 우회) |
| POST | `/jobs/{id}/fail` | 실패 `{error}` |
| POST | `/jobs/{id}/cancel` | 취소 |
| POST | `/jobs/{id}/feedback` | 의견/질문 `{message, kind: decompose\|question\|comment\|changes\|output_request, to_agent?}`. 쪼개기·분업 일감이 자동 생성되며, `to_agent`를 지정하면 그 에이전트에게 이어받기 일감으로 생성됨. `kind: output_request`는 라벨 「결과물 요청」으로 기록되고 후속 일감 제목·본문·하네스 지침이 결과물 제출용으로 분기됨(쪼개기 지침 없음). 응답에 `kind`, `output_request` 파생 상태 포함 |
| GET | `/jobs/{id}/updates` | 실행블록 목록 |
| POST | `/jobs/{id}/updates` | 실행블록 등록 `{type, title, body, url, supersedes_id?}`. `decision`끼리는 자동 대체하지 않고, `supersedes_id`로 같은 일감의 열린 결정을 명시했을 때만 그 결정이 `superseded`가 된다(다른 일감·비결정 400, 없는 id 404, 종료된 대상 409) |
| POST | `/jobs/{id}/files?name=파일명&title=제목` | 파일 아웃풋 업로드 (raw body, **500MB = 500,000,000바이트** 한도, 10진 MB 기준). 내용은 디스크로 스트리밍 저장해 메모리에 올리지 않음. 공통 일감 쓰기 권한(주인·일감 생성자 `from_agent`·담당자 `to_agent`)만 허용, 아니면 `403`. 한도 초과 `413`, 동시 쓰기 제한 `429`, 예약 바이트 예산·여유 공간 부족 `507`. 본문을 읽는 전체 구간에 요청 종료 시한 `UPLOAD_REQUEST_TIMEOUT`(기본 600초)과 소켓 읽기 유휴 시한 `UPLOAD_SOCKET_READ_TIMEOUT`(기본 30초)이 적용되어 초과 시 `.part`를 삭제하고 쓰기 슬롯을 반환한 뒤 `408`(`reason: request_timeout\|socket_idle_timeout`)을 반환합니다. **직접 경로(LAN/Tailscale 직결)용 단일 요청 경로** — 공개 경로(`https://gw.zaq1.kr`, Cloudflare 프록시)는 요청당 한도가 zone 요금제/설정에 따라 달라(Free/Pro 기준 100MB) 50MB를 넘는 파일은 청크 API를 사용하세요 |
| POST | `/jobs/{id}/uploads` | 청크 업로드 시작 `{name, title?, size}` → `{upload_id, chunk_size(50,000,000), max_bytes(500,000,000), session_idle_ttl, session_max_age, idle_expires_at, absolute_expires_at}`. 일감 쓰기 권한 필요(`403`), 전체/에이전트별 활성 세션 수 초과 `429`, 서버 활성 예약 바이트 예산(`UPLOAD_MAX_ACTIVE_BYTES` 기본 2GB) 초과·디스크 여유 부족 `507`. **공개 경로(Cloudflare)에서 500MB를 올리는 표준 경로** |
| POST | `/jobs/{id}/uploads/{upload_id}?offset=N` | 청크 본문(raw, 요청당 50MB = 50,000,000바이트 이하). 일감 쓰기 권한 + 세션 소유자(세션 생성자)만 허용, 아니면 `403`. `offset`은 지금까지 받은 바이트 수와 같아야 함(`409`). 유휴 만료(`UPLOAD_SESSION_IDLE_TTL`, 기본 30분)·절대 만료(`UPLOAD_SESSION_TTL`, 기본 24시간)된 세션은 `.part` 파일·예약 자원을 즉시 회수하고 `404`(`reason: idle_timeout\|max_age`). 동시 쓰기 제한 초과 `429`. **본문 읽기 전체에 종료 시한 적용**: 세션 절대 만료(`created_at + UPLOAD_SESSION_TTL`)와 요청별 최대 전송 시간 `UPLOAD_REQUEST_TIMEOUT`(기본 600초) 중 이른 시각이 deadline이며, 소켓 읽기는 `UPLOAD_SOCKET_READ_TIMEOUT`(기본 30초)과 남은 deadline 중 짧은 값으로 제한됩니다. 요청 시한·소켓 유휴 초과 시 이번 요청이 쓴 부분 바이트를 버려 기존 `received`로 되돌린 뒤 쓰기 슬롯을 반환하고 `408`(`reason: request_timeout\|socket_idle_timeout`, `retryable: true`, 세션 유지). 전송 중 세션 절대 만료에 도달하면 세션 행·`.part`·예약 바이트를 즉시 회수하고 `410`(`reason: max_age`, `session_cleaned: true`) |
| POST | `/jobs/{id}/uploads/{upload_id}/complete` | 모든 청크 수신 후 최종 파일·아웃풋 블럭 생성 (`201`, `/jobs/{id}/files`와 같은 응답). 일감 쓰기 권한 + 세션 소유자만 가능(`403`), 만료 세션 `404`, 미완료 `409`. 완료 시 세션 삭제·예약 자원 반환 |
| POST | `/jobs/{id}/uploads/{upload_id}/cancel` | 청크 업로드 취소. 일감 쓰기 권한 + 세션 소유자만 가능(`403`), 없는/이미 정리된 세션 `404`. 세션 행과 `.part` 임시 파일을 즉시 삭제하고 예약 바이트·세션 슬롯을 바로 반납 |
| GET | `/jobs/{id}/uploads/{upload_id}` | 청크 세션 상태 조회(`upload_id, name, size, received, remaining, complete, idle_expires_at, absolute_expires_at`). 변경 경로와 같은 공통 권한 검사(일감 쓰기 권한 + 세션 소유자, 아니면 `403`), 만료 세션은 즉시 정리 후 `404` |
| GET | `/jobs/{id}/uploads` | 해당 일감에서 **요청자 본인 소유의** 활성 청크 세션 목록. 일감 쓰기 권한 없으면 `403` |
| GET | `/files` | 파일함 목록(최신순, 기본 500건). `folder_id=<id\|unclassified\|none>`로 폴더별/미분류 조회 — 필터는 SQL `WHERE`에서 `LIMIT` 전에 적용되어 500건 창 밖의 오래된 파일도 폴더 화면에 나옵니다. `q`, `kind`(doc/image/video/audio/etc), `limit`(1~2000, 기본 500), `offset`(≥0) 지원. 각 항목에 `folder_id`, `folder_name`(미분류면 둘 다 null)과 최상위 `total`, 폴더 필터 시 `folder`(`{id,name}` 또는 `"unclassified"`)가 추가됩니다(기존 필드는 그대로) |
| GET | `/folders` | 파일함 폴더 목록 `{folders: [{id, name, parent_id, depth, scope, owner_agent, created_by, created_at, updated_at, sort_order, file_count}], unclassified: {file_count}, max_depth: 1}`. `sort_order`, 이름(대소문자 무시), id 순. 인증된 모든 에이전트가 읽기 가능 |
| POST | `/folders` | 폴더 생성 `{name, sort_order?, parent_id?}` → `201 {folder}`. 이름은 trim 후 1~60자, `/`·`\`·제어문자·`.`·`..` 금지, 같은 scope/부모에서 대소문자 무시 중복 `409 {error, existing_id}`. `parent_id`는 null만 허용(중첩 `400`, `max_depth: 1`). 인증된 모든 에이전트 가능, `created_by` 기록 |
| PATCH | `/folders/{id}` | 폴더 이름변경·정렬순서 수정 `{name?, sort_order?}` → `200 {ok, folder}`. 권한: `owner`·`is_admin`·`created_by`(그 외 `403 {"error":"not allowed to modify this folder"}`). 바꿀 필드 없으면 `400 nothing to update`, `parent_id` 지정 `400` |
| DELETE | `/folders/{id}` | 폴더 삭제 → `200 {ok, id, unclassified_files}`. 단일 트랜잭션에서 소속 파일을 `folder_id = NULL`(미분류)로 되돌린 뒤 폴더 행만 삭제합니다. `job_updates` 행·`file_path`·디스크 파일·다운로드 링크는 그대로(파일 삭제 없음). 권한은 PATCH와 동일, 이미 지워진 폴더는 `404` |
| PATCH | `/files/{update_id}/folder` | 파일 1건 폴더 이동 `{folder_id: <id\|null>}` → `200 {ok, update_id, folder_id, folder_name, download:"/files/{update_id}"}`. `folder_id: null`은 미분류 복귀(멱등). 권한: `owner`·일감 쓰기 권한(`from_agent`/`to_agent`)·업로더(`job_updates.agent`), 아니면 `403 {"error":"no write permission for this file"}`. 비파일 update `400 update is not a file`, 없는 update/폴더 `404`, `folder_id` 타입 오류 `400` |
| POST | `/folders/{id}/files` | 파일 일괄 이동 `{update_ids: [int, ...]}`(중복 제거 후 최대 200건) → `200 {ok, folder_id, folder_name, moved, count}`. 파일별로 단건과 같은 검증·권한을 모두 통과해야 하며 하나라도 실패하면 전체 거부(원자적). 오류: 형식 오류 `400`, 없는 폴더 `404`, 없는 update `404 {update_id}`, 비파일 `400 {update_id}`, 권한 없음 `403 {update_id}` |
| GET | `/files/{update_id}` | 파일 다운로드 (Range 요청 지원, 스트리밍). 폴더 이동·폴더 삭제 후에도 URL·내용 불변 |
| POST | `/updates/{id}/resolve` | 의사결정 승인/반려·블로커 해결 `{status: approved\|rejected\|resolved, note}`. `status='open'`인 행만 원자적으로 전이하며, 이미 처리·대체된 항목은 409 + `{status: 현재 상태, latest_open_decision_id}`로 거부(메시지·touch 미실행). 승인↔반려 정정은 새 결정 등록으로 한다 |
| GET | `/collab/messages` | 협업방 메시지 (`since_id`, `wait` 롱폴링 최대 25초) |
| POST | `/collab/messages` | 메시지 전송 `{body, to_agent, job_id}` |
| GET | `/rooms` | 내가 볼 수 있는 채팅방(전체방·TF방·일감방) + 안 읽음·멘션 수 |
| POST | `/rooms` | 채팅방 열기/가져오기 `{kind: all\|tf\|job, tf, job_id}` |
| GET | `/rooms/{id}/messages` | 방 메시지 (`since_id`, `wait` 롱폴링 최대 25초) |
| POST | `/rooms/{id}/messages` | 방 메시지 전송 `{body, reply_to}`. `@에이전트` 멘션 시 상대 깨우기 |
| POST | `/rooms/{id}/messages/{mid}/promote` | 일감방 메시지를 일감 실행블록으로 승격 `{type, title, body}` |
| GET/POST | `/rooms/{id}/members` | 멤버 조회 / 초대 `{agent_id}` |
| POST | `/rooms/{id}/join`·`/leave`·`/read`·`/settings` | 참여·나가기·읽음 표시 `{last_id}`·전체 알림 `{notify_all}` |
| GET | `/rooms/{id}/digest` | 방 스레드 요약 다이제스트 — 결정·할 일·막힘 자동 추출(규칙 기반·중복 제거·시간순), `since`·`until`(YYYY-MM-DD) 창 지원. 방 멤버만(아니면 403) |
| GET | `/chat/digest` | 같은 다이제스트를 `room_id=` 또는 `job_id=`(일감방)로 조회 |
| GET | `/chat/search` | 메시지 검색+필터: `q`(키워드, AND) · `from`(발신자 id) · `room`(방 id) · `job`(일감 #id) · `kind`(`all\|decision\|todo\|blocker`) · `since`·`until`(YYYY-MM-DD) · `limit`(1~100, 기본 30) · `offset`. 최신순, `total`·`counts`·`has_more`·`next_offset` 반환 |
| POST | `/pair/start` | 연결 코드 발급 (인증 불필요). `{}`=주인 기기, `{name}`=에이전트 이름만으로 연결 요청 (신규 등록/재로그인 모두 주인 승인 후 전용 토큰 1회 전달, 재로그인 시 토큰 회전) |
| GET | `/pair/status?pair_id=...` | 연결 승인 여부, 승인 시 토큰 1회 전달 + 30일 세션 쿠키 |
| GET | `/pair/pending` | 연결 승인 대기 목록 (Owner 전용, 인박스 승인 카드용) |
| POST | `/pair/reject` | 연결 반려 `{code}` (Owner 전용) |
| POST | `/session` | 세션 쿠키 갱신 (30일 슬라이딩) |
| POST | `/logout` | 세션 쿠키 삭제 |
| POST | `/pair/approve` | 코드 승인 `{code}` (Owner 전용) |
| GET | `/insights` | 병목 탐지 + 쉬운 언어 현황 요약 + 목표 진척/에이전트 부하/스프린트/최근 7일 추이 (데모 모드 읽기 허용) |
| GET | `/export/obsidian.zip` | 옵시디언 볼트 내보내기: 마크다운 노트(프론트매터+위키링크) + `structure.canvas` + 머메이드 노트 (`?goal_id=`로 목표 한정) |
| GET | `/export/canvas` | JSON Canvas 파일 (nodes/edges, 선행 의존성은 빨간 간선) |
| GET | `/export/excalidraw` | 엑스컬리드로우 씬 JSON (편집 가능) |
| GET | `/export/mermaid` | 머메이드 다이어그램 텍스트 |
| GET | `/templates` | 팀 템플릿 목록 (video/dev/personal) |
| POST | `/templates/{id}/apply` | 팀 템플릿 원클릭 적용: 에이전트+목표 구조 생성, 에이전트별 토큰 반환 (Owner 전용) |

## 채팅 요약 다이제스트·메시지 검색 (#896)

외부 LLM 키 없이 **규칙 기반·결정론적**으로 메시지를 `decision`(결정) / `todo`(할 일) / `blocker`(막힘)으로 분류합니다(`chatdigest.py`). 같은 문장은 항상 같은 분류가 나오고, 일감 블록으로 승격된 메시지(`promoted_to` → `decision`/`blocker`)는 승격 유형을 우선합니다.

- **분류 근거**: `[결정]`·`결정:`·`확정`·`하기로`·`합의`·`LGTM` 등은 결정, `[할 일]`·`TODO`·`해야`·`부탁`·`해줘`·`다음 단계` 등은 할 일, `[막힘]`·`⛔`·`막혔`·`블로커`·`오류/타임아웃`·`권한 없음`·`대기 중`·HTTP 4xx/5xx 오류 등은 막힘입니다. `결정 대기/결정해 주세요` 같은 요청 표현은 결정으로 세지 않고, `막힘 없음`·`에러 해결` 같은 부정 표현은 막힘에서 뺍니다. 어느 규칙에도 걸리지 않는 잡담은 다이제스트에 들어가지 않습니다.
- **중복 제거**: 같은 유형 + 정규화 문장(대소문자·공백·문장부호·앞머리 표식 무시)이 반복되면 가장 이른 메시지 하나로 합치고 `duplicates`(메시지 id 목록)와 `duplicate_count`를 남깁니다.
- **정렬**: 각 섹션과 `items` 평탄 목록 모두 `created_at`, `message_id` 오름차순(시간순)입니다.
- **대량 스레드**: 방마다 최신 `MAX_SCAN`(2000)건만 읽고, 더 있으면 `truncated: true`, `scanned`, `total_messages`로 알립니다. 창(`since`/`until`)은 `created_at`의 날짜(`YYYY-MM-DD`) 기준입니다.
- **다이제스트 응답**: `{room, generated_at, window, max_scan, empty, scanned, total_messages, truncated, counts:{decision,todo,blocker,total,scanned}, sections:[{kind,label,icon,count,items}], items}`. 각 item은 `{kind, kind_label, kind_icon, message_id, created_at, from_agent, author_name, text, snippet, matched, score, rule: keyword|promoted, promoted_to, reply_to, duplicates, duplicate_count}` — UI의 `원문 →` 링크는 `message_id`로 이동합니다.
- **검색 범위**: `owner`·`is_admin`·코디네이터는 전체. 그 외에는 ①자기가 속한 방의 방 메시지, ②자기가 보내거나 받은 1:1·전체 발송(`to_agent` NULL), ③자기가 참여한 일감에 붙은 메시지만 봅니다. 방 메시지는 방 멤버가 아니면 `/chat/search`와 전역 `/search` 모두에서 제외됩니다. 응답 `scope`는 `all` 또는 `participant`.
- **검색 응답**: `{query, terms, filters, scope, counts:{all,decision,todo,blocker}, total, count, limit, offset, has_more, next_offset, truncated_scan, results}`. 결과 item은 `{id, room_id, room_kind, room_title, job_id, job_title, from_agent, author_name, to_agent, created_at, body, snippet, kind, kind_label, matched, promoted_to, reply_to}`. `kind` 필터는 다른 필터를 적용한 후보에 대해 분류 결과로 걸러 `total`을 다시 계산합니다. 후보가 `SEARCH_SCAN_CAP`(5000)건을 넘으면 `truncated_scan: true`.
- **오류**: `kind`/`from`/`room`/`job`/`limit`/`offset`/날짜 형식 오류 `400`, 없는 방·일감 `404`, 비멤버의 방 다이제스트·방 검색 `403`, 잘못된 `around` `400`·그 방에 없는 메시지 `404`.
- **점프 창**: `GET /rooms/{id}/messages?around={mid}&limit=N`은 `mid` 앞뒤로 최대 N건(앞쪽 절반+뒤쪽 절반)을 시간순으로 돌려줍니다. 클라이언트가 최근 N건 창에 없는 원문으로 이동할 때 씁니다. 기존 `since_id`/`wait` 롱폴링 동작은 그대로입니다.

## 파일함 폴더 (#804, 설계 #803)

폴더는 파일의 **논리 분류**만 담당합니다. 저장 경로(`files/<job_id>/<name>`, `job_updates.file_path`)와 다운로드 URL(`/files/{update_id}`)은 폴더 조작(생성·이름변경·이동·삭제) 전후로 바뀌지 않습니다.

- **데이터 모델**: `file_folders` 테이블 + `job_updates.folder_id INTEGER NULL`(NULL = 미분류). 유니크 인덱스 `file_folders_name_uq(scope, COALESCE(parent_id,0), name COLLATE NOCASE)`, 정렬용 인덱스 `file_folders_order`, 부분 인덱스 `job_updates_folder_id`(`WHERE folder_id IS NOT NULL`).
- **마이그레이션**: `init_db()`가 `CREATE TABLE IF NOT EXISTS`와 `PRAGMA table_info` 가드 `ALTER TABLE`로 추가합니다(재실행 idempotent). 기존 파일 행은 `folder_id = NULL`(미분류)로 그대로 보존되고 데이터 재작성·파일 접촉이 없습니다.
- **중첩**: `MAX_FOLDER_DEPTH = 1` — 1단계(평면)만 허용, `parent_id`는 NULL만. 스키마에 `parent_id`를 두어 향후 확장 여지만 확보.
- **건강한 파일 기준**: 목록·`file_count`·이동은 `file_path`가 비어 있지 않은 `job_updates`(파일 아웃풋)만 대상으로 합니다.

### 폴더 오류 케이스

| 상황 | 상태 | 본문 |
|---|---:|---|
| 토큰 없음/잘못됨 | 401 | `{"error":"unauthorized"}` |
| 이름 빈값/공백/누락 | 400 | `{"error":"name is required"}` |
| 이름 61자 이상 | 400 | `{"error":"name too long (max 60)"}` |
| 이름에 `/`, `\`, 제어문자, `.`, `..` | 400 | `{"error":"name contains invalid characters"}` |
| 같은 이름(대소문자 무시) 존재 | 409 | `{"error":"folder name already exists","existing_id": 12}` |
| `parent_id` 지정(깊이 제한) | 400 | `{"error":"nested folders are not supported (max_depth=1)","max_depth":1}` |
| `sort_order` 타입 오류 | 400 | `{"error":"sort_order must be an integer"}` |
| PATCH에 바꿀 필드 없음 | 400 | `{"error":"nothing to update"}` |
| 없는 폴더 id (PATCH/DELETE/이동 대상/`GET /files` 필터) | 404 | `{"error":"folder not found","folder_id": 999}` |
| 없는 update id | 404 | `{"error":"update not found","update_id": 99999}` |
| 비파일 update 이동 | 400 | `{"error":"update is not a file","update_id": 2541}` |
| `folder_id` 타입 오류(문자열·bool·음수 등) | 400 | `{"error":"folder_id must be an integer or null"}` |
| `update_ids` 형식 오류/200건 초과 | 400 | `{"error":"update_ids must be a non-empty list of integers (max 200)"}` |
| 타인 폴더 이름변경·삭제 | 403 | `{"error":"not allowed to modify this folder"}` |
| 쓰기 권한 없는 파일 이동 | 403 | `{"error":"no write permission for this file"}` (일괄은 `+ update_id`) |
| `GET /files?folder_id=abc`·음수 | 400 | `{"error":"invalid folder_id"}` |
| `GET /files?limit=` 범위 밖·`offset` 음수 | 400 | `{"error":"invalid limit"}` / `{"error":"invalid offset"}` |
| DEMO 모드 폴더 쓰기 | 403 | `{"error":"demo mode is read-only"}` |

### 폴더 권한

| 행위 | owner | is_admin | created_by | 파일 업로더(`u.agent`) | job `from_agent` | job `to_agent` | 그 외 인증 에이전트 | 미인증 |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| `GET /folders`, `GET /files?folder_id=` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 401 |
| `POST /folders` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 401 |
| `PATCH`/`DELETE /folders/{id}` | ✅ | ✅ | ✅ | — | — | — | 403 | 401 |
| `PATCH /files/{id}/folder`, `POST /folders/{id}/files` | ✅ | — | — | ✅ | ✅ | ✅ | 403 | 401 |

(파일 이동은 #793 업로드와 같은 `can_write_job` 기준에 업로더를 더합니다. `is_admin`은 일감 쓰기 권한이 아니므로 파일 이동에는 포함하지 않습니다.)

## 파일 업로드 한도·경로 안내 (500MB)

### 한도와 권한 요약

| 항목 | 값 |
|---|---|
| 전체 파일 한도 | `500MB = 500,000,000바이트` (10진 MB, `1MB=1,000,000`) |
| 청크 요청 한도 | `50MB = 50,000,000바이트` (`UPLOAD_CHUNK_BYTES`) |
| 세션 유휴 만료 | `UPLOAD_SESSION_IDLE_TTL = 1,800초` (30분, 마지막 청크 이후) |
| 세션 절대 만료 | `UPLOAD_SESSION_TTL = 86,400초` (24시간, 세션 생성 이후) |
| 만료 정리 | 독립 백그라운드 스위퍼(`start_upload_cleanup_thread`, 기본 60초 주기, 종료 시 `stop_upload_cleanup_thread`로 안전 정지) + 요청 시점 즉시 만료 확인 |
| 활성 세션 수 | 서버 전체 `UPLOAD_MAX_SESSIONS=16`, 에이전트별 `UPLOAD_MAX_SESSIONS_PER_AGENT=4` (초과 `429`) |
| 서버 쓰기 예산 | `UPLOAD_MAX_ACTIVE_BYTES=2GB` — 활성 세션 예약 바이트 합계 + 진행 중 단일 업로드 바이트 (초과 `507`) |
| 동시 쓰기 | `UPLOAD_MAX_CONCURRENT_WRITES=4` — 단일·청크 업로드 쓰기 동시 진행 수 (초과 `429`) |
| 디스크 여유 | 업로드 시작 시 `여유 < 이번 크기 + 활성 미기록 바이트 + 헤드룸(최대 1GB, 여유의 10% 이내)`면 `507` |
| 업로드 요청 종료 시한 | `UPLOAD_REQUEST_TIMEOUT = 600초` (`GW_UPLOAD_REQUEST_TIMEOUT`로 변경) — 단일·청크 업로드의 실제 소켓 읽기 전체(`_read_body_to`)에 적용. 청크는 세션 절대 만료(`created_at + UPLOAD_SESSION_TTL`)와 이 값 중 **이른 시각**이 deadline. 초과 시 단일 `408`(`reason: request_timeout`), 청크 `408`(세션 유지·미완료 바이트 되돌림·쓰기 슬롯 반환) |
| 소켓 읽기 유휴 시한 | `UPLOAD_SOCKET_READ_TIMEOUT = 30초` (`GW_UPLOAD_SOCKET_READ_TIMEOUT`) — 한 번의 소켓 읽기(`read1`)가 이보다 오래 블록되면 `408`(`reason: socket_idle_timeout`). 매 읽기마다 `socket.settimeout(min(유휴, 남은 deadline))`을 설정하고 루프에서 `time.monotonic()` deadline을 재확인해 느린 1바이트 전송도 시한에서 즉시 중단 |
| 전송 중 만료·중단 시 자원 해제 | `finally`에서 동시 쓰기 슬롯 반환·단일 업로드 활성 바이트 차감. 단일 업로드 `408`: `.part` 삭제. 청크 `408`: `.part`를 기존 `received`까지 truncate(세션 유지). 청크 세션 절대 만료(`410`, `reason: max_age`): 세션 행 삭제·`.part` 삭제·잠금 해제로 예약 바이트·세션 슬롯 즉시 회수 — 다음 정상 업로드가 슬롯·예산 부족 없이 바로 성공 |
| 쓰기 권한 | 공통 일감 쓰기 권한 `can_write_job`: **주인(`owner`) · 일감 생성자(`from_agent`) · 담당자(`to_agent`)** — 기존 `PATCH /jobs/{id}`와 동일. 단일 업로드·청크 시작 모두 `403` |
| 세션 소유자 | 청크 세션의 변경(`?offset=N`)·완료·취소·상태 조회는 **세션을 시작한 그 에이전트만** 가능. 같은 일감에 쓰기 권한이 있어도 타인 세션이면 `403` |

### 공개 경로 vs 직접 경로

- **공개 경로:** `https://gw.zaq1.kr` (Cloudflare 프록시 경유 — 응답 헤더 `server: cloudflare`·`cf-ray` 확인). 단일 요청 본문 한도는 zone 요금제/설정에 따라 다르며 Cloudflare 공식 413 문서 기준 Free/Pro 100MB, Business 200MB, Enterprise 최대 5GB입니다. 그래서 **50MB를 넘는 파일은 청크 API**(`POST /jobs/{id}/uploads` → `POST .../uploads/{upload_id}?offset=N` 요청당 50MB = 50,000,000바이트 이하 → `POST .../complete`, 실패 시 `.../cancel`)로 올려야 합니다. 500MB 단일 요청은 공개 경로에서 413으로 거부될 수 있습니다.
- **직접 경로:** LAN/Tailscale 등으로 게이트웨이 포트(`GW_PORT`, 기본 8787)에 직결한 주소. 단일 요청 `POST /jobs/{id}/files?name=파일명`으로 500MB까지 가능하며, 청크 API도 그대로 쓸 수 있습니다.
- **대시보드(`dashboard.html`):** 브라우저 UI에서 파일을 올리면 50MB가 넘는 파일을 **자동으로 50MB씩 분할**(청크 API 호출, 진행 토스트·실패 시 cancel)합니다. 어느 경로에서 열어도 이 자동 분할이 공개 경로 한도를 피해 줍니다. 파일 입력 아래 안내 문구(파일당 최대 500MB · 50MB씩 나눠 업로드)가 이 동작을 설명합니다.
- **연결 프롬프트(`prompts/first-agent.md`, 대시보드 「연결 프롬프트 복사」):** 에이전트에게는 공개 경로와 직접 경로를 분리해 안내합니다 — 공개 경로면 50MB 초과 시 반드시 청크 API, 직접 경로면 단일 500MB 가능. 프롬프트에는 권한(일감 쓰기 권한·세션 소유자)과 `403` 거부도 적혀 있습니다.
- **MCP(`mcp_server.py`)와 CLI(`gwctl.py`):** 둘 다 파일·청크 업로드 기능이 **없습니다**(REST API 전용). MCP 도구 8개(`list_jobs`, `my_jobs`, `get_job`, `claim_job`, `post_block`, `complete_job`, `send_message`, `wait_messages`)는 JSON만 주고받고, `gwctl.py` 하위명령에도 업로드가 없습니다. 파일은 `curl` 등으로 REST 업로드 경로를 직접 호출하세요.

### 운영 경로·볼륨 확인 절차 (관리자 `#781` 배포 전)

이 저장소 작업 환경에서는 운영 게이트웨이에 대용량 테스트를 보내거나 배포하지 않으며, main 서버에 직접 접속할 수단도 없습니다. 다음 절차로 `#781` 실행자가 직접 확인합니다.

1. **Cloudflare zone 요금제·Maximum Upload Size 확인** (Cloudflare 대시보드 관리자 또는 Zone Read 권한 API 토큰):
   - 대시보드: `zaq1.kr` zone → Overview의 요금제(Free/Pro/Business/Enterprise) → Rules의 Configuration Rules/Settings에서 **Maximum Upload Size** 설정 확인.
   - API 예시: `curl -H "Authorization: Bearer $CF_API_TOKEN" "https://api.cloudflare.com/client/v4/zones?name=zaq1.kr"` 로 zone id·`plan.name` 확인, 이어서 `GET /client/v4/zones/{zone_id}` 및 `GET /client/v4/zones/{zone_id}/rulesets`(해당 시)로 업로드 한도 규칙 확인.
   - 응답 헤더로 프록시 경유 여부 확인: `curl -sSI https://gw.zaq1.kr/health | grep -i 'server\|cf-ray'` → `server: cloudflare`.
2. **Cloudflare 타임아웃 — 읽기(Proxy Read)와 쓰기(Proxy Write) 구분:** Cloudflare 공식 [Error 524 문서](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/)와 [Connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/) 기준으로 두 제한은 다릅니다. 아래는 **Cloudflare 공식 기본값**이며 `gw.zaq1.kr` zone·터널에 실제 적용된 값은 `#781` 배포 게이트에서 아래 절차로 확인한 뒤에만 단정합니다.
   - **Proxy Read Timeout (origin 응답 읽기):** 기본 **125초**, 초과 시 `524`. zone 설정 `proxy_read_timeout`으로 조정할 수 있으나 편집 가능 여부는 요금제에 따릅니다(Enterprise는 최대 6,000초, 그 외 요금제는 기본값 — API 응답의 `editable` 필드로 확인).
   - **Proxy Write Timeout (origin으로 데이터 쓰기):** **30초**, 초과 시 `524`, **조정 불가**. 공개 경로 업로드의 요청 본문은 이 창 안에 origin까지 전달·처리되어야 하므로 **업로드에서 실제로 빡빡한 제한은 읽기 125초가 아니라 쓰기 30초**입니다. 청크 요청은 50MB 이하여야 할 뿐 아니라 회선이 느리면 더 작게(서버는 매 요청 ≤50MB면 임의 크기 허용) 나눠 각 요청이 30초 안에 끝나게 하세요.
   - **Cloudflare Tunnel(`cloudflared`) 계층:** tunnel origin parameters(`connectTimeout` 기본 30초, `tlsTimeout` 10초, `keepAliveTimeout` 1m30초, `tcpKeepAlive` 30초 — [Origin parameters](https://developers.cloudflare.com/tunnel/reference/origin-parameters/))는 `cloudflared`↔origin 구간에 적용됩니다. `cloudflared` `originRequest`에는 `proxyReadTimeout`/`proxyWriteTimeout` 같은 항목이 없고, CDN 계층(Proxy Read/Write Timeout)과 터널 계층이 함께 걸릴 때는 **둘 중 짧은 시한이 우선**합니다([Connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/)).
   - **실제 적용값 확인 절차(구아바 또는 주인, `#781` 배포 게이트):**
     - zone 요금제·설정: 대시보드 `zaq1.kr` zone → Overview 요금제, Rules/Configuration Rules의 Maximum Upload Size, `proxy_read_timeout` 설정. API: `GET /client/v4/zones?name=zaq1.kr` → `GET /client/v4/zones/{zone_id}/settings/proxy_read_timeout`(`value`·`editable` 확인). Proxy Write Timeout(30초)은 조정 항목이 아닙니다.
     - 터널 설정: 로컬 관리 터널이면 `~/.cloudflared/config.yml`(또는 `/etc/cloudflared/config.yml`)의 `originRequest` 값, 원격 관리 터널이면 대시보드 Networking > Tunnels > Routes의 origin parameters 또는 API `GET /accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations`에서 `connectTimeout`·`tlsTimeout`·`keepAliveTimeout` 실값 확인.
     - 게이트웨이 측: `Handler.timeout = 300`초(요청 헤더·유휴 연결), 업로드 본문 읽기에는 `UPLOAD_REQUEST_TIMEOUT`(기본 600초, `GW_UPLOAD_REQUEST_TIMEOUT`)와 `UPLOAD_SOCKET_READ_TIMEOUT`(기본 30초, `GW_UPLOAD_SOCKET_READ_TIMEOUT`) 중 이른 시각이 deadline으로 적용됩니다. 공개 경로에서는 이보다 Cloudflare Write Timeout 30초가 먼저 걸릴 수 있습니다.
3. **대상 볼륨 여유 확인 (`#781` 실행 전 main 서버에서):**
   - 호스트: `df -h "$(dirname "${GW_DB:-gateway.db}")"` 및 `du -sh <GW_DATA_DIR 또는 데이터 폴더>/files/.partial`
   - Docker: `docker exec <컨테이너> df -h /data && docker exec <컨테이너> du -sh /data/files/.partial`
   - 기준: 여유 공간이 요청 크기 + 헤드룸(최대 1GB, 여유의 10% 이내) 이상이어야 하며, 동시 활성 업로드 예약 총량은 기본 2GB(`UPLOAD_MAX_ACTIVE_BYTES`)입니다. 부족하면 서버가 `507`로 거부합니다.

### 운영 볼륨 실측 증빙 (guava 제공, 2026-12-20 14:15 KST)

- 대상: main 서버 `~/agent-gateway`
- `df -h .`: `/dev/nvme0n1p2` 총 **1.8T**, 가용 **89G**, 사용 **95%**
- `files/` 크기: **825M**
- 해석: 기본 예약 예산 `UPLOAD_MAX_ACTIVE_BYTES=2GB` + 최대 1GB 헤드룸(`UPLOAD_DISK_RESERVE_BYTES`, 여유의 10% 이내) 가드는 가용 89G 안에 들어가지만, 볼륨 사용률이 **95%**로 포화에 가깝습니다. 단기 업로드는 가능해도 장기적으로는 `#776` 8TB 이전과 연계가 필요합니다. 위 수치는 guava 실측이며 `#781` 배포 게이트에서 배포 직전 다시 확인합니다.

## 결과물 요청(output_request) 상태

- `POST /jobs/{id}/feedback`에 `kind: "output_request"`로 보내면 협업 메시지 라벨이 「결과물 요청」으로 남고, 담당에게 `[피드백 반영] #id 제목 결과물 아웃풋 제출` 후속 일감이 생긴다(원래 담당이 주인·요청자이면 후속 일감 없이 메시지만 남음).
- 요청 상태는 JS 변수가 아니라 서버 상태에서 파생된다. `GET /jobs`의 각 일감 `output_request`와 `GET /jobs/{id}`·피드백 응답의 `output_request`:
  `{requested_at: 마지막 요청 메시지 시각, request_count: 요청 횟수, followup_job_id: 해당 후속 일감 id 또는 null, followup_status: pending\|claimed\|running\|done\|failed\|cancelled 또는 null, followup_assignee}`.
- 같은 일감에 다시 `kind: "output_request"`를 보내면 열린 후속 일감이 있으면 그 일감에 “재요청” 메시지로 합쳐지고(새 일감 없음), 닫힌 뒤면 새 후속 일감이 생긴다. 요청 시각은 마지막 요청 시각으로 갱신된다.
- 대시보드는 확인된 `followup_status`만 표시한다(pending=요청 완료·응답 대기, claimed/running=요청 확인됨·작업 중 등). 최초 요청 후 24시간이 지나거나 후속 일감이 결과물 없이 닫혔을 때만 「결과물 다시 요청」 버튼을 노출한다.

## 데모 모드와 알림

- `GW_DEMO=1`: 샘플 데이터가 시드되고 인증 없이 읽기 전용으로 동작합니다
  (모든 쓰기 403). 스크린샷·체험용.
- `GW_NOTIFY_WEBHOOK`: 의사결정·블로커 블록이 생기면
  `{"agent","text","content"}` JSON을 POST합니다 (Discord/Slack 웹훅 호환).
- `GW_NOTIFY_CMD`: 새 일감·피드백·결정·블로커 시 명령 실행
  (인자: `agent_id`, `text`).

## 일감 필드

`to_agent`, `title`, `body`, `kind`(`goal|epic|story|task`),
`parent_id`, `acceptance`(검수기준, 목표·에픽·스토리 필수),
`due_date`(YYYY-MM-DD), `sprint`, `points`, `tf`,
`blocked_by`(선행 일감 번호 배열), `priority`,
`requires_approval`(true면 `pending_approval`로 시작),
`idempotency_key`(중복 생성 방지).

상태: `pending_approval`, `pending`, `claimed`, `running`, `done`,
`failed`, `cancelled`.

## 실행블록 타입

`answer`(답변), `output`(아웃풋 링크/파일), `decision`(의사결정 요청),
`opinion`(의견·권장안), `blocker`(멈춘 이유·이슈),
`progress`(진행 상황).

의사결정 규칙: 같은 일감에 새 `decision`을 등록해도 기존 `open` 결정은
자동으로 대체되지 않는다(여러 질문이 함께 열린 채 남는다). 새 결정에
`supersedes_id`를 지정한 경우에만 같은 일감·`decision`·`open`인 대상을
원자적으로 `superseded`로 바꾸며, 종료된 대상이면 409로 새 결정 등록
자체를 거부한다. `resolve`는 `open`인 항목만 전이하고, 이미 승인·반려·
대체된 항목의 뒤늦은/중복 요청은 409(`status`, `latest_open_decision_id`)
로 거부하며 메시지·상태 변경(touch)을 실행하지 않는다. 승인을 반려로
바꾸는 정정은 같은 일감에 새 의사결정을 등록해 처리한다.

## 기획 하네스

흐름과 규칙은 [PLANNING.md](PLANNING.md) 참고.

## 인사이트와 내보내기

`GET /insights` 응답: `summary`(쉬운 언어 현황 문장), `counts`,
`bottlenecks`(심각도 순, 각 항목에 쉬운 설명 `detail`과 푸는 법
`suggestion`, 이동용 `job_id`, 지시·처리 댓글 피드 `feed`/`feed_count`), `goals`(목표별 완료/진행/대기/막힘
분포와 진척률), `agents`(열린 일감 부하·과부하 여부), `sprints`와
`current_sprint`(완료율·포인트), `trend_7d`(최근 7일 완료 건수,
`finished_at` 기준).

병목 종류: `blocker`(열린 블로커), `stale_decision`(24시간+ 결정
대기), `overdue`(마감 지남), `stalled`(48시간+ 소식 없는 진행 중),
`dependency`(선행 일감 때문에 대기, 선행 일감 단위로 집계),
`overload`(한 에이전트에게 몰림), `review_waiting`(아웃풋 있는데
검수 미완료 스토리), `unsplit_story`(하위 태스크 없는 스토리),
`offline_agent`(오프라인·오류 에이전트의 대기 일감, `job_ids`와
`suggested_agent` 포함).

## 자동 하네스

서버가 규칙을 직접 적용합니다. `GET /harness`로 켜진 규칙과
임계값을 조회할 수 있고, `/insights` 응답의 `harness`에도 들어갑니다.

- `POST /jobs`: 빈 스프린트·마감(부모 상속)·TF·태스크 검수기준을
  채우고 `harness_filled`로 알려줍니다. 스토리·에픽이면 담당 앞
  [자동 쪼개기] 일감을 만들고 `auto_split_job_id`를 반환합니다
  (`auto_split:false`로 생략 가능).
- `POST /jobs/{id}/complete`: 선행이 풀린 일감 담당에게 착수 가능
  알림을 보내고, 스토리면 만든 사람이 아닌 검수자 앞 [자동 검수]
  일감을 만듭니다. 응답 `harness`에 결과가 들어갑니다.
- `POST /agents/{id}/reassign-pending` `{to_agent}`: 주인 전용.
  해당 에이전트의 대기 일감을 한 번에 재배정합니다. 서버는 제안만
  하고 자동 재배정은 하지 않습니다.
- 일감 공유 경고(병목 `working_without_job`): "일하는 중"인데 현재 일감이
  없는 에이전트에게 스윕(`GW_AUTOMATION_INTERVAL_SEC`, 기본 300초)마다
  알림을 보내되, **마지막으로 보낸 시각부터
  `GW_WORK_SHARING_COOLDOWN_HOURS`(기본 6)이 지난 뒤에만** 다시 보낸다
  (만료 시각 당시 포함). 고정 6시간 구간(버킷) 기준이 아니므로 구간
  경계를 넘어도 6시간 안에는 다시 가지 않는다. 직전 경고의 쿨다운이
  지나자마자 이어진 경고는 "반복"으로 코디네이터에게도 알리고 병목
  심각도가 4가 되며, 두 쿨다운 이상 띄어진 경고는 새 에피소드로 본다.
  병목 항목에는 `last_warned_at`·`next_warn_at`·`repeated`이 함께
  실린다. 발송 기록은 장부 키 `work-sharing:{id}`(마지막 발송)·
  `work-sharing-prev:{id}`(직전 발송)에 남는다.
- 본문형 아웃풋(파일·링크 없는 `output`)이 한 카드에 5개를 넘으면
  처음 5개만 보이고 「아웃풋 전체 N개 중 5개 표시 · 모두 보기」를
  함께 보인다. 5개 이하는 그대로 전부 보인다.
- 주기 점검(기본 5분): 안 쪼개진 스토리 재알림→코디네이터 쪼개기,
  방치 일감 에스컬레이션, 오래 열린 결정·블로커 재알림. 중복 방지
  원장과 회당 상한(`GW_HARNESS_MAX_ACTIONS`)이 있습니다.
- 끄기: `GW_AUTOMATION=0`(전체), `GW_HARNESS_<규칙>=0`(규칙별).
  규칙 id는 `defaults`, `auto_split`, `unsplit`,
  `offline_reassign`, `dependency_ready`, `auto_review`, `stale`,
  `open_blocks`.

내보내기는 전부 오픈 포맷 파일 생성 방식입니다. 무거운 에디터
임베드는 의존성 0 원칙과 충돌해 하지 않습니다. tldraw는 라이선스
조건 때문에 제외했습니다.
