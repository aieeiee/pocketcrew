use pocketcrew_core::{
    bootstrap,
    pairing::{self, Pairing},
    slots::Slots,
};
use std::{
    env,
    io::{self, BufRead, Write},
    path::PathBuf,
    thread,
    time::{Duration, Instant},
};

fn input() -> Result<String, String> {
    use std::io::Read;
    let mut line = String::new();
    io::stdin()
        .lock()
        .take(200)
        .read_line(&mut line)
        .map_err(|_| "input unavailable")?;
    if !line.ends_with('\n') {
        return Err("incomplete pairing input".into());
    }
    Ok(line.trim().to_string())
}

fn main() -> Result<(), String> {
    let mut args = env::args().skip(1);
    let usage = "crew-pair <offer|join> <absolute slots.db> [local IPv4 for offer]";
    let mode = args.next().ok_or(usage)?;
    let path = PathBuf::from(args.next().ok_or(usage)?);
    let addr = match mode.as_str() {
        "offer" => Some(args.next().ok_or(usage)?.parse().map_err(|_| usage)?),
        "join" => None,
        _ => return Err(usage.into()),
    };
    if args.next().is_some() || !path.is_absolute() {
        return Err(usage.into());
    }
    std::fs::create_dir_all(path.parent().ok_or(usage)?).map_err(|_| "directory unavailable")?;
    drop(Slots::open(&path).map_err(|_| "registry unavailable")?);
    let pair = Pairing::persistent(&path)?;
    let local = bootstrap::identity()?;
    println!("{}", local["id"].as_str().ok_or("no identity")?);
    io::stdout().flush().map_err(|_| "pipe closed")?;
    let expected = input()?;
    if expected.len() != 32
        || !expected.bytes().all(|b| b.is_ascii_hexdigit())
        || expected == local["id"]
    {
        return Err("invalid remote identity".into());
    }
    let saved = || -> Result<bool, String> {
        Ok(pairing::saved(&path)?.iter().any(|r| {
            r["id"] == expected && r["role"] == if addr.is_some() { "lead" } else { "guest" }
        }))
    };
    if saved()? {
        println!("saved");
        return Ok(());
    }
    if let Some(ip) = addr {
        println!("{}", pair.invite(ip)?);
        io::stdout().flush().map_err(|_| "pipe closed")?;
    } else {
        pair.join_saved_expected(&input()?, &expected)?;
    }
    let deadline = Instant::now() + Duration::from_secs(175);
    let mut decided = false;
    while Instant::now() < deadline {
        if saved()? {
            thread::sleep(Duration::from_millis(800));
            println!("saved");
            return Ok(());
        }
        let s = pair.status();
        if matches!(s["phase"].as_str(), Some("error" | "expired" | "rejected")) {
            return Err("pairing failed".into());
        }
        if !decided && addr.is_some() && s["phase"] == "pending" {
            let approve = s["peer"]["id"] == expected && s["remember"] == true;
            pair.decide_saved(s["request"].as_str().ok_or("invalid request")?, approve)?;
            if !approve {
                return Err("unexpected device".into());
            }
            decided = true;
        }
        thread::sleep(Duration::from_millis(150));
    }
    Err("pairing timed out".into())
}
