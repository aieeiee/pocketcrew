"""#885 [강제경유2-B] force-route gates — acceptance tests.

Covers the 20-item acceptance checklist from the #884 audit report (§6):

 1-4  heartbeat gate: working needs a live owned current_job (degraded to
      idle + warning), unknown status enum 400, someone else's job 403,
      finished/missing/pending job 409.
 5-9  complete gate: task/story output required, epic/goal report
      required, output substantiveness + non-empty result, open
      blocker/decision still 409, force is owner-only with reason+audit.
10-12 execution-block permissions (outsider output 403, outsider blocker
      resolve 403) and no completion of an unclaimed pending job.
13-15 stale by real work activity (progress clears, title PATCH does not),
      offline running job detected in 1h, #2754 A안 10m escalate ->
      30m auto reassign -> hold with audit/messages.
16-17 offline assignee blocked on POST /jobs (override needs reason +
      audit); suggested_agent excludes overloaded executors and falls
      back to null, never to an offline/overloaded one.
18-20 normal flow intact, PATCH cannot change status, other agent 403 /
      owner without force 409.

All tests use a temporary SQLite DB, an in-process HTTP server on an
ephemeral port and fake local tokens. No production endpoint is touched.
"""
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import gateway

AGENTS = ("alice", "bob", "carol", "dave", "erin", "frank", "main-hermes")


class QuietHandler(gateway.Handler):
    def log_message(self, *_args):
        pass


def _local_now():
    return datetime.now(timezone.utc).astimezone()


def iso_ago(minutes):
    return (_local_now() - timedelta(minutes=minutes)).isoformat(
        timespec="seconds")


