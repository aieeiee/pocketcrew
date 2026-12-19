use super::{Session, process_driver, process_row};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::ptr::null_mut;
use windows_sys::Win32::{
    Foundation::{HANDLE, INVALID_HANDLE_VALUE},
    Security::{
        EqualSid, GetTokenInformation, SECURITY_MAX_SID_SIZE, TOKEN_QUERY, TOKEN_USER, TokenUser,
    },
    System::{
        Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW,
            TH32CS_SNAPPROCESS,
        },
        Threading::{
            GetCurrentProcess, OpenProcess, OpenProcessToken, PROCESS_QUERY_LIMITED_INFORMATION,
        },
    },
};

fn owned(handle: HANDLE) -> Option<OwnedHandle> {
    if handle.is_null() || handle == INVALID_HANDLE_VALUE {
        return None;
    }
    Some(unsafe { OwnedHandle::from_raw_handle(handle) })
}

#[repr(C)]
struct User {
    token: TOKEN_USER,
    sid: [u8; SECURITY_MAX_SID_SIZE as usize],
}

impl User {
    fn read(process: HANDLE) -> Option<Box<Self>> {
        let mut raw = null_mut();
        if unsafe { OpenProcessToken(process, TOKEN_QUERY, &mut raw) } == 0 {
            return None;
        }
        let token = owned(raw)?;
        let mut user = Box::new(Self {
            token: TOKEN_USER::default(),
            sid: [0; SECURITY_MAX_SID_SIZE as usize],
        });
        let mut size = 0;
        let ok = unsafe {
            GetTokenInformation(
                token.as_raw_handle(),
                TokenUser,
                (&raw mut *user).cast(),
                size_of::<Self>() as u32,
                &mut size,
            )
        };
        (ok != 0).then_some(user)
    }

    fn owns(&self, pid: u32) -> bool {
        let Some(process) =
            owned(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) })
        else {
            return false;
        };
        Self::read(process.as_raw_handle()).is_some_and(|other| unsafe {
            EqualSid(self.token.User.Sid, other.token.User.Sid) != 0
        })
    }
}

fn row(entry: &PROCESSENTRY32W, owner: &User) -> Option<Session> {
    let pid = entry.th32ProcessID;
    let end = entry.szExeFile.iter().position(|&c| c == 0)?;
    if pid == 0 {
        return None;
    }
    let name = String::from_utf16(&entry.szExeFile[..end])
        .ok()?
        .to_ascii_lowercase();
    let driver = process_driver(&name)?;
    owner.owns(pid).then(|| process_row(pid, driver))
}

pub(super) fn process_sample() -> Vec<Session> {
    let Some(owner) = User::read(unsafe { GetCurrentProcess() }) else {
        return vec![];
    };
    let Some(snapshot) = owned(unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }) else {
        return vec![];
    };
    let mut entry = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    let mut rows = Vec::new();
    let mut found = unsafe { Process32FirstW(snapshot.as_raw_handle(), &mut entry) };
    while found != 0 {
        if let Some(session) = row(&entry, &owner) {
            rows.push(session);
            if rows.len() == 64 {
                break;
            }
        }
        found = unsafe { Process32NextW(snapshot.as_raw_handle(), &mut entry) };
    }
    rows
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timed_out_probe_releases_its_directory() {
        use std::time::{Duration, Instant};
        if std::env::var_os("CREW_WAITING_PROBE_TEST").is_some() {
            std::fs::write("started", []).unwrap();
            std::thread::sleep(Duration::from_secs(30));
            return;
        }
        let dir = std::env::temp_dir().join(format!(
            "crew-timeout-{}-{}",
            std::process::id(),
            crate::control::now()
        ));
        std::fs::create_dir(&dir).unwrap();
        let mut cmd = std::process::Command::new(std::env::current_exe().unwrap());
        cmd.current_dir(&dir)
            .env("CREW_WAITING_PROBE_TEST", "1")
            .arg("timed_out_probe_releases_its_directory");
        let start = Instant::now();
        assert!(super::super::capture_with_timeout(cmd, Duration::from_secs(2)).is_none());
        assert!(start.elapsed() < Duration::from_secs(6));
        std::fs::remove_file(dir.join("started")).unwrap();
        while let Err(error) = std::fs::remove_dir(&dir) {
            assert!(start.elapsed() < Duration::from_secs(7), "{error}");
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    #[test]
    fn repeated_samples_release_handles() {
        if std::env::var_os("CREW_NATIVE_SAMPLE_TEST").is_none() {
            let dir = std::env::temp_dir().join(format!(
                "crew-sample-{}-{}",
                std::process::id(),
                crate::control::now()
            ));
            std::fs::create_dir(&dir).unwrap();
            let exe = dir.join("agy.exe");
            std::fs::copy(std::env::current_exe().unwrap(), &exe).unwrap();
            let result = std::process::Command::new(&exe)
                .current_dir(&dir)
                .env("CREW_NATIVE_SAMPLE_TEST", "1")
                .args(["repeated_samples_release_handles", "--nocapture"])
                .stdout(std::fs::File::create(dir.join("lead.log")).unwrap())
                .stderr(std::fs::File::create(dir.join("lead.err")).unwrap())
                .status()
                .unwrap();
            let log = std::fs::read_to_string(dir.join("lead.log")).unwrap();
            let err = std::fs::read_to_string(dir.join("lead.err")).unwrap();
            for file in ["lead.log", "lead.err", "agy.exe"] {
                std::fs::remove_file(dir.join(file)).unwrap();
            }
            std::fs::remove_dir(dir).unwrap();
            assert!(result.success() && log.contains("1 passed"), "{log} {err}");
            return;
        }
        let count = || {
            let mut n = 0;
            assert_ne!(
                unsafe {
                    windows_sys::Win32::System::Threading::GetProcessHandleCount(
                        GetCurrentProcess(),
                        &mut n,
                    )
                },
                0
            );
            n
        };
        let id = format!("pid:{}", std::process::id());
        let before = count();
        for _ in 0..32 {
            let rows = process_sample();
            assert!(rows.len() <= 64);
            assert!(rows.iter().any(|r| r.driver == "agy"
                && r.id == id
                && r.state == "process"
                && r.profile.is_none()));
        }
        assert!(count() <= before + 2);
    }

    #[test]
    fn windows_owner_and_driver_filter() {
        let me = User::read(unsafe { GetCurrentProcess() }).unwrap();
        assert!(me.owns(std::process::id()));
        assert!(!me.owns(0));
        for (name, expected) in [
            ("CoDeX.exe", Some("codex")),
            ("Claude.EXE", Some("claude")),
            ("AGY.exe", Some("agy")),
            ("grok.exe", Some("grok")),
            ("pwsh.exe", None),
            ("myagy.exe", None),
            ("node.exe", None),
        ] {
            let mut entry = PROCESSENTRY32W {
                th32ProcessID: std::process::id(),
                ..Default::default()
            };
            for (out, ch) in entry.szExeFile.iter_mut().zip(name.encode_utf16()) {
                *out = ch;
            }
            let result = row(&entry, &me);
            assert_eq!(result.as_ref().map(|s| s.driver.as_str()), expected);
            entry.th32ProcessID = 0;
            assert!(row(&entry, &me).is_none());
        }
    }
}
