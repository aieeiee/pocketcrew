use rusqlite::{Connection, OpenFlags, OptionalExtension, Row, TransactionBehavior, params};
use serde::Serialize;
use std::{path::Path, time::Duration};

const APP_ID: i32 = i32::from_be_bytes(*b"PCSL");
const WRONG_DB: &str = "Choose a separate PocketCrew slot registry";

pub struct Slots {
    pub(crate) db: Connection,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Slot {
    pub provider: String,
    pub number: u64,
    pub label: Option<String>,
}

fn db_error(_: rusqlite::Error) -> String {
    "Slot registry unavailable".into()
}

fn connect(path: &Path, flags: OpenFlags) -> Result<Connection, String> {
    if !path.is_absolute() {
        return Err("An absolute slot registry path is required".into());
    }
    let db = Connection::open_with_flags(path, flags).map_err(db_error)?;
    db.busy_timeout(Duration::from_secs(8)).map_err(db_error)?;
    Ok(db)
}

fn app_id(db: &Connection) -> Result<i32, String> {
    db.query_row("PRAGMA application_id", [], |row| row.get(0))
        .map_err(db_error)
}

fn slot(row: &Row<'_>) -> rusqlite::Result<Slot> {
    Ok(Slot {
        provider: row.get(0)?,
        number: row.get(1)?,
        label: row.get(2)?,
    })
}

pub(crate) fn looks_private(value: &str) -> bool {
    value.to_ascii_lowercase().split_whitespace().any(|part| {
        matches!(
            part,
            "bearer" | "password" | "api_key" | "access_token" | "refresh_token"
        ) || [
            "sk-",
            "sk_",
            "ghp_",
            "gho_",
            "github_pat_",
            "glpat-",
            "ya29.",
            "eyjh",
            "xoxb-",
        ]
        .iter()
        .any(|prefix| part.starts_with(prefix))
            || (part.starts_with("aiza") && part.len() >= 30)
    })
}

pub(crate) fn display_name(raw: &str) -> Result<String, String> {
    let name = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    if name.chars().count() > 64
        || !name.chars().any(char::is_alphanumeric)
        || !name
            .chars()
            .all(|ch| ch.is_alphanumeric() || " ._-+()&".contains(ch))
        || looks_private(&name)
    {
        return Err("Use a short public name without an email or credentials".into());
    }
    Ok(name)
}

impl Slots {
    pub fn open(path: &Path) -> Result<Self, String> {
        let mut db = connect(
            path,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE,
        )?;
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        match app_id(&tx)? {
            APP_ID => {
                tx.prepare("SELECT provider_key, provider, number, label_key, label, request_id, seq FROM slots")
                    .map_err(db_error)?;
            }
            0 => {
                let empty: bool = tx
                    .query_row(
                        "SELECT NOT EXISTS(SELECT 1 FROM sqlite_schema)
                       AND (SELECT schema_version FROM pragma_schema_version) = 0
                       AND (SELECT user_version FROM pragma_user_version) = 0",
                        [],
                        |row| row.get(0),
                    )
                    .map_err(db_error)?;
                if !empty {
                    return Err(WRONG_DB.into());
                }
                tx.pragma_update(None, "application_id", APP_ID)
                    .map_err(db_error)?;
                tx.execute_batch(
                    "CREATE TABLE slots (
                        seq INTEGER PRIMARY KEY,
                        request_id TEXT NOT NULL UNIQUE,
                        provider_key TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        number INTEGER NOT NULL CHECK(number >= 1),
                        label_key TEXT,
                        label TEXT,
                        UNIQUE(provider_key, number),
                        UNIQUE(provider_key, label_key)
                    ) STRICT;",
                )
                .map_err(db_error)?;
            }
            _ => return Err(WRONG_DB.into()),
        }
        tx.commit().map_err(db_error)?;
        Ok(Self { db })
    }

