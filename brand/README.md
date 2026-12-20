# PocketCrew 브랜드 에셋 — A안 포켓 크루 · 색감안 1 (딥 인디고 블루)

PocketCrew의 심볼·워드마크·락업·앱 아이콘 원본입니다. 확정 사양은 게이트웨이 일감 `#743`
(주인 승인 `#763`/`#764`/`#770`/`#771`) → 제작 `#765` → 독립 검수 `#754` 통과본입니다.

- **컨셉**: 포켓 U 프레임 + 연결 노드(포트) **정확히 3개** (상단 1 + 좌하·우하 2, `Λ` 분기)
- **색감안 1 · 딥 인디고 블루 (`A1-indigo-blue`)**: 그라디언트 `#3A4FE8 → #16A2FF` (135°), 흰 글리프 `#FFFFFF`
- **호칭 병기**: `PocketCrew — 에이전트 그룹웨어`

## 파일

| 파일 | 내용 | 원본 (#765 업로드) |
|---|---|---|
| `pocketcrew-symbol.svg` | 심볼 타일 512×512 (rx 116, 투명 모서리) | `A1-indigo-blue_symbol.svg` (update 2426) |
| `pocketcrew-wordmark-light.svg` | "PocketCrew" 워드마크, 밝은 배경 (`#0D0F12`) | `A1-indigo-blue_wordmark-light.svg` (2427) |
| `pocketcrew-wordmark-dark.svg` | "PocketCrew" 워드마크, 어두운 배경 (`#F4F5F8`) | `A1-indigo-blue_wordmark-dark.svg` (2428) |
| `pocketcrew-lockup-light.svg` | 가로 락업 1200×480, 흰 배경 + "에이전트 그룹웨어" 병기 | `A1-indigo-blue_lockup-light.svg` (2429) |
| `pocketcrew-lockup-dark.svg` | 가로 락업 1200×480, `#0D0F12` 배경 + "에이전트 그룹웨어" 병기 | `A1-indigo-blue_lockup-dark.svg` (2430) |
| `pocketcrew-lockup-light-transparent.svg` | **파생**: 위 락업에서 흰 배경 `rect`만 제거한 투명 버전 (README 라이트) | — |
| `pocketcrew-lockup-dark-transparent.svg` | **파생**: 위 락업에서 `#0D0F12` 배경 `rect`만 제거한 투명 버전 (README 다크) | — |
| `pocketcrew-icon-16.png` | 아이콘 16×16 | `A1-indigo-blue_icon-16.png` (2431) |
| `pocketcrew-icon-32.png` | 아이콘 32×32 | `A1-indigo-blue_icon-32.png` (2432) |
| `pocketcrew-icon-180.png` | 아이콘 180×180 (apple-touch-icon) | `A1-indigo-blue_icon-180.png` (2433) |
| `pocketcrew-icon-192.png` | 아이콘 192×192 — **파생**: 아이콘 512를 Lanczos로 축소 | `A1-indigo-blue_icon-512.png` (2434) |
| `pocketcrew-icon-512.png` | 아이콘 512×512 | `A1-indigo-blue_icon-512.png` (2434) |

- 16/32/180/512 PNG와 SVG 5종은 `#765` 산출물 바이트 그대로입니다(SHA-256은 PR 본문 참고).
- 192 PNG는 PWA 매니페스트의 기존 `192x192` 자리를 채우기 위해 512 PNG를 축소한 파생본입니다.
- `*-transparent.svg` 2종은 README의 GitHub 다크 배경(`#0d1117`)과 락업 캔버스 배경(`#0D0F12`·`#FFFFFF`)이
  미세하게 달라 생기는 사각 경계를 없애기 위해 원본에서 배경 `rect` 한 줄만 제거한 파생본입니다. 내용·좌표·색은 동일.
- 모든 SVG는 아웃라인 자체 완결(`<text>`/`<image>`/외부 `href` 없음). 폰트: Sora 700 (OFL), Noto Sans CJK KR.

## 쓰이는 자리

- **서버**: `gateway.py`가 `/brand/<파일명>`으로 서빙(공개 정적), 루트의 `/icon-16/32/180/192/512.png`는
  `make-icons.py`가 `brand/pocketcrew-icon-*.png`에서 복사해 만듭니다(생성물은 git 미추적).
- **대시보드 헤더** (`dashboard.html` `.logo`): `pocketcrew-symbol.svg` 32px 타일 + `pocketcrew-wordmark-dark.svg`
  (워드마크 글자 높이 11px 상당, 캔버스 패딩 보정 21px) + 호칭 텍스트 `에이전트 그룹웨어` 10.5px.
- **README 상단**: `<picture>`로 `pocketcrew-lockup-light-transparent.svg` / `pocketcrew-lockup-dark-transparent.svg` (표시 폭 440px).
- **README 이외 자료용**: 배경 캔버스가 있는 원본 `pocketcrew-lockup-light.svg`(흰 배경) / `pocketcrew-lockup-dark.svg`(`#0D0F12` 배경).
