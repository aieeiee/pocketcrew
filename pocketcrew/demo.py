"""Agent/job seeding helpers and read-only demo dataset bootstrap."""
import json
import secrets
from datetime import datetime, timedelta, timezone


def create_agent_record(gw, agent_id, name, role, dept, icon, tf=None):
    """Insert an agent and issue a token. Returns token, or None if the
    agent already exists (its token stays whatever it was)."""
    token = secrets.token_urlsafe(32)
    with gw._lock:
        with gw.db() as conn:
            if conn.execute("SELECT 1 FROM agents WHERE id=?",
                            (agent_id,)).fetchone():
                return None
            conn.execute(
                "INSERT INTO agents(id,name,role,department,parent_id,icon,tf)"
                " VALUES(?,?,?,?,?,?,?)",
                (agent_id, name, role, dept, "coordinator", icon, tf))
        tokens = gw.load_tokens()
        tokens[agent_id] = token
        tmp = gw.TOKENS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(tokens, indent=2))
        tmp.chmod(0o600)
        tmp.replace(gw.TOKENS_PATH)
    return token


def insert_job(gw, from_agent, to_agent, title, kind, parent_id=None,
               acceptance=None, tf=None, status="pending", body=""):
    ts = gw.now_iso()
    with gw._lock, gw.db() as conn:
        cur = conn.execute(
            "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
            "created_at,updated_at,parent_id,kind,sprint,points,acceptance,tf)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (from_agent, to_agent, title, body, status, ts, ts, parent_id,
             kind, "이번 스프린트", 3, acceptance, tf))
        return cur.lastrowid


def seed_demo(gw):
    """GW_DEMO=1: sample team + work so the inbox screenshots itself."""
    with gw.db() as conn:
        if conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]:
            return
    tpl = gw.TEMPLATES.get("video")
    if not tpl:
        return
    for aid, name, role, dept, icon in tpl["agents"]:
        with gw._lock, gw.db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO agents(id,name,role,department,"
                "parent_id,icon,tf,status,last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, name, role, dept, "coordinator", icon, tpl["tf"],
                 "working" if aid in ("video-editor", "video-maker") else "idle",
                 gw.now_iso()))
    goal = gw.insert_job("owner", "coordinator", tpl["goal"][0], "goal",
                         acceptance=tpl["goal"][2], tf=tpl["tf"],
                         status="running")
    story_ids = {}
    for etitle, eagent, eacc, stories in tpl["epics"]:
        epic = gw.insert_job("coordinator", eagent, etitle, "epic", goal,
                             eacc, tpl["tf"], status="running")
        for stitle, sagent, sacc, tasks in stories:
            story = gw.insert_job("coordinator", sagent, stitle, "story", epic,
                                  sacc, tpl["tf"], status="running")
            story_ids[stitle] = story
            for ttitle, tagent in tasks:
                gw.insert_job(sagent, tagent, ttitle, "task", story,
                              tf=tpl["tf"], status="pending")
    blocks = [
        ("EP01 편집·검수", "video-editor", "decision",
         "썸네일 A안 vs B안, 어느 쪽으로 갈까요?",
         "A안: 얼굴 클로즈업 (클릭률 강점)\nB안: 제목 타이포 중심 (정보 전달 강점)\n권장안: A안 — 첫 영상은 후킹이 우선이에요.", "open"),
        ("EP01 소재 제작", "video-voice", "blocker",
         "내레이션 음원 라이선스 확인 필요",
         "상업 이용 가능 여부가 약관에서 애매해요. 확인 전까지 음성 소재가 멈춰 있어요. 필요한 것: 라이선스 확인 또는 대체 음원 승인.", "open"),
        ("EP01 기획·구성 확정", "video-planner", "output",
         "EP01 구성표 v2", "장면 12개, 예상 길이 8분. 후킹 구간을 앞당겼어요.", "open"),
        ("EP01 기획·구성 확정", "video-writer", "answer",
         "대본 분량 질문 답변", "내레이션 기준 8분 분량으로 맞췄고, 자막용 축약본도 같이 준비했어요.", "open"),
        ("EP01 소재 제작", "video-image", "opinion",
         "키 비주얼 톤 제안", "채도를 낮춘 시네마틱 톤을 권장해요. 시리즈 전체 인상이 통일돼요.", "open"),
    ]
    with gw._lock, gw.db() as conn:
        for stitle, agent, utype, title, body, status in blocks:
            conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,status,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (story_ids[stitle], agent, utype, title, body, status, gw.now_iso()))
    # Enrich demo so /insights shows real bottlenecks: a decision waiting
    # 2 days, an overdue task, a dependency wait, finished work for the
    # 7-day trend, and one unsplit story.
    now = datetime.now(timezone.utc).astimezone()

    def ago(days):
        return (now - timedelta(days=days)).isoformat(timespec="seconds")

    with gw._lock, gw.db() as conn:
        conn.execute("UPDATE job_updates SET created_at=? WHERE type='decision'",
                     (ago(2),))
        conn.execute("UPDATE jobs SET due_date=? WHERE title='내레이션 녹음·생성'",
                     ((now - timedelta(days=1)).date().isoformat(),))
        conn.execute("UPDATE jobs SET status='done', finished_at=?,"
                     " updated_at=? WHERE title IN"
                     " ('콘셉트와 후킹 문장 제안','장면별 구성표 작성')",
                     (ago(1), ago(1)))
        conn.execute("UPDATE jobs SET status='done', finished_at=?,"
                     " updated_at=? WHERE title='키 비주얼 이미지 생성'",
                     (ago(3), ago(3)))
        scene = conn.execute("SELECT id FROM jobs WHERE"
                             " title='장면 영상 생성'").fetchone()[0]
        conn.execute("UPDATE jobs SET blocked_by=? WHERE"
                     " title='컷 편집과 자막'", (json.dumps([scene]),))
    with gw.db() as conn:
        epic_id = conn.execute(
            "SELECT parent_id FROM jobs WHERE id=?",
            (story_ids["EP01 기획·구성 확정"],)).fetchone()[0]
    gw.insert_job("coordinator", "video-planner", "EP02 소재 아이디어 모으기",
                  "story", epic_id, "아이디어 10개와 우선순위가 정리됨",
                  tpl["tf"], status="pending")
    gw.post_message("coordinator", None,
                    "데모 모드예요. 인박스에서 결정 대기·멈춤·아웃풋·답변을 한눈에 보세요.")
