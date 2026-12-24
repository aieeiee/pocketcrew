use serde_json::{Value, json};
use std::{
    env,
    path::Path,
    sync::Mutex,
    time::{Duration, Instant},
};

#[derive(Clone, Copy)]
pub(crate) struct Limits {
    enforced: bool,
    pub(crate) memory: u64,
    pub(crate) disk: u64,
    pub(crate) cpu: u64,
}

pub(crate) fn configured(key: &str, default: u64) -> Result<u64, String> {
    match env::var(key) {
        Err(env::VarError::NotPresent) => Ok(default),
        Ok(value) => value.parse().map_err(|_| "capacity_invalid_policy".into()),
        Err(_) => Err("capacity_invalid_policy".into()),
    }
}

impl Limits {
    pub(crate) fn read() -> Result<Self, String> {
        let enforced = configured("CREW_CAPACITY_ENFORCE", 0)?;
        let cpu = configured("CREW_MAX_CPU_PERCENT", 95)?;
        if enforced > 1 || !(1..=100).contains(&cpu) {
            return Err("capacity_invalid_policy".into());
        }
        let bytes = |name, default| {
            configured(name, default)?
                .checked_mul(1048576)
                .ok_or_else(|| String::from("capacity_invalid_policy"))
        };
        Ok(Self {
            enforced: enforced == 1,
            memory: bytes("CREW_MIN_MEMORY_MIB", 1024)?,
            disk: bytes("CREW_MIN_DISK_MIB", 2048)?,
            cpu,
        })
    }
}

#[derive(Clone, Copy)]
struct Times {
    idle: u64,
    total: u64,
}

fn percent(first: Times, last: Times) -> Option<u64> {
    let total = last.total.checked_sub(first.total)?;
    let idle = last.idle.checked_sub(first.idle)?;
    let active = total.checked_sub(idle)?;
    active.checked_mul(100)?.checked_div(total)
}

#[cfg(windows)]
mod host {
    use super::Times;
    #[repr(C)]
    #[derive(Default)]
    struct Performance {
        size: u32,
        commit: usize,
        limit: usize,
        peak: usize,
        physical: usize,
        available: usize,
        cache: usize,
        kernel: usize,
        paged: usize,
        nonpaged: usize,
        page_size: usize,
        handles: u32,
        processes: u32,
        threads: u32,
    }
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetSystemTimes(idle: *mut u64, kernel: *mut u64, user: *mut u64) -> i32;
    }
    #[link(name = "psapi")]
    unsafe extern "system" {
        fn GetPerformanceInfo(info: *mut Performance, size: u32) -> i32;
    }
    pub(super) fn times() -> Option<Times> {
        let (mut idle, mut kernel, mut user) = (0, 0, 0);
        if unsafe { GetSystemTimes(&mut idle, &mut kernel, &mut user) } == 0 {
            return None;
        }
        Some(Times {
            idle,
            total: kernel.checked_add(user)?,
        })
    }
    pub(super) fn memory() -> Option<super::Memory> {
        let mut info = Performance::default();
        if unsafe { GetPerformanceInfo(&mut info, std::mem::size_of::<Performance>() as u32) } == 0
            || info.page_size == 0
        {
            return None;
        }
        let bytes = |pages: usize| (pages as u64).checked_mul(info.page_size as u64);
        Some(super::Memory {
            available: bytes(info.available)?,
            commit_remaining: bytes(info.limit.saturating_sub(info.commit)),
            paged_pool: bytes(info.paged),
            nonpaged_pool: bytes(info.nonpaged),
        })
    }
}

#[cfg(target_os = "linux")]
mod host {
    use super::Times;
    pub(super) fn times() -> Option<Times> {
        let input = std::fs::read_to_string("/proc/stat").ok()?;
        let mut fields = input.lines().next()?.split_whitespace();
        if fields.next()? != "cpu" {
            return None;
        }
        let mut values = [0u64; 8];
        for value in &mut values {
            *value = fields.next()?.parse().ok()?
        }
        Some(Times {
            idle: values[3].checked_add(values[4])?,
            total: values.into_iter().try_fold(0u64, u64::checked_add)?,
        })
    }
    pub(super) fn memory() -> Option<super::Memory> {
        let input = std::fs::read_to_string("/proc/meminfo").ok()?;
        let free = input
            .lines()
            .find_map(|line| line.strip_prefix("MemAvailable:"))?
            .split_whitespace()
            .next()?
            .parse::<u64>()
            .ok()?;
        Some(super::Memory {
            available: free.checked_mul(1024)?,
            ..Default::default()
        })
    }
}