    pub fn read(path: &Path) -> Result<Vec<Slot>, String> {
        Self::open_read(path)?.list()
    }
    pub(crate) fn open_read(path: &Path) -> Result<Self, String> {
        let db = connect(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        if app_id(&db)? != APP_ID {
            return Err(WRONG_DB.into());
        }
        Ok(Self { db })
    }

    pub fn list(&self) -> Result<Vec<Slot>, String> {
        let mut stmt = self
            .db
            .prepare("SELECT provider, number, label FROM slots ORDER BY seq")
            .map_err(db_error)?;
        stmt.query_map([], slot)
            .map_err(db_error)?
            .collect::<rusqlite::Result<_>>()
            .map_err(db_error)
    }

    pub fn register(
        &mut self,
        provider: &str,
        label: Option<&str>,
        request_id: &str,
    ) -> Result<Slot, String> {
        let name = display_name(provider)?;
        let key = name.to_lowercase();
        let label = label
            .filter(|s| !s.trim().is_empty())
            .map(display_name)
            .transpose()?;
        let label_key = label.as_deref().map(str::to_lowercase);
        if !(1..=128).contains(&request_id.len())
            || !request_id
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._:-".contains(&c))
            || looks_private(request_id)
        {
            return Err("Invalid registration request ID".into());
        }
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let previous = tx
            .query_row(
                "SELECT provider, number, label FROM slots WHERE request_id = ?1",
                [request_id],
                slot,
            )
            .optional()
            .map_err(db_error)?;
        if let Some(existing) = previous {
            if existing.provider.to_lowercase() != key || existing.label != label {
                return Err("Request ID already used for a different registration".into());
            }
            return Ok(existing);
        }
        let (provider, last): (String, u64) = tx.query_row(
            "SELECT provider, number FROM slots WHERE provider_key = ?1 ORDER BY number DESC LIMIT 1",
            [&key], |row| Ok((row.get(0)?, row.get(1)?))
        ).optional().map_err(db_error)?.unwrap_or((name, 0));
        let number = last + 1;
        let inserted = tx
            .execute(
                "INSERT INTO slots(request_id, provider_key, provider, number, label_key, label)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT(provider_key, label_key) DO NOTHING",
                params![request_id, key, provider, number, label_key, label],
            )
            .map_err(db_error)?;
        if inserted == 0 {
            return Err("Label already registered for this provider".into());
        }
        tx.commit().map_err(db_error)?;
        Ok(Slot {
            provider,
            number,
            label,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::{env, fs, path::PathBuf, sync::Barrier, thread};

    struct Trial(PathBuf);

    impl Trial {
        fn new(name: &str) -> Self {
            let dir = env::temp_dir().join(format!("crew-slots-{}-{name}", std::process::id()));
            fs::create_dir(&dir).unwrap();
            Self(dir.join("slots.db"))
        }
    }

    impl Drop for Trial {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
            let _ = fs::remove_dir(self.0.parent().unwrap());
        }
    }

    #[test]
    fn empty_until_registered_then_numbered_per_provider_in_registration_order() {
        let file = Trial::new("order");
        let other = Trial::new("separate");
        let mut registry = Slots::open(&file.0).unwrap();
        assert!(registry.list().unwrap().is_empty());
        assert!(Slots::read(&file.0).unwrap().is_empty());
        registry
            .register("  새  도구   AI  ", Some(" 첫   번째 "), "a")
            .unwrap();
        registry
            .register("Another Tool", Some("첫 번째"), "b")
            .unwrap();
        registry.register("새 도구 ai", None, "c").unwrap();
        drop(registry);
        Slots::open(&file.0)
            .unwrap()
            .register("새\t도구 Ai", Some(" "), "d")
            .unwrap();
        assert_eq!(
            serde_json::to_value(Slots::read(&file.0).unwrap()).unwrap(),
            json!([
                {"provider":"새 도구 AI","number":1,"label":"첫 번째"},
                {"provider":"Another Tool","number":1,"label":"첫 번째"},
                {"provider":"새 도구 AI","number":2,"label":null},
                {"provider":"새 도구 AI","number":3,"label":null}
            ])
        );
        let mut independent = Slots::open(&other.0).unwrap();
        assert!(independent.list().unwrap().is_empty());
        assert_eq!(
            independent
                .register("새 도구 ai", None, "a")
                .unwrap()
                .number,
            1
        );
    }

    #[test]
    fn replay_survives_reopen_and_rejections_leave_no_gaps() {
        let file = Trial::new("replay");
        let first = Slots::open(&file.0)
            .unwrap()
            .register("ÄBC", Some("My Name"), "01")
            .unwrap();
        let mut registry = Slots::open(&file.0).unwrap();
        assert_eq!(
            registry.register("äbc", Some(" My Name "), "01").unwrap(),
            first
        );
        assert!(registry.register("Other", Some("My Name"), "01").is_err());
        assert!(registry.register("ÄBC", None, "01").is_err());
        assert!(registry.register("äbc", Some("my  NAME"), "02").is_err());
        assert_eq!(registry.list().unwrap(), [first]);
        assert_eq!(registry.register("Äbc", None, "02").unwrap().number, 2);
    }

    #[test]
    fn concurrent_registrations_and_retries_share_one_sequence() {
        let file = Trial::new("race");
        let start = Barrier::new(8);
        thread::scope(|scope| {
            for i in 0..8 {
                let start = &start;
                let path = &file.0;
                scope.spawn(move || {
                    start.wait();
                    let mut registry = Slots::open(path).unwrap();
                    let request = format!("request-{}", i % 4);
                    registry.register("공급자", None, &request).unwrap();
                });
            }
        });
        let items = Slots::read(&file.0).unwrap();
        assert_eq!(
            items.iter().map(|s| s.number).collect::<Vec<_>>(),
            [1, 2, 3, 4]
        );
    }

    #[test]
    fn refuses_relative_missing_reads_and_foreign_databases_without_changing_them() {
        let file = Trial::new("foreign");
        assert!(Slots::read(Path::new("relative.db")).is_err());
        assert!(Slots::open(Path::new("relative.db")).is_err());
        assert!(Slots::read(&file.0).is_err());
        assert!(!file.0.exists());
        for sql in [
            "CREATE TABLE unrelated (body TEXT)",
            "PRAGMA application_id=1346585668",
        ] {
            Connection::open(&file.0)
                .unwrap()
                .execute_batch(sql)
                .unwrap();
            let before = fs::read(&file.0).unwrap();
            assert!(Slots::read(&file.0).is_err());
            assert!(Slots::open(&file.0).is_err());
            assert_eq!(fs::read(&file.0).unwrap(), before);
        }
    }

    #[test]
    fn rejects_nonpublic_input_and_invalid_request_ids_without_echoing_values() {
        let file = Trial::new("inputs");
        let mut registry = Slots::open(&file.0).unwrap();
        for invalid in [
            "test@example.com",
            "sk-fake-key",
            "Bearer abc",
            "<script>",
            &"가".repeat(65),
        ] {
            let err = registry.register(invalid, None, "test").unwrap_err();
            assert!(!err.contains(invalid));
            let err = registry
                .register("Test", Some(invalid), "test")
                .unwrap_err();
            assert!(!err.contains(invalid));
        }
        assert!(registry.register("   ", None, "test").is_err());
        for invalid in ["", " ", "id@example.com", "sk-fake-key", &"a".repeat(129)] {
            assert!(registry.register("Test", None, invalid).is_err());
        }
        assert!(registry.list().unwrap().is_empty());
    }
}
