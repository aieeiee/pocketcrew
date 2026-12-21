"""Login first-screen copy for #951 (parent #940, spec #950 output #3348 §2).

Pins the exact user-visible strings of the pre-login card so the wording
approved by #950 cannot drift while #952/#970 (state separation / path table)
and #404 (post-login coachmark first step) reuse the same sentences:

- one-line service intro at the top of the login card;
- easy term: no more '주인 기기' / '주인 승인' on the login screen; primary
  button is "📱 연결 코드 받기";
- approval-place guidance and the #970 limited auto-login condition (no
  unconditional '사설망 안에서는 자동 로그인' claim);
- separate next steps for a first installer (no signed-in device yet) and a
  participant who received a code from someone else;
- the existing alt path in pairBoxHtml (open the dashboard on the server via
  the Tailscale address) stays as the only fallback — no signup/invite/contact
  links are invented and no VPN-install instructions are added.
"""
import html
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD = ROOT / "dashboard.html"

INTRO = ("PocketCrew — 내 AI 팀원의 할 일과 결정을 한곳에서 보는 공간이에요.")
TAILNET = ("자동 로그인이 설정된 환경에서만 서버의 승인 화면을 이용할 수 있어요. "
           "그 화면이 열리지 않으면 서버 관리자에게 승인 가능한 기기/접속 경로를 확인해 주세요.")
APPROVE = ("코드는 이미 로그인된 내 기기나, 자동 로그인이 설정된 환경에서 연 승인 화면의 "
           "'내 결정 대기' 맨 위 승인 카드에서 승인해요.")
FIRST_INSTALLER = ("처음 설치하셨다면, 자동 로그인이 설정된 환경에서 연 승인 화면이 있어야 "
                   "이 기기의 코드를 승인할 수 있어요. 그런 화면이 없으면 서버 관리자에게 "
                   "승인 가능한 기기나 접속 경로를 확인해 주세요.")
PARTICIPANT = ("코드를 전달받으셨다면, 코드를 준 사람에게 승인 카드에서 승인해 달라고 하세요. "
               "승인되는 순간 이 화면이 자동으로 바뀌어요. 이 창은 닫지 마세요.")


def _text(fragment):
    """Rendered text of an HTML/JS template fragment (tags stripped)."""
    inline = r"<\/?(?:b|i|strong|em|span|code|a|small)\b[^>]*>"
    cleaned = re.sub(inline, "", fragment)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", cleaned))).strip()


def _render_auth_src(text):
    start = text.index("function renderAuth(){")
    end = text.index("let pairTimer=null;", start)
    return text[start:end]


def _pair_box_src(text):
    start = text.index("function pairBoxHtml(")
    end = text.index("async function pollPairing(", start)
    return text[start:end]


class LoginCardCopyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = DASHBOARD.read_text(encoding="utf-8")
        cls.render_auth = _render_auth_src(cls.src)
        cls.pair_box = _pair_box_src(cls.src)
        # The overlay card template (shown to a logged-out browser).
        start = cls.render_auth.index('overlay.innerHTML=`<div class="login-card">')
        end = cls.render_auth.index("${authHtml}</div>`;", start) + len("${authHtml}</div>`;")
        cls.overlay = cls.render_auth[start:end]
        # The logged-out branch of authHtml (sits inside the overlay card).
        b_start = cls.render_auth.index(': `<div class="sub" style="margin-bottom:7px')
        b_end = cls.render_auth.index("const showLogin=", b_start)
        cls.logged_out = cls.render_auth[b_start:b_end]

    def test_service_intro_one_line_at_top_of_login_card(self):
        txt = _text(self.overlay)
        self.assertIn(INTRO, txt)
        # Card top: after the title, before the connection status line.
        self.assertLess(txt.index("PocketCrew 로그인"), txt.index(INTRO))
        # #952: status line is state-keyed (AUTH_STATUS_TEXT); intro precedes it.
        self.assertLess(self.overlay.index(INTRO), self.overlay.index("data-auth-state"))
        self.assertEqual(txt.count(INTRO), 1)

    def test_easy_term_and_primary_button(self):
        txt = _text(self.logged_out)
        self.assertNotIn("주인 기기", self.render_auth)
        self.assertNotIn("주인 기기", self.overlay)
        self.assertNotIn("주인 기기 연결 코드 받기", self.src)
        self.assertIn("📱 연결 코드 받기", txt)
        self.assertIn("<b>이미 로그인된 내 기기</b>", self.logged_out)

    def test_approval_place_and_limited_auto_login_guidance_exact(self):
        txt = _text(self.logged_out)
        self.assertIn(TAILNET, txt)
        self.assertIn(APPROVE, txt)
        # #970: no unconditional auto-login guarantee on the login screen.
        self.assertNotIn("사설망(Tailscale) 안에서는 자동으로 로그인", self.src)
        self.assertNotIn("자동으로 로그인된", self.logged_out)
        self.assertNotIn("자동으로 로그인되니", self.pair_box)
        # Reachability guidance must not push VPN installs or workarounds.
        self.assertNotIn("VPN", self.src)
        self.assertNotIn("우회", self.logged_out)
        # #970 item 2: '주인 승인' also uses the easy term.
        self.assertNotIn("주인 승인", self.render_auth)

    def test_first_installer_and_participant_next_steps_are_separate(self):
        txt = _text(self.logged_out)
        self.assertIn(FIRST_INSTALLER, txt)
        self.assertIn(PARTICIPANT, txt)
        self.assertEqual(txt.count(FIRST_INSTALLER), 1)
        self.assertEqual(txt.count(PARTICIPANT), 1)
        # Both next steps sit after the primary button, in their own block,
        # each starting with its own audience marker.
        self.assertLess(txt.index("📱 연결 코드 받기"), txt.index(FIRST_INSTALLER))
        self.assertLess(txt.index(FIRST_INSTALLER), txt.index(PARTICIPANT))
        self.assertIn('<div class="login-next">', self.logged_out)
        self.assertIn("<b>처음 설치하셨다면,</b>", self.logged_out)
        self.assertIn("<b>코드를 전달받으셨다면,</b>", self.logged_out)

    def test_fallback_stays_the_existing_server_terminal_step(self):
        txt = _text(self.pair_box)
        self.assertIn("로그인된 기기가 없으면", txt)
        self.assertIn("서버 터미널", txt)
        self.assertIn("사설망(Tailscale) 주소로 연 대시보드의 같은 승인 카드", txt)
        self.assertIn("자동 로그인이 설정된 환경에서만 승인 화면이 열려요", txt)
        self.assertIn("승인 가능한 기기/접속 경로를 확인해 주세요", txt)
        self.assertIn("승인되는 순간 이 화면이 자동으로 로그인으로 바뀌어요", txt)
        # No invented signup / invite / contact links in the login card copy.
        for word in ("가입", "초대", "문의", "href=\"http"):
            self.assertNotIn(word, self.logged_out)
            self.assertNotIn(word, self.overlay)
            self.assertNotIn(word, self.pair_box)


if __name__ == "__main__":
    unittest.main()
