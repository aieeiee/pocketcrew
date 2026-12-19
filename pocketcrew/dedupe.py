"""Deduplication, follow-up linking, and review reuse helpers."""
import difflib
import re

REVIEW_TITLE_MARKERS = ("[자동 검수]", "[재검수]", "[검수]", "[독립 검수]",
                        "독립 검수", "검수 일감")

OPEN_STATUSES = ("pending_approval", "pending", "claimed", "running")
FOLLOWUP_PREFIXES = ("[피드백 반영]", "[이어받기]",
                     "[자동 쪼개기]", "[자동 검수]")


def is_review_job(job):
    """A review job must never spawn another review of itself."""
    title = job.get("title") or ""
    key = job.get("idempotency_key") or ""
    return (key.startswith("auto-review:")
            or any(m in title for m in REVIEW_TITLE_MARKERS)
            or title.startswith("[자동 검수]"))


def _norm_title(title):
    t = re.sub(r"#\d+", " ", title or "")
    t = re.sub(r"[^0-9a-zA-Z가-힣]+", " ", t.lower())
    return " ".join(t.split())


def title_similarity(a, b):
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = difflib.SequenceMatcher(
        None, na.replace(" ", ""), nb.replace(" ", "")).ratio()
    ta, tb = set(na.split()), set(nb.split())
    jac = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    sim = max(ratio, jac)
    # Series jobs (주간 리뷰 1주차/2주차, dates) differ only by numbers:
    # that is a schedule, not a duplicate.
    nums_a = {t for t in ta if any(c.isdigit() for c in t)}
    nums_b = {t for t in tb if any(c.isdigit() for c in t)}
    if nums_a and nums_b and nums_a != nums_b:
        sim = min(sim, 0.84)
    return sim


def duplicate_candidates(title, parent_id, jobs=None, exclude_id=None,
                         threshold=0.85, *, load_jobs=None):
    """Open jobs under the same parent with a very similar title."""
    if jobs is None:
        if load_jobs is None:
            raise ValueError("jobs or load_jobs is required")
        jobs = load_jobs()
    out = []
    for j in jobs:
        if j["status"] not in OPEN_STATUSES:
            continue
        if exclude_id and j["id"] == exclude_id:
            continue
        if (j.get("parent_id") or None) != (parent_id or None):
            continue
        sim = title_similarity(title, j["title"])
        if sim >= threshold:
            out.append({"id": j["id"], "title": j["title"],
                        "status": j["status"], "to_agent": j["to_agent"],
                        "kind": j.get("kind"),
                        "similarity": round(sim, 3)})
    return sorted(out, key=lambda x: -x["similarity"])


def _source_ref(job):
    """The original job a follow-up belongs to, if any."""
    if job.get("source_job_id"):
        return int(job["source_job_id"])
    key = job.get("idempotency_key") or ""
    m = re.match(r"auto-(?:split|review):(\d+)$", key)
    if m:
        return int(m.group(1))
    m = re.match(r"\[(?:피드백 반영|이어받기|자동 쪼개기|자동 검수|"
                 r"검수|재검수|독립 검수)\] #(\d+)\b",
                 job.get("title") or "")
    return int(m.group(1)) if m else None


def find_open_review(target_id, jobs=None, *, load_jobs=None):
    """One open review per target job; returns the existing one."""
    if jobs is None:
        if load_jobs is None:
            raise ValueError("jobs or load_jobs is required")
        jobs = load_jobs()
    for j in jobs:
        if j["status"] not in OPEN_STATUSES or not is_review_job(j):
            continue
        if _source_ref(j) == target_id or (
                "검수" in (j["title"] or "")
                and f"#{target_id}" in (j["title"] or "")):
            return j
    return None


def find_open_followup(source_id, prefixes, assignee=None, jobs=None, *,
                       load_jobs=None):
    if jobs is None:
        if load_jobs is None:
            raise ValueError("jobs or load_jobs is required")
        jobs = load_jobs()
    for j in jobs:
        if j["status"] not in OPEN_STATUSES:
            continue
        if assignee and j["to_agent"] != assignee:
            continue
        if (j["title"] or "").startswith(prefixes) \
                and _source_ref(j) == source_id:
            return j
    return None


def duplicate_pairs(jobs, dismissed=frozenset(), threshold=0.85, cap=20):
    """Similar-title open pairs under one parent, for merge suggestions.
    A follow-up vs its own source is not a duplicate."""
    live = [j for j in jobs if j["status"] in OPEN_STATUSES]
    by_parent = {}
    for j in live:
        by_parent.setdefault(j.get("parent_id"), []).append(j)
    pairs = []
    for group in by_parent.values():
        group = sorted(group, key=lambda x: x["id"])
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                if f"{a['id']}:{b['id']}" in dismissed:
                    continue
                if _source_ref(a) == b["id"] or _source_ref(b) == a["id"]:
                    continue
                # follow-up/review titles mirror the source title; only
                # compare like with like (review vs review, plain vs plain)
                if is_review_job(a) != is_review_job(b):
                    continue
                fa = (a["title"] or "").startswith(FOLLOWUP_PREFIXES)
                fb = (b["title"] or "").startswith(FOLLOWUP_PREFIXES)
                if fa != fb:
                    continue
                sim = title_similarity(a["title"], b["title"])
                if is_review_job(a) and is_review_job(b) \
                        and _source_ref(a) \
                        and _source_ref(a) == _source_ref(b):
                    sim = max(sim, 0.95)  # two reviews, one target
                if sim >= threshold:
                    pairs.append({"keep": a, "dup": b,
                                  "similarity": round(sim, 3)})
    pairs.sort(key=lambda p: -p["similarity"])
    return pairs[:cap]
