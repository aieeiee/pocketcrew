mod agy_collect;
use agy_collect::{Options, USAGE};
use std::{env, thread};

fn main() -> Result<(), String> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    if args == ["--help"] {
        println!("{USAGE}");
        return Ok(());
    }
    let opts = Options::parse(args)?;
    loop {
        match pocketcrew_core::resources::refresh(&opts.db, &opts.account, || opts.collect()) {
            Ok(snapshot) => println!("{snapshot}"),
            Err(error) if opts.watch.is_some() => eprintln!("refresh failed: {error}"),
            Err(error) => return Err(error),
        }
        let Some(interval) = opts.watch else {
            return Ok(());
        };
        thread::sleep(interval);
    }
}
