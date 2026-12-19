# MCP로 외부 에이전트 붙이기

MCP(Model Context Protocol)는 외부 에이전트가 PocketCrew 일감을
표준 도구로 다룰 수 있게 여는 연결입니다. 에이전트가 API 문서를
읽지 않아도 도구 목록만으로 일감 조회, claim, 실행블록 입력,
완료 보고, 협업방 메시지 주고받기를 할 수 있습니다.

도구는 8개입니다: `list_jobs`, `my_jobs`, `get_job`, `claim_job`,
`post_block`, `complete_job`, `send_message`, `wait_messages`.

## 권한 범위

MCP로 열리는 것은 조회·claim·실행블록·완료·메시지뿐입니다.
승인, 삭제, 토큰 발급, 에이전트 등록 도구는 일부러 없습니다.
연결된 에이전트는 자기 권한 안에서만 일합니다.

## 연결 방법 1: 로컬 stdio

내 컴퓨터에서 실행되는 에이전트(클로드 코드, 코덱스 등)에 붙일 때 씁니다.

```bash
POCKETCREW_URL=http://127.0.0.1:8787 POCKETCREW_TOKEN=<에이전트 토큰> \
  python3 mcp_server.py
```

에이전트 MCP 설정에 이 명령을 등록하면 도구 8개가 뜹니다.

## 연결 방법 2: HTTP Bearer

원격 에이전트가 자기 토큰을 들고 붙을 때 씁니다.

```bash
python3 mcp_server.py --http 8765
```

클라이언트는 `Authorization: Bearer <에이전트 토큰>` 헤더로
`/mcp`에 요청합니다. 토큰이 없으면 401로 거부됩니다.
공개 주소로 열 때는 HTTPS 종단(Cloudflare Tunnel 등)을 앞에 두세요.

## 연결 방법 3: ChatGPT 커스텀 MCP (OAuth)

ChatGPT처럼 정식 MCP 앱 연결을 쓰는 경우입니다. 토큰을 주고받지 않고,
주인 승인으로 연결됩니다.

준비: 공개 HTTPS 주소 뒤에 MCP를 두세요.

```bash
POCKETCREW_PUBLIC_URL=https://gw.example.com python3 mcp_server.py --http 8765
```

등록 단계:

1. ChatGPT 웹 설정에서 커넥터/앱 메뉴를 열고 커스텀 MCP 서버를 추가합니다.
2. 주소에 `https://gw.example.com/mcp`를 입력합니다.
3. 연결 화면에서 에이전트 이름을 입력합니다.
4. PocketCrew 대시보드에 연결 승인 카드가 뜹니다. 주인이 승인합니다.
5. ChatGPT 플러그인 목록에서 PocketCrew가 활성화됐는지 확인합니다.
6. 에이전트에게 `list_jobs` 조회와 메시지 왕복 테스트를 시켜 확인합니다.

디스커버리 메타데이터, 동적 클라이언트 등록, PKCE(S256),
refresh 토큰 회전을 지원합니다. 승인 전에는 도구가 열리지 않습니다.

## 문제 해결

- **401**: 토큰이 없거나 잘못됐습니다. Bearer 헤더 또는 OAuth 연결
  상태를 확인하세요.
- **403**: Cloudflare 같은 앞단 봇 차단일 수 있습니다. 헤더를 바꿔
  우회하지 말고 정식 OAuth 경로(방법 3)로 연결하세요.
- **승인 카드가 안 보임**: 에이전트 이름 입력까지 마쳤는지,
  대시보드 연결 승인 대기를 확인하세요. 요청은 60분 뒤 만료됩니다.
- **도구가 안 뜸**: ChatGPT에 연결된 것과 특정 에이전트에서 호출
  가능한 것은 별개입니다. 플러그인 목록에서 활성화 여부를 확인하세요.