#[cfg(target_os = "macos")]
mod host {
    use super::Times;
    unsafe extern "C" {
        fn mach_host_self() -> u32;
        static mach_task_self_: u32;
        fn mach_port_deallocate(task: u32, port: u32) -> i32;
        fn host_statistics(host: u32, flavor: i32, info: *mut u32, count: *mut u32) -> i32;
        fn host_statistics64(host: u32, flavor: i32, info: *mut u64, count: *mut u32) -> i32;
        fn host_page_size(host: u32, page_size: *mut usize) -> i32;
    }
    pub(super) fn times() -> Option<Times> {
        let mut ticks = [0u32; 4];
        let mut count = 4;
        let status = unsafe {
            let port = mach_host_self();
            let status = host_statistics(port, 3, ticks.as_mut_ptr(), &mut count);
            mach_port_deallocate(mach_task_self_, port);
            status
        };
        (status == 0 && count == 4).then(|| Times {
            idle: ticks[2] as u64,
            total: ticks.into_iter().map(u64::from).sum(),
        })
    }
    pub(super) fn memory() -> Option<super::Memory> {
        let mut values = [0u64; 32];
        let mut count = 64;
        let mut page_size = 0usize;
        let status = unsafe {
            let port = mach_host_self();
            let status = host_page_size(port, &mut page_size) == 0
                && host_statistics64(port, 4, values.as_mut_ptr(), &mut count) == 0;
            mach_port_deallocate(mach_task_self_, port);
            status
        };
        if !status || count < 4 || page_size == 0 {
            return None;
        }
        let free = values[0] as u32 as u64;
        let inactive = values[1] as u32 as u64;
        Some(super::Memory {
            available: (free + inactive).checked_mul(page_size as u64)?,
            ..Default::default()
        })
    }
}

#[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
mod host {
    pub(super) fn times() -> Option<super::Times> {
        None
    }
    pub(super) fn memory() -> Option<super::Memory> {
        None
    }
}

#[derive(Clone, Copy, Default)]
struct Memory {
    available: u64,
    commit_remaining: Option<u64>,
    paged_pool: Option<u64>,
    nonpaged_pool: Option<u64>,
}

fn cpu() -> Option<u64> {
    static RECENT: Mutex<Option<(Instant, u64)>> = Mutex::new(None);
    let mut recent = RECENT.lock().ok()?;
    if let Some((at, value)) = *recent
        && at.elapsed() < Duration::from_secs(2)
    {
        return Some(value);
    }
    let start = Instant::now();
    let first = host::times()?;
    std::thread::sleep(Duration::from_millis(125));
    let middle = host::times()?;
    std::thread::sleep(Duration::from_millis(125));
    let last = host::times()?;
    if start.elapsed() > Duration::from_secs(2) {
        return None;
    }
    let value = percent(first, middle)?.min(percent(middle, last)?);
    *recent = Some((Instant::now(), value));
    Some(value)
}

#[derive(Default)]
pub struct Observation {
    baseline: Option<(Instant, Times)>,
    recent: Option<u64>,
}

impl Observation {
    pub fn start() -> Self {
        let mut observation = Self::default();
        observation.record(Instant::now(), host::times());
        observation
    }

    fn record(&mut self, now: Instant, times: Option<Times>) -> Option<u64> {
        let Some(current) = times else {
            *self = Self::default();
            return None;
        };
        if let Some((at, first)) = self.baseline {
            let elapsed = now.saturating_duration_since(at);
            if elapsed < Duration::from_millis(250) {
                return self.recent;
            }
            self.recent = if elapsed <= Duration::from_secs(5) {
                percent(first, current)
            } else {
                None
            };
        }
        self.baseline = Some((now, current));
        self.recent
    }

    pub fn summary(&mut self, registry: &Path) -> Value {
        let cpu = self.record(Instant::now(), host::times());
        report(Sample::read(registry, None, None, cpu))
    }
}

struct Sample {
    cpu: Option<u64>,
    memory: Option<Memory>,
    volumes: Vec<(&'static str, Option<u64>)>,
}

impl Sample {
    fn read(registry: &Path, desk: Option<&Path>, repo: Option<&Path>, cpu: Option<u64>) -> Self {
        let memory = host::memory();
        let scratch = env::temp_dir();
        let home = env::home_dir();
        let mut paths = vec![
            ("registry", registry.parent()),
            ("temp", Some(scratch.as_path())),
            ("home", home.as_deref()),
        ];
        if let Some(path) = desk {
            paths.push(("desk", path.parent()))
        }
        if let Some(path) = repo {
            paths.push(("repository", Some(path)))
        }
        let volumes = paths
            .into_iter()
            .map(|(target, path)| (target, path.and_then(|p| fs2::available_space(p).ok())))
            .collect();
        Self {
            cpu,
            memory,
            volumes,
        }
    }
    fn reason(&self, limits: Limits) -> Option<&'static str> {
        if self
            .volumes
            .iter()
            .any(|(_, space)| space.is_some_and(|n| n < limits.disk))
        {
            return Some("capacity_disk");
        }
        if let Some(memory) = self.memory {
            if memory.available < limits.memory {
                return Some("capacity_memory");
            }
            if memory.commit_remaining.is_some_and(|n| n < limits.memory) {
                return Some("capacity_commit");
            }
        }
        if self.cpu.is_some_and(|n| n >= limits.cpu) {
            return Some("capacity_cpu");
        }
        if self.cpu.is_none()
            || self.memory.is_none()
            || self.volumes.iter().any(|(_, space)| space.is_none())
        {
            return Some("capacity_unknown");
        }
        None
    }
}

