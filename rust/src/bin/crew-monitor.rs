use pocketcrew_core::monitor;
use std::{env, path::PathBuf};

fn main() -> Result<(), String> {
    let mut args = env::args_os().skip(1);
    let usage = "crew-monitor <collect|read|watch|history|guardian> --slots <absolute slots.db>";
    let action = args.next().ok_or(usage)?;
    if args.next().as_deref() != Some(std::ffi::OsStr::new("--slots")) {
        return Err(usage.into());
    }
    let path = PathBuf::from(args.next().ok_or(usage)?);
    if !path.is_absolute() || !path.is_file() || args.next().is_some() {
        return Err(usage.into());
    }
    match action.to_str() {
        Some("guardian") => {
            use std::io::Read;
            let mut data = Vec::new();
            std::io::stdin()
                .take(16385)
                .read_to_end(&mut data)
                .map_err(|_| "invalid input")?;
            if data.len() > 16384 {
                return Err("input too large".into());
            }
            monitor::guardian::submit(&path, &data)?;
            println!("queued");
        }
        Some("collect") => println!("{}", monitor::collect(&path, true)?),
        Some("watch") => return monitor::watch(&path),
        Some("read") => println!("{}", monitor::read(&path)),
        Some("history") => println!("{}", monitor::archive(&path)?),
        _ => return Err(usage.into()),
    }
    Ok(())
}
