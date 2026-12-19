use pocketcrew_core::monitor::accounts;
use std::{
    env,
    io::{self, Read},
    path::PathBuf,
};
fn main() -> Result<(), String> {
    let mut args = env::args_os().skip(1);
    let action = args
        .next()
        .ok_or("expected read, ingest, capacity or sample")?;
    let path = PathBuf::from(args.next().ok_or("missing registry")?);
    if args.next().is_some() {
        return Err("unexpected arguments".into());
    }
    let mut input = vec![];
    if action != "read" {
        io::stdin()
            .take(262145)
            .read_to_end(&mut input)
            .map_err(|_| "read error")?;
        if input.len() > 262144 {
            return Err("oversized input".into());
        }
    }
    let result = match action.to_str() {
        Some("read") => accounts::read(&path),
        Some("capacity") => pocketcrew_core::distribution::record(&path, &input),
        Some("ingest") => accounts::ingest(
            &path,
            serde_json::from_slice(&input).map_err(|_| "invalid observation")?,
        ),
        Some("sample") => accounts::sample(
            &path,
            serde_json::from_slice(&input).map_err(|_| "invalid sample")?,
        ),
        _ => return Err("unknown operation".into()),
    }?;
    println!("{result}");
    Ok(())
}
