"""Login status separation + connection-path table for #952/#970 (spec #950 §2).

Pins that the pre-login card shows exactly one status line per state and
never calls an unconfirmed state "expired":

- unconnected (default) / expired (only when a token/session existed) /
  unknown (network error, with a retry button) / logged out;
- code-expired and rejected copy live in the same single status slot and
  clear the code box instead of sitting beside the unconnected line (#970);
- an expired session is not overwritten as unconnected by concurrent 401s
  or by the next refresh (#970);
- a confirmed 401 after a network error resets the unknown state (#970);
- the 4-row connection-path table (only paths confirmed supported in
  production; no OAuth row) and its auto-login precondition (#970).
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
        for text in (UNCONNECTED, EXPIRED, UNKNOWN, CODE_EXPIRED, REJECTED):
            self.assertEqual(SRC.count(text), 1, text)
        # The old always-on expired banner is gone.
        self.assertNotIn("세션이 만료됐어요", SRC)
        self.assertNotIn("authNotice?", SRC)
        # Overlay renders the single status slot keyed by authState.
        self.assertIn('id="auth-status"', SRC)
        self.assertIn('data-auth-state="${esc(authState)}"', SRC)
        self.assertIn("${authStatusHtml()}", SRC)
        self.assertIn("function setAuthState(state,retryWho){", SRC)
        self.assertIn('const AUTH_TERMINAL_STATES=["rejected","code_expired"];', SRC)

    def test_pair_terminal_state_uses_the_same_single_slot(self):
        # #970: rejected / code-expired render in #auth-status and clear the box,
        # instead of leaving the unconnected line above a second status line.
        self.assertIn('box.innerHTML="";setAuthState("code_expired",who);', SRC)
        self.assertIn('box.innerHTML="";setAuthState("rejected",who);', SRC)
        self.assertIn('if(s==="rejected")html+=` <button class="btn small" '
                      'onclick="${pairRetryWho}">다시 요청하기</button>`;', SRC)
        self.assertIn('if(s==="code_expired")html+=` <button class="btn small" '
                      'onclick="${pairRetryWho}">새 코드 받기</button>`;', SRC)
        self.assertNotIn("코드가 만료됐어요(60분). 새 코드를 받아 주세요.<br>", SRC)
        self.assertNotIn('연결이 반려됐어요. 승인하는 분과 코드를 다시 확인하고 다시 요청해 주세요.<br>', SRC)

    def test_expired_only_when_auth_existed_and_not_overwritten(self):
        # #970: auth presence is captured when the request is sent, so a late
        # 401 from a concurrent request cannot turn expired into unconnected.
        api = SRC[SRC.index("async function api("):SRC.index("let myId=\"\";")]
        self.assertLess(api.index("const hadAuth=!!token||sessionOwner;"),
                        api.index("const r = await fetch(path,"))
        self.assertIn('if(hadAuth)authState="expired";', api)
        self.assertIn('localStorage.setItem("gw_had_session","1")', api)
        # Token-present 401 in the probe also becomes the expired state.
        self.assertIn('else if(r.status===401){', SRC)
        self.assertIn('if(!keepPairState)authState="expired";', SRC)

    def test_unknown_is_network_error_not_expired(self):
        self.assertIn('if(!token&&!sessionOwner&&!autoOwner&&!keepPairState)authState="unknown";',
                      SRC)
        self.assertIn('authState==="unknown"', SRC)
        self.assertIn('onclick="refresh()">다시 시도</button>', SRC)

    def test_confirmed_401_after_unknown_resets_to_single_state(self):
        # #970: a 401 is a completed connection check — clear unknown and pick
        # unconnected (no session history) or expired (had session/token).
        self.assertIn("}else if(probe.status===401){", SRC)
        self.assertIn('if(!keepPairState)authState=localStorage.getItem("gw_had_session")==="1"?"expired":"";', SRC)
        # Successful probe / token probe also clears unknown/expired.
        self.assertIn('if(authState==="unknown"||authState==="expired")authState="";', SRC)

    def test_connection_path_table_four_supported_paths(self):
        start = SRC.index('<table class="login-paths">')
        table = SRC[start:SRC.index("</table>", start)]
        for row in ("사람이 쓰는 기기", "연결 코드",
                    "AI 팀원(에이전트) 연결", "이름으로 연결 요청",
                    "이미 토큰을 받았음", "고급 옵션에서 토큰 입력",
                    "사설망 안", "자동 로그인이 설정된 환경에서만"):
            self.assertIn(row, table)
        self.assertEqual(table.count("<tr>"), 4)
        self.assertNotIn("OAuth", table)
        # #970: the auto branch states the auto-login configuration premise.
        self.assertNotIn("자동 로그인(할 일 없음)", table)
        self.assertIn("자동 로그인(자동 로그인이 설정된 환경에서만 · 할 일 없음)", table)


if __name__ == "__main__":
    unittest.main()
