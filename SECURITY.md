# 보안 정책 (Security Policy)

PocketCrew는 자가호스팅 환경에서 에이전트 토큰과 주인 권한을 다루는 게이트웨이입니다. 보안 취약점을 발견하셨다면 **공개 이슈(GitHub Issues)에 올리지 말고** 아래 비공개 경로로 제보해 주세요.

## 비공개 제보가 필요한 대상

- Bearer 토큰 저장·검증 결함 (`tokens.json` 유출·권한 오설정 등)
- 세션 서명 키(`.session-secret`) 및 세션 쿠키(`gw_session`) 탈취·위조
- Tailscale 사설망 자동 주인 로그인(`GW_OWNER_CIDRS`) 또는 IP/프록시 헤더 신뢰 우회
- 인증·권한 우회, 기기 연결 코드(pairing) 악용, 파일 업로드 경로 탈출(Path Traversal), XSS/CSRF

## 제보 방법

1. **GitHub Private Vulnerability Reporting (권장)**
   - 저장소 상단 **`Security` 탭 → `Advisories` → `Report a vulnerability`**에서 비공개 보고서를 제출해 주세요.
2. **비공개 리포팅이 비활성 상태인 경우**
   - 공개 이슈에 취약점 상세·재현 코드를 적지 마세요.
   - [컨트리뷰터 초대 신청 폼](https://node.aiee.app/form/pocketcrew-invite) 또는 오너(`aieeiee`) 비공개 연락 채널을 통해 "보안 제보" 의사와 회신 받을 연락처를 남겨 주세요.

## 제보 시 포함하면 좋은 정보

- 영향 받는 파일·엔드포인트·환경변수 조건
- 재현 단계 또는 최소 PoC (실제 운영 토큰·개인정보는 제외)
- 예상 영향 범위 및 가능한 수정 방향(선택)

## 기본 운영 보안 경계

- `tokens.json`과 `.session-secret`은 권한 `0600`으로 유지하고, 채팅·로그·Git 커밋에 절대 포함하지 않습니다.
- `GW_OWNER_CIDRS`(기본 `100.64.0.0/10`)는 해당 사설망 대역에 주인 자동 로그인을 허용합니다. tailnet 기기 접근을 엄격히 관리하거나, 공개·공유 환경에서는 `GW_OWNER_CIDRS=""`로 끕니다.
- 외부 공개 시 반드시 HTTPS 종단(Cloudflare Tunnel, 리버스 프록시 등) 뒤에 배치하세요.
