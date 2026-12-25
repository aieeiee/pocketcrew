"""Thread digest (#896) and filtered message search tests.

Covers the deterministic decision/todo/blocker classifier, dedupe and
chronological ordering, empty and large threads, the /rooms/{id}/digest and
/chat/search HTTP routes, filters, pagination, visibility boundaries, XSS-safe
storage (escaping is the client's job) and the around= jump window.
"""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import chatdigest
import chatrooms
import gateway

TOKENS = {
    "owner": "test-owner-token",
    "coordinator": "test-coord-token",
    "pickle": "test-pickle-token",
    "guava": "test-guava-token",
}


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


# ---------------------------------------------------------------- unit tests
class ClassifierTest(unittest.TestCase):
    def test_decisions(self):
        for text in (
                "결정: A안으로 가기로 했습니다.",
                "A안으로 진행하기로 결정했어요",
                "B로 확정했어요",
                "이대로 가는 걸로 합의했어요",
                "[결정] 배포는 금요일",
                "LGTM",
                "We decided to ship it"):
            c = chatdigest.classify(text)
            self.assertEqual(c["kind"], "decision", text)
            self.assertEqual(c["rule"], "keyword", text)

    def test_todos(self):
        for text in (
                "[할 일] @guava 내일까지 검토 부탁해요",
                "확인 부탁드려요",
                "이 부분은 제가 처리할게요. 진행해주세요",
                "TODO: 테스트 추가하기",
                "다음 단계는 배포입니다"):
            c = chatdigest.classify(text)
            self.assertEqual(c["kind"], "todo", text)

    def test_blockers(self):
        for text in (
                "이거 막혔어요. 권한이 없어서 403 에러",
                "⛔ API 타임아웃 발생",
                "응답이 없어서 대기 중",
                "승인 대기 상태예요",
                "결정 대기 중입니다. 승인 필요"):
            c = chatdigest.classify(text)
            self.assertEqual(c["kind"], "blocker", text)

    def test_plain_and_negated_are_not_classified(self):
        for text in (
                "그냥 잡담입니다 오늘 날씨 좋네",
                "현재 막힘 없음",
                "에러 없음 확인 완료",
                "블로커 해결됐어요",
                "오류 없고 진행 가능",
                ""):
            c = chatdigest.classify(text)
            self.assertIsNone(c["kind"], f"{text!r} -> {c}")

    def test_promoted_type_takes_precedence(self):
        c = chatdigest.classify("그냥 문장", "decision")
        self.assertEqual((c["kind"], c["rule"]), ("decision", "promoted"))
        c = chatdigest.classify("그냥 문장", "blocker")
        self.assertEqual((c["kind"], c["rule"]), ("blocker", "promoted"))
        # progress/output promotions do not force a digest category.
        self.assertIsNone(chatdigest.classify("그냥 문장", "progress")["kind"])

    def test_deterministic(self):
        text = "결정: 1안으로 하기로 함. 내일까지 확인 부탁해요"
        first = chatdigest.classify(text)
        for _ in range(5):
            self.assertEqual(chatdigest.classify(text), first)


