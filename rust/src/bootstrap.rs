//! Local bootstrap. File discovery does not execute detected tools or contact a network.
pub use crate::peer_report::report;
use crate::{devices, provider, resources::valid_alias};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    env, fs,
    io::Read,
    net::{IpAddr, Ipv4Addr},
    path::Path,
};

const BUILTINS: &str = include_str!("bootstrap/providers.json");
const EXTRA: &str = "pocketcrew-tools.json";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Tool {
    id: String,
    name: String,
    executable: String,
    url: Option<String>,
    windows_url: Option<String>,
}

fn hostname() -> String {
    #[cfg(windows)]
    let name = env::var("COMPUTERNAME").ok();
    #[cfg(not(windows))]
    let name = fs::read_to_string("/etc/hostname")
        .ok()
        .or_else(|| env::var("HOSTNAME").ok())
        .or_else(|| {
            let output = std::process::Command::new("/bin/hostname").output().ok()?;
            output
                .status
                .success()
                .then(|| String::from_utf8(output.stdout).ok())?
        });
    name.filter(|s| !s.trim().is_empty() && !s.trim().chars().any(char::is_control))
        .map(|s| s.trim().chars().take(128).collect())
        .unwrap_or_else(|| env::consts::OS.to_string())
}

pub fn identity() -> Result<Value, String> {
    Ok(json!({"id":devices::installation()?, "name":hostname(),
              "os":env::consts::OS,"arch":env::consts::ARCH}))
}

fn addresses(ips: impl Iterator<Item = IpAddr>) -> Vec<Ipv4Addr> {
    let mut out: Vec<_> = ips
        .filter_map(|ip| match ip {
            IpAddr::V4(v) if !v.is_loopback() && crate::pairing::lan(ip) => Some(v),
            _ => None,
        })
        .collect();
    out.sort_unstable_by_key(|v| (v.is_link_local(), *v));
    out.dedup();
    if out.is_empty() {
        out.push(Ipv4Addr::LOCALHOST);
    }
    out
}

fn extension(path: &Path) -> Option<Vec<Tool>> {
    let meta = path.symlink_metadata().ok()?;
    if !meta.is_file() || meta.len() > 16384 {
        return None;
    }
    let mut data = Vec::new();
    fs::File::open(path)
        .ok()?
        .take(16385)
        .read_to_end(&mut data)
        .ok()?;
    if data.len() > 16384 {
        return None;
    }
    serde_json::from_slice(&data).ok()
}

fn catalog(extras: Vec<Tool>) -> Vec<Tool> {
    let mut tools: Vec<Tool> = serde_json::from_str(BUILTINS).expect("invalid embedded catalog");
    // Extensions can detect a basename only. They cannot replace a trusted adapter or supply links.
    for t in extras.into_iter().take(32) {
        if valid_alias(&t.id)
            && valid_alias(&t.executable)
            && !t.executable.contains("..")
            && !t.name.trim().is_empty()
            && t.name.len() <= 96
            && !t.name.chars().any(char::is_control)
            && t.url.is_none()
            && t.windows_url.is_none()
            && !tools.iter().any(|b| {
                b.id.eq_ignore_ascii_case(&t.id) || b.name.eq_ignore_ascii_case(t.name.trim())
            })
        {
            tools.push(t);
        }
    }
    tools
}

fn executable(path: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
    }
    #[cfg(not(unix))]
    {
        // Windows App Execution Aliases for Python can be empty Store launchers.
        fs::metadata(path).is_ok_and(|m| m.is_file() && m.len() > 0)
    }
}

fn observe(tool: Tool, home: &Path) -> Value {
    let installed = provider::locate(&tool.executable, home).is_ok_and(|p| executable(&p));
    let url = if cfg!(windows) {
        tool.windows_url.or(tool.url)
    } else {
        tool.url
    };
    let mut value = json!({"id":tool.id,"name":tool.name,"installed":installed});
    if let Some(link) = url {
        value["url"] = json!(link);
    }
    value
}

pub fn environment() -> Result<Value, String> {
    let mut value = identity()?;
    let home = env::home_dir()
        .filter(|h| h.is_absolute())
        .ok_or("No home directory")?;
    let interfaces = if_addrs::get_if_addrs().unwrap_or_default();
    let mut local = addresses(interfaces.iter().map(|i| i.ip()));
    // Ask the OS which source it would route through. UDP connect sends no data.
    // TEST-NET-1 is reserved for documentation. Never add an unlisted address.
    if let Some(IpAddr::V4(preferred)) = std::net::UdpSocket::bind((Ipv4Addr::UNSPECIFIED, 0))
        .ok()
        .and_then(|socket| {
            socket.connect((Ipv4Addr::new(192, 0, 2, 1), 9)).ok()?;
            socket.local_addr().ok().map(|a| a.ip())
        })
    {
        local.sort_by_key(|ip| *ip != preferred);
    }
    value["interfaces"] = json!(local);
    let extras = env::current_exe()
        .ok()
        .and_then(|p| extension(&p.with_file_name(EXTRA)))
        .unwrap_or_default();
    value["tools"] = Value::Array(
        catalog(extras)
            .into_iter()
            .map(|t| observe(t, &home))
            .collect(),
    );
    value["resources"] = json!({"logical_cpus":std::thread::available_parallelism().ok().map(|v|v.get()),
                               "free_bytes":fs2::available_space(&home).ok()});
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn offline_loopback_and_private_routes_only() {
        let local = addresses(
            ["::1", "127.0.0.1", "203.0.113.8"]
                .map(|s| s.parse().unwrap())
                .into_iter(),
        );
        assert_eq!(local, [Ipv4Addr::LOCALHOST]);
        let ips = [
            "169.254.1.2",
            "10.0.0.1",
            "10.0.0.1",
            "::1",
            "127.0.0.1",
            "0.0.0.0",
        ];
        assert_eq!(
            addresses(ips.map(|s| s.parse().unwrap()).into_iter()),
            [Ipv4Addr::new(10, 0, 0, 1), Ipv4Addr::new(169, 254, 1, 2)]
        );
    }
    #[test]
    fn builtins_and_extensions_are_detection_only() {
        let builtin = catalog(vec![]);
        for id in [
            "ssh", "git", "node", "docker", "python3", "codex", "claude", "agy", "grok",
        ] {
            assert_eq!(builtin.iter().filter(|t| t.id == id).count(), 1);
        }
        let extra = serde_json::from_value(json!([
          {"id":"demo","name":"Optional","executable":"demo"},
          {"id":"new","name":"bad path","executable":"../q"},
          {"id":"SSH","name":"shadow","executable":"bad"},
          {"id":"test","name":"remote","executable":"test","url":"https://example.invalid"},
          {"id":"new2","name":"bad command","executable":"foo --run"}
        ]))
        .unwrap();
        let all = catalog(extra);
        assert_eq!(all.len(), builtin.len() + 1);
        assert_eq!(all.last().unwrap().id, "demo");
        assert!(
            all.iter()
                .flat_map(|t| [&t.url, &t.windows_url])
                .flatten()
                .all(|s| s.starts_with("https://"))
        );
    }
}
