"""Login status separation + connection-path table for #952 (spec #950 §2).

Pins that the pre-login card shows exactly one status line per state and
never calls an unconfirmed state "expired":

- unconnected (default) / expired (only when a token/session existed) /
  unknown (network error, with a retry button) / logged out;
- code-expired and rejected copy with their next-action buttons;
- the 4-row connection-path table (only paths confirmed supported in
  production; no OAuth row).
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "dashboard.html").read_text(encoding="utf-8")

UNCONNECTED = ("아직 이 기기는 연결되지 않았어요. 아래에서 연결 코드를 받고 "
               "승인하면 자동으로 로그인돼요.")
EXPIRED = ("로그인이 만료됐어요. 연결 코드를 다시 받아 승인하면 "
           "하던 일을 이어서 할 수 있어요.")
UNKNOWN = ("로그인 상태를 확인하지 못했어요. 인터넷·사설망 연결을 확인하고 "
           "다시 시도해 주세요.")
CODE_EXPIRED = "코드가 만료됐어요(60분). 새 코드를 받아 주세요."
REJECTED = ("연결이 반려됐어요. 승인하는 분과 코드를 다시 확인하고 "
            "다시 요청해 주세요.")


class LoginStatusCopyTest(unittest.TestCase):
    def test_one_status_text_per_state(self):
        for text in (UNCONNECTED, EXPIRED, UNKNOWN):
            self.assertEqual(SRC.count(text), 1, text)
        # The old always-on expired banner is gone.
        self.assertNotIn("세션이 만료됐어요", SRC)
        self.assertNotIn("authNotice?", SRC)
        # Overlay renders the single status line keyed by authState.
        self.assertIn('data-auth-state="${esc(authState)}"', SRC)
        self.assertIn("AUTH_STATUS_TEXT[authState]", SRC)

    def test_expired_only_when_auth_existed(self):
        self.assertIn("const hadAuth=!!token||sessionOwner;", SRC)
        self.assertIn('authState=hadAuth?"expired":""', SRC)

    def test_unknown_is_network_error_not_expired(self):
        self.assertIn('if(!token&&!sessionOwner&&!autoOwner)authState="unknown";',
                      SRC)
        self.assertIn('authState==="unknown"', SRC)
        self.assertIn('onclick="refresh()">다시 시도</button>', SRC)

    def test_code_expired_and_rejected_copy(self):
        self.assertIn(CODE_EXPIRED, SRC)
        self.assertIn("새 코드 받기", SRC)
        self.assertIn(REJECTED, SRC)
        self.assertIn("다시 요청하기", SRC)

    def test_connection_path_table_four_supported_paths(self):
        start = SRC.index('<table class="login-paths">')
        table = SRC[start:SRC.index("</table>", start)]
        for row in ("사람이 쓰는 기기", "연결 코드",
                    "AI 팀원(에이전트) 연결", "이름으로 연결 요청",
                    "이미 토큰을 받았음", "고급 옵션에서 토큰 입력",
                    "사설망 안", "자동 로그인(할 일 없음)"):
            self.assertIn(row, table)
        self.assertEqual(table.count("<tr>"), 4)
        self.assertNotIn("OAuth", table)


if __name__ == "__main__":
    unittest.main()