pub fn summary(registry: &Path) -> Value {
    report(Sample::read(registry, None, None, cpu()))
}

fn report(sample: Sample) -> Value {
    let (enforced, reason) = match Limits::read() {
        Ok(limits) => (limits.enforced, sample.reason(limits)),
        Err(_) => (true, Some("capacity_invalid_policy")),
    };
    let volumes: Vec<_> = sample
        .volumes
        .iter()
        .map(|(target, free)| json!({"target":target,"free_bytes":free}))
        .collect();
    json!({"sampled_at":crate::control::now(),"cpu_percent":sample.cpu,"available_memory_bytes":sample.memory.map(|m|m.available),
        "commit_remaining_bytes":sample.memory.and_then(|m|m.commit_remaining),"paged_pool_bytes":sample.memory.and_then(|m|m.paged_pool),
        "nonpaged_pool_bytes":sample.memory.and_then(|m|m.nonpaged_pool),"volumes":volumes,
        "state":if reason.is_none(){"normal"}else if enforced{"hold"}else{"warning"},
        "reason":reason,"enforced":enforced,"allowed":!enforced||reason.is_none()})
}

pub fn admit(registry: &Path) -> Result<(), String> {
    admit_work(registry, None, None)
}

pub(crate) fn admit_work(
    registry: &Path,
    desk: Option<&Path>,
    repo: Option<&Path>,
) -> Result<(), String> {
    let limits = Limits::read()?;
    if limits.enforced
        && let Some(reason) = Sample::read(registry, desk, repo, cpu()).reason(limits)
    {
        return Err(reason.into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn observation_uses_request_intervals_and_discards_stale_or_failed_samples() {
        let mut observation = Observation::default();
        let start = Instant::now();
        let mut read = |ms, total, idle| {
            observation.record(
                start + Duration::from_millis(ms),
                Some(Times { total, idle }),
            )
        };
        assert_eq!(read(0, 100, 10), None);
        assert_eq!(read(249, 150, 15), None);
        assert_eq!(read(250, 200, 15), Some(95));
        assert_eq!(read(300, 250, 65), Some(95));
        assert_eq!(read(5250, 300, 65), Some(50));
        assert_eq!(read(10251, 400, 65), None);
        assert_eq!(read(10501, 500, 65), Some(100));
        assert_eq!(read(10751, 0, 0), None);
        assert_eq!(read(11001, 100, 5), Some(95));
        assert_eq!(observation.record(Instant::now(), None), None);
        assert!(observation.baseline.is_none());
    }

    #[test]
    fn cpu_requires_valid_deltas() {
        let prev = Times {
            total: 100,
            idle: 50,
        };
        assert_eq!(
            percent(
                prev,
                Times {
                    total: 150,
                    idle: 60
                }
            ),
            Some(80)
        );
        assert_eq!(percent(prev, prev), None);
        assert_eq!(
            percent(
                prev,
                Times {
                    total: 120,
                    idle: 80
                }
            ),
            None
        );
        assert_eq!(
            percent(
                prev,
                Times {
                    total: 90,
                    idle: 40
                }
            ),
            None
        );
    }
    #[test]
    fn each_target_matters_and_unknown_does_not_grant_capacity() {
        let limits = Limits {
            enforced: true,
            memory: 4,
            disk: 3,
            cpu: 95,
        };
        let mut sample = Sample {
            cpu: Some(94),
            memory: Some(Memory {
                available: 4,
                ..Default::default()
            }),
            volumes: vec![("repository", Some(5)), ("temp", Some(3))],
        };
        assert_eq!(sample.reason(limits), None);
        sample.volumes[1].1 = Some(2);
        assert_eq!(sample.reason(limits), Some("capacity_disk"));
        sample.volumes[1].1 = None;
        assert_eq!(sample.reason(limits), Some("capacity_unknown"));
        sample.volumes[1].1 = Some(4);
        sample.memory.as_mut().unwrap().available = 3;
        assert_eq!(sample.reason(limits), Some("capacity_memory"));
        sample.memory.as_mut().unwrap().available = 8;
        sample.memory.as_mut().unwrap().commit_remaining = Some(3);
        assert_eq!(sample.reason(limits), Some("capacity_commit"));
        sample.memory.as_mut().unwrap().commit_remaining = Some(10);
        sample.cpu = Some(95);
        assert_eq!(sample.reason(limits), Some("capacity_cpu"));
        sample.cpu = None;
        assert_eq!(sample.reason(limits), Some("capacity_unknown"));
    }
    #[test]
    fn public_sample_omits_paths() {
        let sample = summary(&env::temp_dir().join("private-registry.db"));
        assert!(!sample.to_string().contains("private-registry"));
        assert!(sample["volumes"].as_array().is_some_and(|v| v.len() == 3));
        #[cfg(windows)]
        assert!(
            sample["available_memory_bytes"].is_u64() && sample["commit_remaining_bytes"].is_u64()
        );
    }
}