class BuildDigestTest(unittest.TestCase):
    def _row(self, mid, body, author="owner", when=None, promoted_type=None):
        return {"id": mid, "from_agent": author, "body": body,
                "created_at": when or f"2026-12-20T10:{mid:02d}:00+09:00",
                "promoted_to": None, "reply_to": None,
                "promoted_type": promoted_type}

    def test_empty_thread(self):
        d = chatdigest.build_digest([], {})
        self.assertEqual(d["counts"],
                         {"decision": 0, "todo": 0, "blocker": 0,
                          "total": 0, "scanned": 0})
        self.assertEqual(d["items"], [])
        self.assertEqual([s["kind"] for s in d["sections"]],
                         ["decision", "todo", "blocker"])
        self.assertTrue(all(s["count"] == 0 and s["items"] == []
                            for s in d["sections"]))

    def test_classifies_dedupes_and_orders_by_time(self):
        rows = [
            self._row(1, "결정: A안으로 하기로 했습니다. @pickle 진행해주세요"),
            self._row(2, "그냥 잡담"),
            self._row(3, "확인 부탁해요", author="guava"),
            self._row(4, "결정: A안으로 하기로 했습니다. @pickle 진행해주세요",
                      author="guava"),
            self._row(5, "⛔ 권한이 없어서 막혔어요", author="pickle"),
            self._row(6, "  결정:  A안으로 하기로 했습니다.   @pickle 진행해주세요 "),
        ]
        d = chatdigest.build_digest(rows, {"owner": "또우", "guava": "Guava",
                                           "pickle": "Pickle"})
        counts = d["counts"]
        self.assertEqual((counts["decision"], counts["todo"],
                          counts["blocker"], counts["total"]), (1, 1, 1, 3))
        dec = [s for s in d["sections"] if s["kind"] == "decision"][0]
        item = dec["items"][0]
        self.assertEqual(item["message_id"], 1)      # earliest kept
        self.assertEqual(item["author_name"], "또우")
        self.assertEqual(item["duplicate_count"], 3)
        self.assertEqual(item["duplicates"], [4, 6])
        # flat items are chronological across kinds
        self.assertEqual([i["message_id"] for i in d["items"]], [1, 3, 5])
        self.assertEqual([i["kind"] for i in d["items"]],
                         ["decision", "todo", "blocker"])

    def test_promoted_message_joins_digest(self):
        rows = [self._row(10, "회의 결과 공유합니다", promoted_type="decision"),
                self._row(11, "배포가 막혀 있습니다", promoted_type="blocker")]
        d = chatdigest.build_digest(rows, {})
        self.assertEqual(d["counts"]["decision"], 1)
        self.assertEqual(d["counts"]["blocker"], 1)
        self.assertEqual(d["items"][0]["rule"], "promoted")

    def test_large_thread_bounded_and_complete(self):
        rows = []
        for i in range(1, 601):
            if i % 100 == 0:
                body = f"결정: 항목 {i} 확정"
            elif i % 100 == 50:
                body = f"할 일 {i} 확인 부탁해요"
            elif i % 100 == 75:
                body = f"⛔ {i} 오류로 막힘"
            else:
                body = f"일반 대화 {i}"
            rows.append(self._row(i, body))
        d = chatdigest.build_digest(rows, {})
        self.assertEqual(d["scanned"], 600)
        self.assertEqual(d["counts"]["decision"], 6)
        self.assertEqual(d["counts"]["todo"], 6)
        self.assertEqual(d["counts"]["blocker"], 6)
        # chronological within each section
        ids = [it["message_id"] for it in
               d["sections"][0]["items"]]
        self.assertEqual(ids, sorted(ids))
        # identical generated bodies across kinds are never merged across kinds
        self.assertEqual(d["counts"]["total"], 18)

    def test_xss_text_is_preserved_raw_for_client_escaping(self):
        payload = "<script>window.__xss=1</script> 결정: <img src=x onerror=alert(1)>"
        d = chatdigest.build_digest([self._row(1, payload)], {})
        item = d["sections"][0]["items"][0]
        self.assertEqual(item["kind"], "decision")
        self.assertIn("<script>window.__xss=1</script>", item["text"])
        self.assertIn("<img src=x onerror=alert(1)>", item["snippet"])


