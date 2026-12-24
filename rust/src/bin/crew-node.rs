use std::{env, error::Error, io::Read};

fn main() -> Result<(), Box<dyn Error>> {
    let port: u16 = env::var("CREW_PORT")
        .unwrap_or_else(|_| "8788".into())
        .parse()?;
    let mut body = String::new();
    std::io::stdin().take(65537).read_to_string(&mut body)?;
    let action: serde_json::Value = serde_json::from_str(&body)?;
    let bytes = serde_json::to_vec(&action)?;
    let mut answer = ureq::post(format!("http://127.0.0.1:{port}/action"))
        .header(
            "Authorization",
            format!("Bearer {}", env::var("CREW_TOKEN")?),
        )
        .header("Content-Type", "application/json")
        .config()
        .http_status_as_error(false)
        .max_redirects(0)
        .build()
        .send(bytes.as_slice())?;
    println!("{}", answer.body_mut().read_to_string()?);
    if !answer.status().is_success() {
        std::process::exit(1)
    }
    Ok(())
}
