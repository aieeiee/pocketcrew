use pocketcrew_core::journal::Journal;
use serde_json::json;
use std::{env, path::Path};

fn main() -> Result<(), String> {
    let args: Vec<String> = env::args().skip(1).collect();
    let usage = "crew-owner scan <absolute-repo> <full-branch-ref> [offset] | crew-owner <absolute-db> status | agy_resources | pressure [offset] | events [offset] | revoke <expected-epoch> <reason>";
    let (db, rest) = args.split_first().ok_or(usage)?;
    if db == "scan" {
        let (repo, base, offset) = match rest {
            [r, b] => (r, b, 0),
            [r, b, n] => (r, b, n.parse::<u64>().map_err(|_| usage)?),
            _ => return Err(usage.into()),
        };
        let view = pocketcrew_core::pressure::snapshot(Path::new(repo), base, offset)?;
        println!(
            "{}",
            serde_json::to_string_pretty(&view).map_err(|e| e.to_string())?
        );
        return Ok(());
    }
    let (op, input) = match rest {
        [op] if matches!(
            op.as_str(),
            "status" | "agy_resources" | "events" | "pressure"
        ) =>
        {
            (op.as_str(), json!({}))
        }
        [op, n] if matches!(op.as_str(), "events" | "pressure") => (
            op.as_str(),
            json!({"offset":n.parse::<u64>().map_err(|_|usage)?}),
        ),
        [op, n, reason] if op == "revoke" => {
            let epoch = n.parse::<u64>().map_err(|_| usage)?;
            (
                "owner_revoke",
                json!({"expected_epoch":epoch,"reason":reason,"request_id":format!("revoke-{epoch}")}),
            )
        }
        _ => return Err(usage.into()),
    };
    if !Path::new(db).is_file() {
        return Err("desk not found".into());
    }
    let result = Journal::open(Path::new(db), "operator", "owner", 300)?.call(op, &input)?;
    println!(
        "{}",
        serde_json::to_string_pretty(&result).map_err(|e| e.to_string())?
    );
    Ok(())
}