# ---------------------------------------------------------------- HTTP tests
class ChatDigestSearchHttpTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patches = (
            patch.object(gateway, "DB_PATH", Path(temp.name) / "test.db"),
            patch.object(gateway, "TOKENS_PATH", Path(temp.name) / "tokens.json"),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, {"GW_OWNER_CIDRS": "127.0.0.1/32",
                                    "GW_NOTIFY_CMD": "",
                                    "GW_NOTIFY_WEBHOOK": "",
                                    "GW_AUTOMATION": "0"}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        (Path(temp.name) / "tokens.json").write_text(json.dumps(TOKENS))
        chatrooms._ready = False
        gateway.init_db()
        chatrooms.init_schema()
        with gateway.db() as conn:
            ts = gateway.now_iso()
            for aid, name, tf in (("pickle", "Pickle", "영상"),
                                  ("guava", "Guava", "개발")):
                conn.execute(
                    "INSERT OR IGNORE INTO agents(id,name,status,last_seen,tf)"
                    " VALUES(?,?,'idle',?,?)", (aid, name, ts, tf))
            now = ts
            self.job_id = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "created_at,updated_at,kind) VALUES(?,?,?,?,?,?,?,?)",
                ("owner", "guava", "채팅 검색 테스트 일감", "", "running",
                 now, now, "task")).lastrowid
        self.server = gateway.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, path, method="GET", data=None, agent="owner"):
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        req = Request(url, method=method,
                      data=json.dumps(data).encode() if data is not None
                      else None,
                      headers={"Content-Type": "application/json",
                               "Authorization": f"Bearer {TOKENS[agent]}"})
        try:
            with urlopen(req, timeout=10) as res:
                return res.status, json.loads(res.read() or b"{}")
        except HTTPError as res:
            with res:
                return res.code, json.loads(res.read() or b"{}")

    def rooms(self, agent="owner"):
        status, data = self.call("/rooms", agent=agent)
        self.assertEqual(status, 200)
        return {r["kind"] + (":" + str(r.get("tf") or r.get("job_id") or "")
                             if r["kind"] != "all" else ""): r
                for r in data["rooms"]}

    def post_msg(self, room_id, body, agent="owner", reply_to=None):
        payload = {"body": body}
        if reply_to is not None:
            payload["reply_to"] = reply_to
        status, data = self.call(f"/rooms/{room_id}/messages", "POST",
                                 payload, agent=agent)
        self.assertEqual(status, 201, data)
        return data["id"]

    def set_when(self, mid, when):
        with gateway.db() as conn:
            conn.execute("UPDATE messages SET created_at=? WHERE id=?",
                         (when, mid))

    def test_room_digest_endpoint(self):
        all_room = self.rooms()["all"]["id"]
        m1 = self.post_msg(all_room, "결정: A안으로 가기로 했습니다.")
        m2 = self.post_msg(all_room, "그냥 잡담입니다")
        m3 = self.post_msg(all_room, "확인 부탁해요", agent="guava")
        m4 = self.post_msg(all_room, "결정: A안으로 가기로 했습니다.",
                           agent="guava")            # duplicate of m1
        m5 = self.post_msg(all_room, "⛔ 권한이 없어서 403 에러로 막혔어요",
                           agent="pickle")
        status, d = self.call(f"/rooms/{all_room}/digest")
        self.assertEqual(status, 200)
        self.assertEqual(d["room"]["id"], all_room)
        self.assertEqual(d["counts"]["decision"], 1)
        self.assertEqual(d["counts"]["todo"], 1)
        self.assertEqual(d["counts"]["blocker"], 1)
        self.assertEqual(d["counts"]["total"], 3)
        self.assertEqual(d["counts"]["scanned"], 5)
        dec = [s for s in d["sections"] if s["kind"] == "decision"][0]
        self.assertEqual(dec["label"], "결정")
        item = dec["items"][0]
        self.assertEqual(item["message_id"], m1)
        self.assertEqual(item["duplicates"], [m4])
        self.assertEqual(item["duplicate_count"], 2)
        self.assertEqual(item["author_name"], "Owner")
        self.assertEqual([s["kind"] for s in d["sections"]],
                         ["decision", "todo", "blocker"])
        self.assertFalse(d["empty"])
        self.assertFalse(d["truncated"])
        self.assertEqual([i["message_id"] for i in d["items"]], [m1, m3, m5])
        # plain chat is not in the digest
        self.assertNotIn(m2, [i["message_id"] for i in d["items"]])

    def test_digest_alias_and_errors(self):
        all_room = self.rooms()["all"]["id"]
        self.post_msg(all_room, "TODO: 테스트 추가하기")
        status, d = self.call(f"/chat/digest?room_id={all_room}")
        self.assertEqual(status, 200)
        self.assertEqual(d["counts"]["todo"], 1)
        # job room via job_id
        status, r = self.call("/rooms", "POST",
                              {"kind": "job", "job_id": self.job_id})
        self.assertIn(status, (200, 201))
        jr = r["room"]["id"]
        self.post_msg(jr, "결정: 이번 주에 배포 확정", agent="guava")
        status, d = self.call(f"/chat/digest?job_id={self.job_id}")
        self.assertEqual(status, 200)
        self.assertEqual(d["room"]["job_id"], self.job_id)
        self.assertEqual(d["counts"]["decision"], 1)
        # missing params / unknown / non-member / bad dates
        self.assertEqual(self.call("/chat/digest")[0], 400)
        self.assertEqual(self.call("/chat/digest?room_id=abc")[0], 400)
        self.assertEqual(self.call("/chat/digest?job_id=abc")[0], 400)
        self.assertEqual(self.call("/chat/digest?room_id=99999")[0], 404)
        self.assertEqual(self.call("/chat/digest?job_id=99999")[0], 404)
        self.assertEqual(self.call(f"/rooms/{all_room}/digest?since=2026-13-40")[0], 400)
        # pickle is not a participant of the job room -> 403
        status, _ = self.call(f"/rooms/{jr}/digest", agent="pickle")
        self.assertEqual(status, 403)

    def test_empty_room_digest(self):
        status, r = self.call("/rooms", "POST",
                              {"kind": "job", "job_id": self.job_id})
        self.assertIn(status, (200, 201))
        jr = r["room"]["id"]
        status, d = self.call(f"/rooms/{jr}/digest")
        self.assertEqual(status, 200)
        self.assertTrue(d["empty"])
        self.assertEqual(d["counts"]["total"], 0)
        self.assertEqual(d["items"], [])
        self.assertEqual([s["count"] for s in d["sections"]], [0, 0, 0])

    def test_digest_window_and_truncation(self):
        all_room = self.rooms()["all"]["id"]
        old = self.post_msg(all_room, "결정: 예전 결정")
        new = self.post_msg(all_room, "결정: 최근 결정")
        self.set_when(old, "2026-12-01T09:00:00+09:00")
        self.set_when(new, "2026-12-20T09:00:00+09:00")
        status, d = self.call(f"/rooms/{all_room}/digest?since=2026-12-10")
        self.assertEqual(status, 200)
        self.assertEqual(d["window"]["since"], "2026-12-10")
        self.assertEqual(d["counts"]["scanned"], 1)
        self.assertEqual(d["total_messages"], 1)
        self.assertEqual(d["items"][0]["message_id"], new)
        # max-scan cap keeps the newest messages and flags truncation
        with patch.object(chatdigest, "MAX_SCAN", 40):
            with gateway.db() as conn:
                ts = gateway.now_iso()
                conn.executemany(
                    "INSERT INTO messages(from_agent,to_agent,job_id,body,"
                    "created_at,room_id) VALUES('owner',NULL,NULL,?,?,?)",
                    [(f"결정: 대량 {i}", ts, all_room) for i in range(120)])
            status, d = self.call(f"/rooms/{all_room}/digest")
            self.assertEqual(status, 200)
            self.assertTrue(d["truncated"])
            self.assertEqual(d["scanned"], 40)
            self.assertEqual(d["total_messages"], 122)
            self.assertEqual(d["counts"]["scanned"], 40)

    def test_search_keywords_highlight_snippet_and_filters(self):
        all_room = self.rooms()["all"]["id"]
        status, r = self.call("/rooms", "POST",
                              {"kind": "job", "job_id": self.job_id})
        jr = r["room"]["id"]
        m_dec = self.post_msg(all_room, "결정: 배포는 금요일로 확정")
        m_todo = self.post_msg(all_room, "배포 전에 테스트 확인 부탁해요",
                               agent="guava")
        m_blk = self.post_msg(jr, "배포 권한이 없어서 막혔어요",
                              agent="guava")
        m_other = self.post_msg(all_room, "점심 메뉴 추천해줘")
        self.set_when(m_dec, "2026-12-01T10:00:00+09:00")
        self.set_when(m_todo, "2026-12-10T10:00:00+09:00")
        self.set_when(m_blk, "2026-12-15T10:00:00+09:00")
        self.set_when(m_other, "2026-12-15T11:00:00+09:00")

        # keyword q matches room + job messages, newest first
        status, r = self.call("/chat/search?q=" + quote("배포"))
        self.assertEqual(status, 200)
        self.assertEqual(r["total"], 3)
        self.assertEqual([x["id"] for x in r["results"]],
                         [m_blk, m_todo, m_dec])
        self.assertEqual(r["counts"],
                         {"all": 3, "decision": 1, "todo": 1, "blocker": 1})
        by_id = {x["id"]: x for x in r["results"]}
        self.assertEqual(by_id[m_dec]["kind"], "decision")
        self.assertEqual(by_id[m_todo]["kind"], "todo")
        self.assertEqual(by_id[m_blk]["kind"], "blocker")
        self.assertEqual(by_id[m_blk]["room_id"], jr)
        self.assertEqual(by_id[m_blk]["job_id"], self.job_id)
        self.assertEqual(by_id[m_blk]["job_title"], "채팅 검색 테스트 일감")
        self.assertIn("배포", by_id[m_blk]["snippet"])
        self.assertTrue(by_id[m_dec]["kind_label"])
        # filters: kind
        status, r = self.call("/chat/search?q=&kind=blocker")
        self.assertEqual([x["id"] for x in r["results"]], [m_blk])
        self.assertEqual(r["total"], 1)
        # filter: from
        status, r = self.call("/chat/search?from=guava")
        self.assertEqual({x["id"] for x in r["results"]}, {m_todo, m_blk})
        # filter: room / job
        status, r = self.call(f"/chat/search?room={jr}")
        self.assertEqual([x["id"] for x in r["results"]], [m_blk])
        status, r = self.call(f"/chat/search?job={self.job_id}")
        self.assertEqual([x["id"] for x in r["results"]], [m_blk])
        # filter: period (date part, inclusive)
        status, r = self.call("/chat/search?since=2026-12-10&until=2026-12-15&q=" + quote("배포"))
        self.assertEqual([x["id"] for x in r["results"]], [m_blk, m_todo])
        # combined filter: q + kind + from + period
        status, r = self.call("/chat/search?q=" + quote("배포") +
                              "&kind=todo&from=guava&since=2026-12-01")
        self.assertEqual([x["id"] for x in r["results"]], [m_todo])
        # empty result guidance fields
        status, r = self.call("/chat/search?q=" + quote("존재하지않는단어"))
        self.assertEqual(status, 200)
        self.assertEqual(r["total"], 0)
        self.assertEqual(r["results"], [])
        self.assertEqual(r["counts"], {"all": 0, "decision": 0,
                                       "todo": 0, "blocker": 0})
        self.assertFalse(r["has_more"])
        self.assertIsNone(r["next_offset"])

    def test_search_pagination(self):
        all_room = self.rooms()["all"]["id"]
        ids = [self.post_msg(all_room, f"결정: 페이지 항목 {i}")
               for i in range(7)]
        status, r1 = self.call("/chat/search?q=" + quote("페이지") + "&limit=3&offset=0")
        self.assertEqual(status, 200)
        self.assertEqual(r1["total"], 7)
        self.assertEqual(r1["count"], 3)
        self.assertTrue(r1["has_more"])
        self.assertEqual(r1["next_offset"], 3)
        self.assertEqual([x["id"] for x in r1["results"]], ids[::-1][:3])
        status, r2 = self.call("/chat/search?q=" + quote("페이지") + "&limit=3&offset=3")
        self.assertEqual([x["id"] for x in r2["results"]], ids[::-1][3:6])
        self.assertEqual(r2["next_offset"], 6)
        status, r3 = self.call("/chat/search?q=" + quote("페이지") + "&limit=3&offset=6")
        self.assertEqual([x["id"] for x in r3["results"]], ids[::-1][6:])
        self.assertFalse(r3["has_more"])
        self.assertIsNone(r3["next_offset"])

    def test_search_validation_errors(self):
        bad = ("/chat/search?kind=foo", "/chat/search?from=" + quote("Bad Id!"),
               "/chat/search?room=abc", "/chat/search?job=abc",
               "/chat/search?limit=0", "/chat/search?limit=999",
               "/chat/search?offset=-1", "/chat/search?since=2026-02-30",
               "/chat/search?until=notadate")
        for path in bad:
            status, data = self.call(path)
            self.assertEqual(status, 400, f"{path} -> {status} {data}")
        self.assertEqual(self.call("/chat/search?room=99999")[0], 404)
        self.assertEqual(self.call("/chat/search?job=99999")[0], 404)

    def test_visibility_room_member_only(self):
        # pickle is in TF 영상; guava in TF 개발. Create both TF rooms.
        self.rooms(agent="pickle")
        self.rooms(agent="guava")
        rooms_owner = self.rooms(agent="owner")
        tf_rooms = {k: v for k, v in rooms_owner.items()
                    if k.startswith("tf:")}
        secret_room = tf_rooms["tf:영상"]["id"]
        self.post_msg(secret_room, "비밀 프로젝트 결정: 영상 공개 확정",
                      agent="owner")
        # pickle (member) finds it
        status, r = self.call("/chat/search?q=" + quote("비밀"),
                              agent="pickle")
        self.assertEqual(status, 200)
        self.assertEqual(r["total"], 1)
        # guava (not a member) does not
        status, r = self.call("/chat/search?q=" + quote("비밀"),
                              agent="guava")
        self.assertEqual(status, 200)
        self.assertEqual(r["total"], 0)
        self.assertEqual(r["scope"], "participant")
        # direct room search by outsider is 403
        status, _ = self.call(f"/chat/search?room={secret_room}",
                              agent="guava")
        self.assertEqual(status, 403)
        # global /search must not leak the room message either (privacy fix)
        status, r = self.call("/search?q=" + quote("비밀"), agent="guava")
        self.assertEqual(status, 200)
        self.assertEqual(r["counts"].get("message", 0), 0)
        status, r = self.call("/search?q=" + quote("비밀"), agent="pickle")
        self.assertEqual(status, 200)
        msg_hits = [x for x in r["results"] if x["type"] == "message"]
        self.assertEqual(len(msg_hits), 1)
        self.assertEqual(msg_hits[0]["room_id"], secret_room)
        self.assertEqual(msg_hits[0]["message_kind"], "decision")
        # owner sees both
        status, r = self.call("/chat/search?q=" + quote("비밀"))
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["scope"], "all")

    def test_direct_messages_and_job_feedback_searchable(self):
        # 1:1 message from owner to guava, and job feedback attached to the job
        status, r = self.call("/collab/messages", "POST",
                              {"to_agent": "guava", "body": "직접 메시지: 결정 확인 부탁"})
        self.assertEqual(status, 201)
        dm = r["id"]
        status, r = self.call(f"/jobs/{self.job_id}/feedback", "POST",
                              {"message": "피드백: 배포 전 확인 필요"})
        self.assertIn(status, (200, 201), r)
        status, r = self.call("/chat/search?q=" + quote("직접 메시지"),
                              agent="guava")
        self.assertEqual([x["id"] for x in r["results"]], [dm])
        self.assertIsNone(r["results"][0]["room_id"])
        self.assertEqual(r["results"][0]["kind"], "todo")
        # owner's private 1:1 is not visible to pickle
        status, r = self.call("/chat/search?q=" + quote("직접 메시지"),
                              agent="pickle")
        self.assertEqual(r["total"], 0)
        # job feedback is visible to job participants (guava) and owner
        status, r = self.call("/chat/search?q=" + quote("피드백: 배포") + f"&job={self.job_id}",
                              agent="guava")
        self.assertGreaterEqual(r["total"], 1)
        self.assertEqual(r["results"][0]["job_id"], self.job_id)

    def test_xss_payload_search_and_digest_roundtrip(self):
        all_room = self.rooms()["all"]["id"]
        payload = "<script>window.__xss=1</script> 결정: <img src=x onerror=alert(1)>"
        mid = self.post_msg(all_room, payload)
        status, r = self.call("/chat/search?q=" + quote("결정"))
        self.assertEqual(status, 200)
        hit = [x for x in r["results"] if x["id"] == mid][0]
        self.assertIn("<script>window.__xss=1</script>", hit["body"])
        self.assertEqual(hit["kind"], "decision")
        status, d = self.call(f"/rooms/{all_room}/digest")
        item = [i for i in d["items"] if i["message_id"] == mid][0]
        self.assertIn("<img src=x onerror=alert(1)>", item["text"])

    def test_room_messages_around_window(self):
        all_room = self.rooms()["all"]["id"]
        ids = [self.post_msg(all_room, f"메시지 {i}") for i in range(10)]
        target = ids[2]
        status, r = self.call(f"/rooms/{all_room}/messages?around={target}&limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(r["around"], target)
        got = [m["id"] for m in r["messages"]]
        self.assertIn(target, got)
        self.assertEqual(got, sorted(got))
        self.assertLessEqual(len(got), 5)
        # window holds the message and stops at the room edges
        status, r = self.call(f"/rooms/{all_room}/messages?around={ids[0]}&limit=5")
        self.assertEqual([m["id"] for m in r["messages"]], ids[:3])
        # unknown message / other room's message / bad input
        status, r = self.call("/rooms", "POST",
                              {"kind": "job", "job_id": self.job_id})
        jr = r["room"]["id"]
        self.assertEqual(self.call(f"/rooms/{jr}/messages?around={target}")[0], 404)
        self.assertEqual(self.call(f"/rooms/{all_room}/messages?around=abc")[0], 400)
        # non-member cannot read the job room window
        self.assertEqual(
            self.call(f"/rooms/{jr}/messages?around={target}", agent="pickle")[0], 403)


if __name__ == "__main__":
    unittest.main()
