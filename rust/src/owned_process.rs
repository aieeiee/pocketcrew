use std::io;
use std::process::{Child, Command};

pub struct Scope {
    #[cfg(windows)]
    _job: std::os::windows::io::OwnedHandle,
}

pub trait ScopedCommand {
    fn spawn_scoped(&mut self) -> io::Result<(Child, Scope)>;
}

#[cfg(not(windows))]
impl ScopedCommand for Command {
    fn spawn_scoped(&mut self) -> io::Result<(Child, Scope)> {
        Ok((self.spawn()?, Scope {}))
    }
}

#[cfg(windows)]
mod windows {
    use super::*;
    use std::os::windows::{
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
        process::CommandExt,
    };
    use std::ptr::null;
    use windows_sys::Win32::{
        Foundation::{HANDLE, INVALID_HANDLE_VALUE},
        System::{Diagnostics::ToolHelp::*, JobObjects::*, Threading::*},
    };

    fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
        if handle.is_null() || handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }
        Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
    }

    fn job() -> io::Result<OwnedHandle> {
        let job = owned(unsafe { CreateJobObjectW(null(), null()) })?;
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if unsafe {
            SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&raw const limits).cast(),
                size_of_val(&limits) as u32,
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(job)
    }

    fn attach(job: &OwnedHandle, child: &Child) -> io::Result<()> {
        if unsafe { AssignProcessToJobObject(job.as_raw_handle(), child.as_raw_handle()) } == 0 {
            return Err(io::Error::last_os_error());
        }
        let threads = owned(unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0) })?;
        let mut entry = THREADENTRY32 {
            dwSize: size_of::<THREADENTRY32>() as u32,
            ..Default::default()
        };
        let mut found = unsafe { Thread32First(threads.as_raw_handle(), &mut entry) };
        while found != 0 {
            if entry.th32OwnerProcessID == child.id() {
                let thread = owned(unsafe {
                    OpenThread(
                        THREAD_SUSPEND_RESUME | THREAD_QUERY_LIMITED_INFORMATION,
                        0,
                        entry.th32ThreadID,
                    )
                })?;
                if unsafe { GetProcessIdOfThread(thread.as_raw_handle()) } != child.id() {
                    return Err(io::Error::other("thread owner changed"));
                }
                if unsafe { ResumeThread(thread.as_raw_handle()) } != 1 {
                    return Err(io::Error::other("cannot start scoped process"));
                }
                return Ok(());
            }
            found = unsafe { Thread32Next(threads.as_raw_handle(), &mut entry) };
        }
        Err(io::Error::other("missing primary thread"))
    }

    impl ScopedCommand for Command {
        fn spawn_scoped(&mut self) -> io::Result<(Child, Scope)> {
            let job = job()?;
            let mut child = self
                .creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED)
                .spawn()?;
            if let Err(error) = attach(&job, &child) {
                drop(job);
                if child.kill().is_ok() {
                    let _ = child.wait();
                }
                return Err(error);
            }
            Ok((child, Scope { _job: job }))
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use std::process::Stdio;
        use std::time::Duration;
        use windows_sys::Win32::Foundation::{WAIT_OBJECT_0, WAIT_TIMEOUT};

        fn fixture(mode: &str) -> Command {
            let mut cmd = Command::new(std::env::current_exe().unwrap());
            cmd.args([
                "--exact",
                "owned_process::windows::tests::owned_tree",
                "--nocapture",
            ])
            .env("POCKETCREW_TEST_ROLE", mode)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
            cmd
        }

        #[test]
        fn owned_tree() {
            match std::env::var("POCKETCREW_TEST_ROLE").as_deref() {
                Ok("leaf") => return std::thread::sleep(Duration::from_secs(20)),
                Ok("root") => {
                    let mut leaf = fixture("leaf").spawn().unwrap();
                    assert!(leaf.try_wait().unwrap().is_none());
                    println!("leaf={}", leaf.id());
                    return;
                }
                _ => {}
            }
            let (mut sibling, _sibling_scope) = fixture("leaf").spawn_scoped().unwrap();
            let (mut root, scope) = fixture("root")
                .stdout(Stdio::piped())
                .spawn_scoped()
                .unwrap();
            use std::io::BufRead;
            let mut pipe = root.stdout.take().unwrap();
            let id = io::BufReader::new(&mut pipe)
                .lines()
                .map_while(Result::ok)
                .find_map(|line| line.split_once("leaf=")?.1.trim().parse::<u32>().ok())
                .unwrap();
            assert!(root.wait().unwrap().success());
            let leaf = owned(unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, id) }).unwrap();
            assert_eq!(
                unsafe { WaitForSingleObject(leaf.as_raw_handle(), 0) },
                WAIT_TIMEOUT
            );
            drop(scope);
            assert_eq!(
                unsafe { WaitForSingleObject(leaf.as_raw_handle(), 3000) },
                WAIT_OBJECT_0
            );
            assert!(sibling.try_wait().unwrap().is_none());
            drop(_sibling_scope);
            assert_eq!(
                unsafe { WaitForSingleObject(sibling.as_raw_handle(), 3000) },
                WAIT_OBJECT_0
            );
            sibling.wait().unwrap();
        }
    }
}
