use super::*;
use crate::distribution::{candidates, error};
use rusqlite::{Connection, OptionalExtension, params};

struct Offer {
    session: String,
    actor: String,
    device: String,
    slot: i64,
}

impl Desk {
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn route(
        &mut self,
        db: &Connection,
        session: &str,
        actor: &str,
        role: &str,
        now: u64,
        ttl: u64,
        tool: &str,
        args: &Value,
    ) -> Result<Option<Value>, String> {
        let project: String = db
            .query_row("SELECT opaque_id FROM desk_identity WHERE id=1", [], |r| {
                r.get(0)
            })
            .map_err(error)?;
        let expires = now.checked_add(ttl).ok_or("invalid lease")?;
        match (role, tool) {
            ("worker", "worker_ready") => {
                if self
                    .tasks
                    .iter()
                    .any(|t| t.holder.as_ref().is_some_and(|h| h.actor == actor))
                {
                    return Err("already assigned".into());
                }
                let key = Key {
                    provider: field(args, "provider")?,
                    number: number(args, "number")?,
                };
                let device = field(args, "device")?;
                let pair = candidates(db, now, None)?
                    .into_iter()
                    .find(|p| {
                        p.device == device
                            && p.reasons.is_empty()
                            && p.account.as_ref().is_some_and(|a| {
                                a.provider.eq_ignore_ascii_case(&key.provider)
                                    && a.number == key.number
                            })
                    })
                    .ok_or("device and account not eligible")?;
                db.execute("DELETE FROM worker_seats WHERE task IS NULL AND expires<=?1 AND session<>?2 AND project=?3 AND actor=?4",params![now,session,project,actor]).map_err(error)?;
                let n=db.execute("INSERT INTO worker_seats(project,session,actor,device,slot,expires) VALUES(?,?,?,?,?,?)
                ON CONFLICT(session) DO UPDATE SET device=excluded.device,slot=excluded.slot,expires=excluded.expires WHERE task IS NULL",
                params![project,session,actor,device,pair.slot,expires]).map_err(error)?;
                if n != 1 {
                    return Err("already assigned".into());
                }
                Ok(Some(
                    json!({"ready_until":expires,"device":device,"account":pair.account}),
                ))
            }
            ("lead", "worker_distribute") => {
                self.apply(session, actor, role, now, ttl, "peer_job", args)?;
                let mut returned = vec![];
                for t in &mut self.tasks {
                    if t.waiting.as_deref() != Some("awaiting_worker")
                        || t.holder.as_ref().is_none_or(|h| h.expires > now)
                    {
                        continue;
                    }
                    let released=db.execute("UPDATE worker_seats SET task=NULL,expires=0 WHERE project=?1 AND task=?2 AND session=?3",
                        params![project,t.id,t.holder.as_ref().map(|h|&h.session)]).map_err(error)?;
                    if released != 1 {
                        return Err("reservation mismatch".into());
                    }
                    if matches!(t.phase, Phase::Reviewing) {
                        t.reviewer = None;
                        t.phase = Phase::ReviewReady;
                    } else {
                        t.worker = None;
                        t.assigned = None;
                        t.phase = Phase::Queued;
                    }
                    t.holder = None;
                    t.waiting = None;
                    t.updated_at = Some(now);
                    returned.push(t.id);
                }
                let limit = match args.get("limit") {
                    None => 32,
                    Some(v) => v
                        .as_u64()
                        .filter(|v| (1..=32).contains(v))
                        .ok_or("invalid limit")?,
                };
                let mut query=db.prepare("SELECT session,actor,device,slot FROM worker_seats WHERE project=?1 AND task IS NULL AND expires>?2 ORDER BY actor").map_err(error)?;
                let mut offers = query
                    .query_map(params![project, now], |r| {
                        Ok(Offer {
                            session: r.get(0)?,
                            actor: r.get(1)?,
                            device: r.get(2)?,
                            slot: r.get(3)?,
                        })
                    })
                    .map_err(error)?
                    .collect::<Result<Vec<_>, _>>()
                    .map_err(error)?;
                offers.retain(|w| {
                    !self
                        .tasks
                        .iter()
                        .any(|t| t.holder.as_ref().is_some_and(|h| h.actor == w.actor))
                });
                let mut pairs = candidates(db, now, None)?;
                let mut assigned = vec![];
                for review in [true, false] {
                    for t in &mut self.tasks {
                        if assigned.len() >= limit as usize {
                            break;
                        }
                        if t.order.is_some()
                            || t.holder.is_some()
                            || !matches!(
                                (t.phase, review),
                                (Phase::ReviewReady, true) | (Phase::Queued, false)
                            )
                        {
                            continue;
                        }
                        let Some((p, w)) = pairs
                            .iter()
                            .filter(|p| {
                                p.reasons.is_empty() && (!review || p.account != t.assigned)
                            })
                            .find_map(|p| {
                                offers
                                    .iter()
                                    .find(|w| {
                                        w.device == p.device
                                            && Some(w.slot) == p.slot
                                            && (!review || t.worker.as_ref() != Some(&w.actor))
                                    })
                                    .map(|w| (p, w))
                            })
                        else {
                            continue;
                        };
                        t.lease = t.lease.checked_add(1).ok_or("lease exhausted")?;
                        t.updated_at = Some(now);
                        t.waiting = Some("awaiting_worker".into());
                        t.holder = Some(Holder {
                            session: w.session.clone(),
                            actor: w.actor.clone(),
                            expires,
                        });
                        if review {
                            t.phase = Phase::Reviewing;
                            t.reviewer = Some(w.actor.clone())
                        } else {
                            t.phase = Phase::Running;
                            t.worker = Some(w.actor.clone());
                            t.assigned = p.account.clone();
                        }
                        db.execute(
                            "UPDATE worker_seats SET task=?1,expires=?2 WHERE session=?3",
                            params![t.id, expires, w.session],
                        )
                        .map_err(error)?;
                        assigned.push(json!({"id":t.id,"lease":t.lease,"actor":w.actor,"review":review,"device":w.device,"account":p.account,"expires":expires}));
                        pairs.retain(|p| p.device != w.device && p.slot != Some(w.slot));
                    }
                }
                Ok(Some(
                    json!({"assigned":assigned,"returned_unclaimed":returned}),
                ))
            }
            ("worker", "task_claim") => {
                let row = db
                    .query_row(
                        "SELECT device,slot,task FROM worker_seats WHERE project=?1 AND session=?2",
                        params![project, session],
                        |r| {
                            Ok((
                                r.get::<_, String>(0)?,
                                r.get::<_, i64>(1)?,
                                r.get::<_, Option<u64>>(2)?,
                            ))
                        },
                    )
                    .optional()
                    .map_err(error)?;
                let Some((device, slot, id)) = row else {
                    if db.query_row("SELECT EXISTS(SELECT 1 FROM worker_seats WHERE project=? AND actor=? AND (task IS NOT NULL OR expires>?))",params![project,actor,now],|r|r.get::<_,bool>(0)).map_err(error)?{
                        return Err("actor offered by another session".into())
                    }
                    return Ok(None);
                };
                let Some(id) = id else {
                    return Ok(Some(Value::Null));
                };
                let t = self.task(&json!({"id":id}))?;
                if !t
                    .holder
                    .as_ref()
                    .is_some_and(|h| h.owns(session, actor, now))
                    || t.waiting.as_deref() != Some("awaiting_worker")
                {
                    return Err("assignment expired or already taken".into());
                }
                let pair = candidates(db, now, Some(session))?
                    .into_iter()
                    .find(|p| p.device == device && p.slot == Some(slot) && p.reasons.is_empty())
                    .ok_or("assignment no longer eligible")?;
                t.waiting = None;
                t.updated_at = Some(now);
                t.holder = Some(Holder {
                    session: session.into(),
                    actor: actor.into(),
                    expires,
                });
                let mut detail = t.detail(now);
                detail["device"] = json!(device);
                detail["account"] = json!(pair.account);
                Ok(Some(detail))
            }
            ("runner", "run_claim") => {
                let peer = field(args, "peer")?;
                let key: Key =
                    serde_json::from_value(args["key"].clone()).map_err(|_| "missing key")?;
                let (seat,device,slot,identity):(String,String,i64,String)=db.query_row(
                    "SELECT s.session,s.device,s.slot,o.identity FROM worker_seats s JOIN remote_workers w ON w.session=s.session
                     JOIN account_devices d ON d.device=s.device AND d.peer=w.peer JOIN slots k ON k.seq=s.slot
                     JOIN observed_logins o ON o.slot=s.slot JOIN account_bindings b ON b.device=s.device AND b.slot=s.slot
                     WHERE w.peer=? AND w.job IS NULL AND s.project=? AND s.task IS NULL AND s.expires>? AND k.provider=? AND k.number=? AND b.profile='default' AND b.state='in'",
                    params![peer,project,now,key.provider,key.number],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).optional().map_err(error)?.ok_or("peer not ready")?;
                if !candidates(db, now, None)?
                    .iter()
                    .any(|p| p.device == device && p.slot == Some(slot) && p.reasons.is_empty())
                {
                    return Err("peer not ready".into());
                }
                let mut claim = args.clone();
                claim["identity"] = json!(identity);
                let reply = self.apply(session, actor, role, now, ttl, tool, &claim)?;
                db.execute(
                    "UPDATE worker_seats SET task=?,expires=? WHERE session=?",
                    params![number(args, "id")?, expires, seat],
                )
                .map_err(error)?;
                Ok(Some(reply))
            }
            (_, "task_report" | "task_review" | "task_decide" | "run_report" | "run_review") => {
                let reply = self.apply(session, actor, role, now, ttl, tool, args)?;
                if role == "runner" && args["hold"] == true {
                    return Ok(Some(reply));
                }
                db.execute(
                    "UPDATE worker_seats SET task=NULL,expires=0 WHERE project=?1 AND task=?2",
                    params![project, number(args, "id")?],
                )
                .map_err(error)?;
                Ok(Some(reply))
            }
            _ => Ok(None),
        }
    }
}
