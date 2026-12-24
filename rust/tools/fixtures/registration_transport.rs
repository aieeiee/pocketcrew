//! Offline registration test double. No network, subprocesses, or OS credentials.
use std::{
    env, fs,
    io::{self, Read, Write},
    process,
};

fn main() {
    let base = env::current_exe().unwrap().parent().unwrap().to_owned();
    assert_eq!(
        env::var_os("CREW_ENROLLMENT_TEST").unwrap(),
        base.as_os_str()
    );
    let args: Vec<_> = env::args().collect();
    let i = args.iter().position(|a| a == "--").unwrap();
    let route = &args[i + 1];
    let cmd = &args[i + 2];
    let mut body = Vec::new();
    io::stdin().take(2048).read_to_end(&mut body).unwrap();
    if route == "offline.invalid" {
        process::exit(255);
    }
    let installed = base.join("installed");
    if args.last().is_some_and(|s| s == "node") {
        if route != "setup.invalid" || !installed.exists() {
            process::exit(127);
        }
        let id = if base.join("replaced").exists() {
            "b"
        } else {
            "a"
        }
        .repeat(32);
        let header = std::str::from_utf8(&body[4..]).unwrap();
        assert!(header.contains("inventory"));
        let version = header.split('"').nth(1).unwrap();
        println!(
            r#"{{"version":"{version}","result":{{"Ok":{{"id":"{id}","name":"Fixture Mac","os":"macos","arch":"aarch64","providers":[],"sessions":[]}}}}}}"#
        );
    } else if cmd.contains("os.link(") {
        assert!(route == "setup.invalid" || route == "lost.invalid");
        let frame = body.strip_prefix(b"macos-arm64\n").unwrap();
        assert_eq!(&frame[32..], b"fixture");
        fs::OpenOptions::new()
            .append(true)
            .create(true)
            .open(base.join("uploads"))
            .unwrap()
            .write_all(b"1")
            .unwrap();
        if route == "lost.invalid" {
            println!("bad receipt");
            return;
        }
        fs::write(installed, b"ok").unwrap();
        for b in &frame[..32] {
            print!("{b:02x}");
        }
        println!();
    } else {
        assert!(cmd.contains("uname"));
        match route.as_str() {
            "setup.invalid" if installed.exists() => println!("present"),
            "setup.invalid" | "lost.invalid" => println!("Darwin\narm64"),
            "old.invalid" => println!("present"),
            "python.invalid" => println!("missing-python"),
            "arch.invalid" => println!("Linux\narm64"),
            "broken.invalid" => println!("unexpected banner"),
            _ => process::exit(1),
        }
    }
}