class ForceRouteGates885(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tokens = {"owner": "tok-owner", "coordinator": "tok-coord"}
        for aid in AGENTS:
            self.tokens[aid] = f"tok-{aid}"
        tokens_path = Path(temp.name) / "tokens.json"
        tokens_path.write_text(json.dumps(self.tokens))
        env = {"GW_OWNER_CIDRS": "", "GW_AUTOMATION": "0",
               "GW_NOTIFY_CMD": "", "GW_NOTIFY_WEBHOOK": ""}
        patches = (
            patch.object(gateway, "DB_PATH", Path(temp.name) / "test.db"),
            patch.object(gateway, "TOKENS_PATH", tokens_path),
            patch.object(gateway, "DEMO", False),
            patch.dict(os.environ, env),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gateway.init_db()
        with gateway.db() as conn:
            for aid in AGENTS:
                conn.execute(
                    "INSERT OR IGNORE INTO agents(id,name,status,can_work,"
                    "last_seen) VALUES(?,?,?,?,?)",
                    (aid, aid.title(), "idle", 1, None))
        self.server = gateway.ThreadingHTTPServer(
            ("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self._title_seq = 0

    # -- helpers ----------------------------------------------------------
    def req(self, method, path, token="owner", body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(
            f"http://127.0.0.1:{self.port}{path}", method=method, data=data,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.tokens.get(token, token)}"})
        try:
            with urlopen(request, timeout=10) as res:
                return res.status, json.load(res)
        except HTTPError as res:
            with res:
                return res.code, json.load(res)

    def set_agent(self, aid, status="idle", seen_min_ago=0.0,
                  poll_min_ago=None, current_job=None, can_work=1):
        last_seen = None if seen_min_ago is None else iso_ago(seen_min_ago)
        last_poll = (iso_ago(poll_min_ago) if poll_min_ago is not None
                     else None)
        with gateway.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agents(id,name,status,can_work,"
                "last_seen,last_poll_at,current_job) VALUES(?,?,?,?,?,?,?)",
                (aid, aid.title(), status, can_work, last_seen, last_poll,
                 current_job))

    def new_job(self, to_agent, *, kind="task", status="running",
                from_agent="owner", title=None,
                created_min_ago=0.0, updated_min_ago=None,
                claimed_min_ago=None):
        self._title_seq += 1
        title = title or f"테스트 일감 {self._title_seq}"
        created = iso_ago(created_min_ago)
        claimed = (iso_ago(claimed_min_ago)
                   if claimed_min_ago is not None else None)
        updated = iso_ago(updated_min_ago) if updated_min_ago is not None \
            else (claimed or created)
        with gateway.db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "kind,created_at,updated_at,claimed_at,version)"
                " VALUES(?,?,?,?,?,?,?,?,?,1)",
                (from_agent, to_agent, title, "", status, kind,
                 created, updated, claimed))
            return cur.lastrowid

    def add_update(self, job_id, agent, utype, title="", body="", url=None,
                   created_min_ago=0.0):
        with gateway.db() as conn:
            return conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,url,"
                "status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, agent, utype, title, body, url, "open",
                 iso_ago(created_min_ago))).lastrowid

    def db_agent(self, aid):
        with gateway.db() as conn:
            return dict(conn.execute(
                "SELECT * FROM agents WHERE id=?", (aid,)).fetchone())

    def db_job(self, jid):
        with gateway.db() as conn:
            return dict(conn.execute(
                "SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())

    def db_updates(self, jid):
        with gateway.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM job_updates WHERE job_id=? ORDER BY id", (jid,))]

    def db_audit(self, action):
        with gateway.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM admin_audit WHERE action=? ORDER BY id",
                (action,))]

    def db_messages(self, to_agent):
        with gateway.db() as conn:
            return [r[0] for r in conn.execute(
                "SELECT body FROM messages WHERE to_agent=? ORDER BY id",
                (to_agent,))]

    def insights(self):
        code, data = self.req("GET", "/insights")
        self.assertEqual(code, 200, data)
        return data

    def find_bottleneck(self, data, btype, **match):
        for b in data["bottlenecks"]:
            if b["type"] != btype:
                continue
            if all(b.get(k) == v for k, v in match.items()):
                return b
        return None

    # -- 1 ---------------------------------------------------------------
    def test_01_working_heartbeat_without_live_job_never_stores_working(self):
        self.set_agent("alice", status="idle", seen_min_ago=0)
        code, r = self.req("POST", "/agents/heartbeat", "alice",
                           {"status": "working", "current_job": None})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["warning"], "working_without_job")
        self.assertEqual(r["message"], gateway.WORK_SHARING_MESSAGE)
        self.assertEqual(r["status"], "idle")
        self.assertTrue(r["downgraded"])
        row = self.db_agent("alice")
        self.assertEqual(row["status"], "idle")      # never stored working
        self.assertFalse(row["current_job"])
        # warning/card still surfaces for the online window
        card = self.find_bottleneck(self.insights(), "working_without_job",
                                    agent="alice")
        self.assertIsNotNone(card)
        # omitted current_job + working also degrades (no bypass)
        code, r = self.req("POST", "/agents/heartbeat", "alice",
                           {"status": "working"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["warning"], "working_without_job")
        self.assertEqual(self.db_agent("alice")["status"], "idle")
        # a real claimed job makes working valid
        jid = self.new_job("alice", status="pending", created_min_ago=1)
        code, r = self.req("POST", f"/jobs/{jid}/claim", "alice", {})
        self.assertEqual(code, 200, r)
        code, r = self.req("POST", "/agents/heartbeat", "alice",
                           {"status": "working", "current_job": jid})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["status"], "working")
        self.assertNotIn("warning", r)
        row = self.db_agent("alice")
        self.assertEqual(row["status"], "working")
        self.assertEqual(row["current_job"], jid)
        self.assertIsNone(self.find_bottleneck(
            self.insights(), "working_without_job", agent="alice"))

    # -- 2 ---------------------------------------------------------------
    def test_02_heartbeat_rejects_status_outside_enum(self):
        self.set_agent("alice", status="idle", seen_min_ago=0)
        for bad in ("running", "bogus_status", "WORKING!"):
            code, r = self.req("POST", "/agents/heartbeat", "alice",
                               {"status": bad})
            self.assertEqual(code, 400, (bad, r))
            self.assertEqual(r.get("code"), "invalid_status")
            self.assertEqual(r.get("allowed_statuses"),
                             ["idle", "working", "blocked", "error"])
        row = self.db_agent("alice")
        self.assertEqual(row["status"], "idle")

    # -- 3 ---------------------------------------------------------------
    def test_03_heartbeat_rejects_another_agents_current_job(self):
        bob_job = self.new_job("bob", status="running",
                               claimed_min_ago=1, created_min_ago=2)
        self.set_agent("alice", status="working", seen_min_ago=0,
                       current_job=None)
        before = self.find_bottleneck(self.insights(), "working_without_job",
                                      agent="alice")
        self.assertIsNotNone(before)
        code, r = self.req("POST", "/agents/heartbeat", "alice",
                           {"status": "working", "current_job": bob_job})
        self.assertEqual(code, 403, r)
        self.assertEqual(r.get("code"), "not_your_job")
        row = self.db_agent("alice")
        self.assertIsNone(row["current_job"])
        # spoof did not clear the working_without_job warning
        after = self.find_bottleneck(self.insights(), "working_without_job",
                                     agent="alice")
        self.assertIsNotNone(after)
        self.assertEqual(self.db_job(bob_job)["to_agent"], "bob")

    # -- 4 ---------------------------------------------------------------
    def test_04_heartbeat_rejects_done_missing_and_unclaimed_current_job(self):
        done_job = self.new_job("alice", status="done",
                                created_min_ago=30, claimed_min_ago=20)
        pending_job = self.new_job("alice", status="pending",
                                   created_min_ago=5)
        for bad in (done_job, 999999, pending_job):
            code, r = self.req("POST", "/agents/heartbeat", "alice",
                               {"status": "working", "current_job": bad})
            self.assertIn(code, (400, 409), (bad, r))
            self.assertIn(r.get("code"),
                          ("current_job_not_running", "unknown_current_job"))
        self.set_agent("alice", status="idle", seen_min_ago=0)
        code, r = self.req("POST", "/agents/heartbeat", "alice",
                           {"status": "working", "current_job": done_job})
        self.assertEqual(code, 409, r)

    # -- 5 ---------------------------------------------------------------
    def test_05_task_and_story_need_output(self):
        for kind in ("task", "story"):
            jid = self.new_job("alice", kind=kind, status="running",
                               claimed_min_ago=5, created_min_ago=10)
            code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                               {"result": "작업을 마쳤습니다"})
            self.assertEqual(code, 409, (kind, r))
            self.assertEqual(r.get("code"), "output_required")
            self.assertIn("output required", r["error"])

    # -- 6 ---------------------------------------------------------------
    def test_06_epic_and_goal_need_a_completion_report(self):
        for kind in ("epic", "goal"):
            jid = self.new_job("alice", kind=kind, status="running",
                               claimed_min_ago=5, created_min_ago=10)
            code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                               {"result": ""})
            self.assertEqual(code, 409, (kind, r))
            self.assertEqual(r.get("code"), "report_required")
            # a written result summary satisfies the report requirement
            code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                               {"result": f"{kind} 결과를 요약해 보고합니다"})
            self.assertEqual(code, 200, (kind, r))
            self.assertEqual(r["job"]["status"], "done")

    # -- 7 ---------------------------------------------------------------
    def test_07_output_substantiveness_and_result_required(self):
        jid = self.new_job("alice", status="running",
                           claimed_min_ago=5, created_min_ago=10)
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "output", "title": "한 글자", "body": "x"})
        self.assertEqual(code, 400, r)
        self.assertEqual(r.get("code"), "output_too_short")
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "output", "title": "공백", "body": "   "})
        self.assertEqual(code, 400, r)
        self.assertIn("output needs url or body", r["error"])
        # still zero outputs -> gate still closed
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "완료 요약입니다"})
        self.assertEqual(code, 409, r)
        # substantive body passes
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "output", "title": "실질 아웃풋",
                            "body": "충분히 긴 아웃풋 본문입니다"})
        self.assertEqual(code, 201, r)
        # empty result is refused even with a valid output
        for empty in ("", "   "):
            code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                               {"result": empty})
            self.assertEqual(code, 400, r)
            self.assertEqual(r.get("code"), "result_required")
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "결과를 정리해 보고합니다"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["job"]["status"], "done")
        # link-only output is substantive
        jid2 = self.new_job("alice", status="running",
                            claimed_min_ago=5, created_min_ago=10)
        code, r = self.req("POST", f"/jobs/{jid2}/updates", "alice",
                           {"type": "output",
                            "url": "https://example.com/report"})
        self.assertEqual(code, 201, r)
        code, r = self.req("POST", f"/jobs/{jid2}/complete", "alice",
                           {"result": "링크로 결과를 공유했습니다"})
        self.assertEqual(code, 200, r)

    # -- 8 ---------------------------------------------------------------
    def test_08_open_blocker_or_decision_blocks_complete(self):
        jid = self.new_job("alice", status="running",
                           claimed_min_ago=5, created_min_ago=10)
        self.add_update(jid, "alice", "output", "아웃풋",
                        "충분히 긴 아웃풋 본문입니다")
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "blocker", "title": "막힘",
                            "body": "접근 권한이 필요합니다"})
        self.assertEqual(code, 201, r)
        blocker_id = r["update_id"]
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "완료 요약입니다"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r.get("code"), "open_blocks_remain")
        code, r = self.req("POST", f"/updates/{blocker_id}/resolve", "alice",
                           {"status": "resolved", "note": "해결됨"})
        self.assertEqual(code, 200, r)
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "decision", "title": "A안 vs B안",
                            "body": "A안을 권장합니다"})
        self.assertEqual(code, 201, r)
        decision_id = r["update_id"]
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "완료 요약입니다"})
        self.assertEqual(code, 409, r)
        code, r = self.req("POST", f"/updates/{decision_id}/resolve", "owner",
                           {"status": "approved", "note": "A안 승인"})
        self.assertEqual(code, 200, r)
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "완료 요약입니다"})
        self.assertEqual(code, 200, r)

    # -- 9 ---------------------------------------------------------------
    def test_09_force_is_owner_only_with_reason_and_audit(self):
        jid = self.new_job("alice", status="running",
                           claimed_min_ago=5, created_min_ago=10)
        self.add_update(jid, "alice", "decision", "결정 필요",
                        "열린 결정이 있습니다")
        # assignee cannot bypass with force
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"force": True, "result": "강제 완료 시도"})
        self.assertEqual(code, 403, r)
        self.assertEqual(r.get("code"), "force_owner_only")
        self.assertEqual(self.db_job(jid)["status"], "running")
        # owner override without any reason/summary is refused
        code, r = self.req("POST", f"/jobs/{jid}/complete", "owner",
                           {"force": True, "result": ""})
        self.assertEqual(code, 400, r)
        self.assertEqual(r.get("code"), "override_reason_required")
        # owner override with reason succeeds, audited + job update
        code, r = self.req("POST", f"/jobs/{jid}/complete", "owner",
                           {"force": True, "reason": "긴급 마감 승인",
                            "result": "긴급 마감으로 완료 처리합니다"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["job"]["status"], "done")
        self.assertTrue(r["harness"].get("force_override"))
        audits = self.db_audit("job_complete_force_override")
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["actor"], "owner")
        self.assertIn("긴급 마감 승인", audits[0]["detail"])
        self.assertTrue(any("주인 완료 강제 승인" in u["title"]
                            for u in self.db_updates(jid)))

    # -- 10 --------------------------------------------------------------
    def test_10_outsider_cannot_post_output_on_someone_elses_job(self):
        jid = self.new_job("alice", status="running",
                           claimed_min_ago=5, created_min_ago=10)
        for utype in ("output", "progress", "blocker"):
            code, r = self.req("POST", f"/jobs/{jid}/updates", "bob",
                               {"type": utype, "title": "가짜 블록",
                                "body": "충분히 긴 본문입니다"})
            self.assertEqual(code, 403, (utype, r))
            self.assertEqual(r.get("code"), "no_write_permission")
        self.assertEqual(len(self.db_updates(jid)), 0)

    # -- 11 --------------------------------------------------------------
    def test_11_outsider_cannot_resolve_someone_elses_blocker(self):
        jid = self.new_job("alice", status="running",
                           claimed_min_ago=5, created_min_ago=10)
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "blocker", "title": "막힘",
                            "body": "권한이 필요합니다"})
        self.assertEqual(code, 201, r)
        blocker_id = r["update_id"]
        code, r = self.req("POST", f"/updates/{blocker_id}/resolve", "bob",
                           {"status": "resolved"})
        self.assertEqual(code, 403, r)
        self.assertEqual(self.db_updates(jid)[0]["status"], "open")
        # decision also stays owner/creator only
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "decision", "title": "결정",
                            "body": "선택지 A/B"})
        decision_id = r["update_id"]
        code, r = self.req("POST", f"/updates/{decision_id}/resolve", "bob",
                           {"status": "approved"})
        self.assertEqual(code, 403, r)
        # the assignee can resolve their own blocker
        code, r = self.req("POST", f"/updates/{blocker_id}/resolve", "alice",
                           {"status": "resolved"})
        self.assertEqual(code, 200, r)

    # -- 12 --------------------------------------------------------------
    def test_12_pending_unclaimed_job_cannot_be_completed(self):
        self.set_agent("alice", status="idle", seen_min_ago=0)
        jid = self.new_job("alice", status="pending", created_min_ago=2)
        # output exists (owner posted it) so only the claim gate is tested
        code, r = self.req("POST", f"/jobs/{jid}/updates", "owner",
                           {"type": "output", "title": "아웃풋",
                            "body": "충분히 긴 아웃풋 본문입니다"})
        self.assertEqual(code, 201, r)
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "완료 요약입니다"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r.get("code"), "claim_required")
        self.assertEqual(self.db_job(jid)["status"], "pending")
        code, r = self.req("POST", f"/jobs/{jid}/claim", "alice", {})
        self.assertEqual(code, 200, r)
        self.assertIsNotNone(self.db_job(jid)["claimed_at"])
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "완료 요약입니다"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["job"]["status"], "done")

    # -- 13 --------------------------------------------------------------
    def test_13_stalled_follows_work_activity_not_title_patch(self):
        # A: 49h old running job, fresh progress block -> NOT stalled
        fresh_progress = self.new_job(
            "carol", status="running", created_min_ago=49 * 60,
            claimed_min_ago=49 * 60, updated_min_ago=49 * 60)
        self.add_update(fresh_progress, "carol", "progress", "진행 보고",
                        "오늘 진행 상황을 보고합니다", created_min_ago=5)
        # B: 49h silent running job -> stalled even after a title PATCH
        title_only = self.new_job(
            "carol", status="running", created_min_ago=49 * 60,
            claimed_min_ago=49 * 60, updated_min_ago=49 * 60)
        data = self.insights()
        stalled_ids = [b["job_id"] for b in data["bottlenecks"]
                       if b["type"] == "stalled"]
        self.assertNotIn(fresh_progress, stalled_ids)
        self.assertIn(title_only, stalled_ids)
        # title PATCH bumps updated_at, but stalled must remain
        code, r = self.req("PATCH", f"/jobs/{title_only}", "owner",
                           {"title": "제목만 바꿔 봅니다"})
        self.assertEqual(code, 200, r)
        self.assertGreater(self.db_job(title_only)["updated_at"],
                           iso_ago(1))
        data = self.insights()
        stalled_ids = [b["job_id"] for b in data["bottlenecks"]
                       if b["type"] == "stalled"]
        self.assertIn(title_only, stalled_ids)
        self.assertNotIn(fresh_progress, stalled_ids)

    # -- 14 --------------------------------------------------------------
    def test_14_offline_executor_with_running_job_is_flagged_within_1h(self):
        self.set_agent("dave", status="working", seen_min_ago=10)
        self.set_agent("alice", status="idle", seen_min_ago=0,
                       poll_min_ago=0)
        jid = self.new_job("dave", status="running",
                           created_min_ago=70, claimed_min_ago=65,
                           updated_min_ago=60)
        jid_old = self.new_job("dave", status="running",
                               created_min_ago=49 * 60,
                               claimed_min_ago=49 * 60,
                               updated_min_ago=49 * 60)
        data = self.insights()
        card = self.find_bottleneck(data, "offline_running_agent",
                                    job_id=jid, agent="dave")
        self.assertIsNotNone(card)
        self.assertEqual(card["suggested_agent"], "alice")
        self.assertEqual(card["recommended_action"], "hold_or_reassign")
        self.assertGreaterEqual(data["counts"]["offline_running"], 1)
        # older than 48h still lands in stalled (no blind spot either way)
        stalled_ids = [b["job_id"] for b in data["bottlenecks"]
                       if b["type"] == "stalled"]
        self.assertIn(jid_old, stalled_ids)

    # -- 15 --------------------------------------------------------------
    def test_15_2754_escalate_auto_reassign_and_hold(self):
        env = {f"GW_HARNESS_{rid.upper()}": ("1" if rid == "auto_reassign"
                                             else "0")
               for rid, _label, _desc in gateway.HARNESS_RULES}
        env["GW_AUTOMATION"] = "1"
        with patch.dict(os.environ, env):
            self.set_agent("alice", status="idle", seen_min_ago=0,
                           poll_min_ago=0)
            self.set_agent("erin", status="idle", seen_min_ago=60)
            self.set_agent("frank", status="idle", seen_min_ago=60)
            self.set_agent("coordinator", status="idle", seen_min_ago=None)
            j_escalate = self.new_job("alice", status="pending",
                                      created_min_ago=12)
            j_offline = self.new_job("erin", status="pending",
                                     created_min_ago=40)

            # sweep 1: erin's 40m unclaimed job moves to alice;
            # alice's 12m job gets the 10m escalation notice
            s1 = gateway.run_automation()
            self.assertEqual(s1["auto_reassigned"], 1, s1)
            self.assertEqual(s1["claim_escalated"], 1, s1)
            moved = self.db_job(j_offline)
            self.assertEqual(moved["to_agent"], "alice")
            self.assertEqual(moved["status"], "pending")
            self.assertGreater(int(moved["version"]), 1)
            self.assertEqual(self.db_job(j_escalate)["to_agent"], "alice")
            self.assertTrue(any("미착수 승격" in m
                                for m in self.db_messages("alice")))
            self.assertTrue(any("미착수 자동 재배정" in m
                                for m in self.db_messages("erin")))
            self.assertTrue(any("자동 재배정" in m
                                for m in self.db_messages("alice")))
            self.assertTrue(any("자동 재배정" in u["title"]
                                for u in self.db_updates(j_offline)))
            audits = self.db_audit("job_auto_reassign")
            self.assertEqual(len(audits), 1)
            self.assertEqual(audits[0]["actor"], "automation")
            self.assertIn("erin->alice", audits[0]["detail"])

            # sweep 2: still unclaimed after the automatic hop -> hold,
            # no second automatic move
            s2 = gateway.run_automation()
            self.assertEqual(s2["auto_reassigned"], 0, s2)
            self.assertEqual(s2["auto_hold"], 1, s2)
            held = self.db_job(j_offline)
            self.assertEqual(held["to_agent"], "alice")
            self.assertEqual(held["hold_reason"], "already_reassigned_unclaimed")
            self.assertEqual(len(self.db_audit("job_auto_hold")), 1)

            # sweep 3: nobody online/eligible -> hold(no_eligible_target)
            self.set_agent("alice", status="idle", seen_min_ago=120)
            j_none = self.new_job("frank", status="pending",
                                  created_min_ago=45)
            s3 = gateway.run_automation()
            self.assertEqual(s3["auto_hold"], 1, s3)
            self.assertEqual(self.db_job(j_none)["hold_reason"],
                             "no_eligible_target")
            self.assertEqual(self.db_job(j_none)["to_agent"], "frank")
            # held jobs show a card
            data = self.insights()
            hold_ids = [b["job_id"] for b in data["bottlenecks"]
                        if b["type"] == "unclaimed_hold"]
            self.assertIn(j_offline, hold_ids)
            self.assertIn(j_none, hold_ids)
            self.assertGreaterEqual(data["counts"]["unclaimed_hold"], 2)

    # -- 16 --------------------------------------------------------------
    def test_16_offline_assignee_blocked_on_create_job(self):
        self.set_agent("frank", status="idle", seen_min_ago=24 * 60)
        for i in range(6):
            code, r = self.req("POST", "/jobs", "owner", {
                "to_agent": "frank", "kind": "epic",
                "acceptance": "시험 검수기준",
                "title": f"오프라인 담당 누적 시험 {i}"})
            self.assertEqual(code, 409, (i, r))
            self.assertEqual(r.get("code"), "assignee_offline")
        with gateway.db() as conn:
            n = conn.execute("SELECT COUNT(*) FROM jobs WHERE to_agent='frank'"
                             ).fetchone()[0]
        self.assertEqual(n, 0)
        # override without reason refused
        code, r = self.req("POST", "/jobs", "owner", {
            "to_agent": "frank", "kind": "epic",
            "acceptance": "시험 검수기준",
            "title": "사유 없는 override", "allow_offline": True})
        self.assertEqual(code, 400, r)
        self.assertEqual(r.get("code"), "override_reason_required")
        # override with reason accepted and audited
        code, r = self.req("POST", "/jobs", "owner", {
            "to_agent": "frank", "kind": "epic",
            "acceptance": "시험 검수기준",
            "title": "긴급 오프라인 배정",
            "allow_offline": True, "reason": "긴급 복구 작업"})
        self.assertEqual(code, 201, r)
        self.assertEqual(r["override"]["code"], "assignee_offline")
        audits = self.db_audit("job_assign_override")
        self.assertEqual(len(audits), 1)
        self.assertIn("긴급 복구 작업", audits[0]["detail"])
        # poll_stale: online but has pending work and last poll > 300s ago
        self.set_agent("dave", status="idle", seen_min_ago=0,
                       poll_min_ago=10)
        self.new_job("dave", status="pending", created_min_ago=15)
        code, r = self.req("POST", "/jobs", "owner", {
            "to_agent": "dave", "kind": "epic",
            "acceptance": "시험 검수기준", "title": "폴링 끊김 담당 배정"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r.get("code"), "assignee_poll_stale")
        # capacity: 5 open work items already assigned -> refused
        self.set_agent("carol", status="idle", seen_min_ago=0,
                       poll_min_ago=0)
        for _ in range(gateway.READY_QUEUE_CAPACITY):
            self.new_job("carol", status="pending", created_min_ago=5)
        code, r = self.req("POST", "/jobs", "owner", {
            "to_agent": "carol", "kind": "epic",
            "acceptance": "시험 검수기준", "title": "용량 초과 배정"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r.get("code"), "assignee_capacity_full")
        # error status also refused
        self.set_agent("carol", status="error", seen_min_ago=0)
        code, r = self.req("POST", "/jobs", "owner", {
            "to_agent": "carol", "kind": "epic",
            "acceptance": "시험 검수기준", "title": "오류 에이전트 배정"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r.get("code"), "assignee_error")

    # -- 17 --------------------------------------------------------------
    def test_17_suggested_agent_excludes_overloaded_and_offline(self):
        self.set_agent("main-hermes", status="idle", seen_min_ago=0,
                       poll_min_ago=0)
        self.set_agent("alice", status="idle", seen_min_ago=0,
                       poll_min_ago=0)
        self.set_agent("frank", status="idle", seen_min_ago=24 * 60)
        for _ in range(6):  # main-hermes: 24 pending / 70h stale scenario
            self.new_job("main-hermes", status="pending", created_min_ago=80)
        frank_jobs = [self.new_job("frank", status="pending",
                                   created_min_ago=40) for _ in range(2)]

        data = self.insights()
        card = self.find_bottleneck(data, "offline_agent", agent="frank")
        self.assertIsNotNone(card)
        self.assertEqual(card["suggested_agent"], "alice")
        self.assertEqual(card["suggested_agent"] != "main-hermes", True)
        for entry in data["ready_queue"]["queue"]:
            sugg = entry["suggested_agent"]
            self.assertTrue(sugg is None or sugg["id"] != "main-hermes",
                            entry["job"]["id"])
            if entry["job"]["id"] in frank_jobs:
                self.assertEqual(sugg["id"], "alice")

        # nobody eligible: alice goes offline too -> None, never main-hermes
        self.set_agent("alice", status="idle", seen_min_ago=120)
        data = self.insights()
        card = self.find_bottleneck(data, "offline_agent", agent="frank")
        self.assertIsNone(card["suggested_agent"])
        for entry in data["ready_queue"]["queue"]:
            if entry["job"]["id"] in frank_jobs:
                self.assertIsNone(entry["suggested_agent"])
        for entry in data["ready_queue"]["queue"]:
            sugg = entry["suggested_agent"]
            self.assertTrue(sugg is None or sugg["id"] != "main-hermes")

    # -- 18 --------------------------------------------------------------
    def test_18_normal_flow_claim_progress_output_complete(self):
        self.set_agent("alice", status="idle", seen_min_ago=0,
                       poll_min_ago=0)
        story = self.new_job("alice", kind="story", status="done",
                             created_min_ago=30)
        code, r = self.req("POST", "/jobs", "owner", {
            "to_agent": "alice", "kind": "task", "parent_id": story,
            "title": "정상 흐름 회귀 확인"})
        self.assertEqual(code, 201, r)
        jid = r["job"]["id"]
        code, r = self.req("POST", f"/jobs/{jid}/claim", "alice", {})
        self.assertEqual(code, 200, r)
        code, r = self.req("POST", "/agents/heartbeat", "alice",
                           {"status": "working", "current_job": jid})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["status"], "working")
        self.assertNotIn("warning", r)
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "progress", "title": "진행",
                            "body": "절반쯤 진행했습니다"})
        self.assertEqual(code, 201, r)
        code, r = self.req("POST", f"/jobs/{jid}/updates", "alice",
                           {"type": "output", "title": "결과물",
                            "body": "충분히 긴 아웃풋 본문입니다"})
        self.assertEqual(code, 201, r)
        code, r = self.req("POST", f"/jobs/{jid}/complete", "alice",
                           {"result": "작업을 모두 마쳤습니다"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["job"]["status"], "done")

    # -- 19 --------------------------------------------------------------
    def test_19_patch_cannot_change_status(self):
        jid = self.new_job("alice", status="pending", created_min_ago=2)
        code, r = self.req("PATCH", f"/jobs/{jid}", "alice",
                           {"status": "done"})
        self.assertEqual(code, 400, r)
        self.assertEqual(r["error"], "nothing to update")
        code, r = self.req("PATCH", f"/jobs/{jid}", "alice",
                           {"status": "done", "title": "제목 변경 시도"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["job"]["status"], "pending")
        self.assertEqual(r["job"]["title"], "제목 변경 시도")
        code, r = self.req("PATCH", f"/jobs/{jid}", "owner",
                           {"status": "done"})
        self.assertEqual(code, 400, r)
        self.assertEqual(self.db_job(jid)["status"], "pending")

    # -- 20 --------------------------------------------------------------
    def test_20_other_agent_403_and_owner_without_force_409(self):
        jid = self.new_job("alice", status="running",
                           claimed_min_ago=5, created_min_ago=10)
        code, r = self.req("POST", f"/jobs/{jid}/complete", "bob",
                           {"result": "남의 일감 완료 시도"})
        self.assertEqual(code, 403, r)
        self.assertEqual(r["error"], "not the assignee")
        code, r = self.req("POST", f"/jobs/{jid}/complete", "owner",
                           {"result": "주인이 그냥 완료 시도"})
        self.assertEqual(code, 409, r)
        self.assertEqual(r.get("code"), "output_required")
        self.assertEqual(self.db_job(jid)["status"], "running")


if __name__ == "__main__":
    unittest.main()
