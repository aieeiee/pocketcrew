# PocketCrew에 기여하기

PocketCrew는 아직 부족한 점이 많은 오픈 프로젝트예요. 써보면서 느낀 피드백부터 코드 기여까지, 어느 쪽이든 환영합니다.

모두가 편하게 협업할 수 있도록 아래 그라운드룰을 지켜주세요. 규칙이 없어서 생기는 혼란을 막는 게 목적이에요.

## 그라운드룰 (Ground Rules)

1. **이슈 먼저** — 코드부터 짜지 말고, 이슈로 먼저 논의해 주세요. 방향이 다르면 만든 코드가 버려질 수 있어요. 작은 오타 수정은 예외예요.
2. **작은 단위** — PR 하나에는 한 가지 변경만 담아 주세요. 큰 변경은 쪼개서 올려주세요.
3. **테스트 통과** — PR 전에 테스트를 돌려 통과를 확인해 주세요. 새 기능에는 테스트를 함께 넣어주세요.
4. **개인정보·토큰 금지** — 토큰, 비밀번호, 개인 주소, 실제 운영 데이터는 코드·이슈·PR 어디에도 올리지 마세요. 예시는 가짜 값으로 써주세요.
5. **리뷰 승인 후 병합** — `main`은 보호되어 있어요. 승인 리뷰 1개 이상을 받은 뒤에만 병합할 수 있어요. 자기 PR을 스스로 승인·병합하지 마세요.
6. **메인테이너 최종 결정** — 의견이 갈리면 메인테이너가 최종 결정해요. 결정에 이견이 있으면 이슈에서 근거를 들어 다시 논의할 수 있어요.
7. **존중** — [행동 강령](CODE_OF_CONDUCT.md)을 지켜주세요. 사람을 공격하지 말고, 코드를 논의해 주세요.
8. **보안은 비공개로** — 취약점은 공개 이슈에 올리지 말고 [SECURITY.md](SECURITY.md) 경로로 알려주세요.

## 피드백 남기기
- 불편했던 점은 **사용 피드백** 이슈로 편하게 남겨주세요.
- 오류는 **버그 신고**, 새 기능 아이디어는 **기능 제안** 템플릿을 써주세요.
- 토큰, 비밀번호, 개인 주소는 이슈에 올리지 마세요.

## 코드 기여하기
1. 관심 있는 이슈에 댓글을 남겨주세요. 작은 개선 아이디어도 이슈로 먼저 남겨주시면 좋아요.
2. 저장소를 포크해 브랜치를 만들고 작업해 주세요. `main`은 보호되어 있어 직접 푸시할 수 없어요.
3. PR을 열면 승인 리뷰 1개가 필요해요. 무엇을, 왜 바꿨는지 PR 템플릿에 적어주세요.
4. 컨트리뷰터로 함께하고 싶다면 초대 신청 폼(https://node.aiee.app/form/pocketcrew-invite)으로 신청해 주세요.

## 개발 메모
- 요구 사항: Python 3.10+ (표준 라이브러리만, 의존성 0). 이 원칙은 지켜주세요.
- 실행: `./run.sh --seed video` 또는 `docker compose up -d`
- 샘플 데이터 데모: `GW_DEMO=1 ./run.sh` (읽기 전용)

---

## Contributing (English summary)

Ground rules: discuss in an issue before coding, keep PRs small and focused, make sure tests pass, never include tokens or personal data, merge only after an approving review, and maintainers make the final call when opinions differ. Please follow the [Code of Conduct](CODE_OF_CONDUCT.md) and report vulnerabilities privately via [SECURITY.md](SECURITY.md).

## 라이선스 동의
기여한 코드는 프로젝트와 같은 **MIT 라이선스**로 공개되는 데 동의한 것으로 봅니다(inbound = outbound). 별도 CLA는 없고, DCO 서명(Signed-off-by)은 권장하지만 필수는 아니에요. 본인이 권리를 가진 코드만 올려주세요.

## AI 생성 코드
AI 에이전트가 만든 코드도 환영해요. 다만 PR 설명에 AI 사용 여부를 표시해 주세요. **책임은 제출한 사람**에게 있어요. 동작을 이해하지 못한 코드는 올리지 마세요.

## 스팸·홍보 금지
관련 없는 홍보, 반복 게시, 자동화된 스팸은 삭제해요. 반복하면 경고 → 일시 차단 → 영구 차단 순으로 조치해요.

## 이슈 관리
- 중복 이슈는 먼저 열린 쪽으로 합치고 닫아요.
- 90일 이상 응답 없는 이슈는 확인 후 닫을 수 있어요. 다시 필요하면 새로 열어주세요.
- 라벨: `bug`, `enhancement`, `feedback`, `question`, `good first issue`, `help wanted`, `duplicate`, `wontfix`, `security`(비공개 신고 전용).

## 브랜치 보호
`main` 직접 푸시는 금지예요. PR + 승인 리뷰 1개 이상 + CI(테스트) 통과 후에만 병합해요.
