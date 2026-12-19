//! Trusted repository only. Review and authorization belong to the caller.
//! Unreferenced candidates must be re-staged and reviewed again if Git prunes them.
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::atomic::{AtomicU64, Ordering},
};

pub type Files = BTreeMap<String, String>;
const TARGET: &str = "refs/heads/crew-integration";
const MAX_BYTES: usize = 160_000;

#[path = "candidate/pack.rs"]
mod pack;
pub(crate) use pack::verify_local;
pub use pack::{pack, unpack_verify};

#[cfg(test)]
#[path = "candidate/tests.rs"]
mod tests;

fn command(repo: &Path) -> Command {
    let mut cmd = Command::new("git");
    for (key, _) in std::env::vars_os() {
        let upper = key.to_string_lossy().to_ascii_uppercase();
        if upper.starts_with("GIT_") || upper.starts_with("CREW_") {
            cmd.env_remove(key);
        }
    }
    cmd.current_dir(repo)
        .stdin(Stdio::null())
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_ATTR_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_ALLOW_PROTOCOL", "")
        .env("GIT_LITERAL_PATHSPECS", "1")
        .env("GIT_NO_REPLACE_OBJECTS", "1")
        .env("GIT_NO_LAZY_FETCH", "1")
        .args(["--no-optional-locks", "--no-pager"]);
    for setting in [
        "core.hooksPath=/dev/null",
        "core.attributesFile=/dev/null",
        "core.fsmonitor=false",
        "core.autocrlf=false",
        "core.splitIndex=false",
        "core.sparseCheckout=false",
        "core.protectNTFS=true",
        "core.protectHFS=true",
        "commit.gpgSign=false",
        "gc.auto=0",
        "user.name=PocketCrew",
        "user.email=crew@example.invalid",
    ] {
        cmd.args(["-c", setting]);
    }
    cmd
}

fn run(cmd: &mut Command, args: &[&str], input: Option<&[u8]>) -> Result<String, String> {
    cmd.args(args).stdout(Stdio::piped()).stderr(Stdio::null());
    if input.is_some() {
        cmd.stdin(Stdio::piped());
    }
    let mut child = cmd.spawn().map_err(|e| e.to_string())?;
    let written = input.map(|bytes| child.stdin.take().unwrap().write_all(bytes));
    let out = child.wait_with_output().map_err(|e| e.to_string())?;
    if !out.status.success() || written.is_some_and(|r| r.is_err()) {
        return Err(format!("git {} failed", args[0]));
    }
    String::from_utf8(out.stdout).map_err(|_| "expected UTF-8 Git data".into())
}

fn git(repo: &Path, args: &[&str]) -> Result<String, String> {
    run(&mut command(repo), args, None)
}

struct Scratch(PathBuf);

impl Scratch {
    fn new() -> Result<Self, String> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "pocketcrew-git-{}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map_err(|e| e.to_string())?
                .as_nanos(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        #[cfg(unix)]
        let created =
            std::os::unix::fs::DirBuilderExt::mode(&mut fs::DirBuilder::new(), 0o700).create(&path);
        #[cfg(not(unix))]
        let created = fs::create_dir(&path);
        created.map_err(|e| e.to_string())?;
        Ok(Self(path))
    }

    fn close(mut self) -> Result<(), String> {
        fs::remove_dir_all(&self.0)
            .map_err(|e| format!("cannot clean {}: {e}", self.0.display()))?;
        self.0.clear();
        Ok(())
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        if !self.0.as_os_str().is_empty() {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
}

fn canonical(id: &str) -> bool {
    matches!(id.len(), 40 | 64)
        && id
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

pub(crate) fn target(repo: &Path) -> Result<String, String> {
    if !repo.join(".git").exists() {
        return Err("expected a repository worktree root".into());
    }
    let result = git(
        repo,
        &[
            "for-each-ref",
            "--format=%(refname) %(objecttype) %(objectname) %(symref)",
            TARGET,
        ],
    )?;
    let fields: Vec<_> = result.split_ascii_whitespace().collect();
    match fields.as_slice() {
        [TARGET, "commit", id] if canonical(id) => Ok((*id).into()),
        _ => Err("crew-integration must be a direct local branch at a commit".into()),
    }
}

pub fn initialize(repo: &Path) -> Result<String, String> {
    if !repo.join(".git").exists() {
        return Err("expected repository root".into());
    }
    if target(repo).is_err() {
        git(repo, &["branch", "--no-track", "crew-integration", "HEAD"])?;
    }
    let base = target(repo)?;
    check_target(repo, &base)?;
    Ok(base)
}
pub(crate) fn start_branch(repo: &Path, base: &str, id: u64, lease: u64) -> Result<String, String> {
    check_target(repo, base)?;
    let mut bytes = [0u8; 12];
    getrandom::getrandom(&mut bytes).map_err(|_| "branch identifier unavailable")?;
    let suffix = bytes.iter().map(|v| format!("{v:02x}")).collect::<String>();
    let branch = format!("crew-work/task-{id}-{lease}-{suffix}");
    git(repo, &["branch", "--no-track", &branch, base])?;
    Ok(branch)
}
pub(crate) fn record_branch(
    repo: &Path,
    branch: &str,
    base: &str,
    commit: &str,
) -> Result<(), String> {
    let reference = format!("refs/heads/{branch}");
    if !branch.starts_with("crew-work/") || !canonical(base) || !canonical(commit) {
        return Err("invalid candidate branch".into());
    }
    publish_ref(repo, &reference, base, commit)
}
fn check_target(repo: &Path, base: &str) -> Result<(), String> {
    if target(repo)? != base {
        return Err("integration base has moved".into());
    }
    idle_branch(repo, TARGET)
}
fn idle_branch(repo: &Path, reference: &str) -> Result<(), String> {
    if git(repo, &["worktree", "list", "--porcelain", "-z"])?
        .split('\0')
        .any(|field| {
            field
                .strip_prefix("branch ")
                .is_some_and(|name| name.eq_ignore_ascii_case(reference))
        })
    {
        return Err(format!(
            "{} is checked out",
            reference.trim_start_matches("refs/heads/")
        ));
    }
    Ok(())
}

fn safe_component(part: &str) -> bool {
    let lower = part.to_lowercase();
    let stem = lower.split('.').next().unwrap_or_default().trim_end();
    !part.is_empty()
        && !part.starts_with(['.', '-', ' '])
        && !part.ends_with(['.', ' '])
        && part
            .chars()
            .all(|c| c.is_alphanumeric() || "._- +@".contains(c))
        && !matches!(
            stem,
            "aux" | "con" | "prn" | "nul" | "id_rsa" | "id_dsa" | "id_ed25519" | "id_ecdsa"
        )
        && !((stem.starts_with("com") || stem.starts_with("lpt"))
            && stem.chars().count() == 4
            && stem.ends_with(char::is_numeric))
        && ![
            "credential",
            "secret",
            "password",
            "apikey",
            "privatekey",
            "private_key",
            "private-key",
            "api_key",
            "api-key",
            "access_token",
            "access-token",
            "refresh_token",
            "refresh-token",
            "service_account",
            "service-account",
        ]
        .iter()
        .any(|s| lower.contains(s))
        && !matches!(
            lower.as_str(),
            "auth.json" | "token" | "token.json" | "token.txt" | "tokens.json" | "tokens.txt"
        )
        && !matches!(
            lower.rsplit('.').next(),
            Some("pem" | "key" | "p12" | "pfx" | "jks" | "keystore" | "env" | "kdbx")
        )
}

fn requested(paths: &[String]) -> Result<BTreeMap<String, (&str, bool)>, String> {
    if paths.is_empty() || paths.len() > 64 {
        return Err("expected 1 to 64 requested file paths".into());
    }
    let mut wanted = BTreeMap::new();
    for path in paths {
        if path.len() > 512 || !path.split('/').all(safe_component) {
            return Err("unsafe or sensitive path".into());
        }
        for (slash, _) in path.match_indices('/') {
            let parent = &path[..slash];
            if let Some(other) = wanted.insert(parent.to_lowercase(), (parent, true))
                && other != (parent, true)
            {
                return Err("conflicting ancestor paths".into());
            }
        }
        if wanted
            .insert(path.to_lowercase(), (path.as_str(), false))
            .is_some()
        {
            return Err("duplicate or conflicting file paths".into());
        }
    }
    Ok(wanted)
}

pub fn validate_paths(paths: &[String]) -> Result<(), String> {
    requested(paths).map(|_| ())
}

fn check_text(value: &str) -> Result<(), String> {
    if value
        .chars()
        .any(|c| c.is_control() && !matches!(c, '\n' | '\r' | '\t'))
    {
        return Err("expected plain text".into());
    }
    Ok(())
}

struct Snapshot {
    files: Files,
    modes: BTreeMap<String, String>,
}

impl Snapshot {
    fn read(repo: &Path, id: &str, paths: &[String]) -> Result<Self, String> {
        let wanted = requested(paths)?;
        let mut files = Files::new();
        let mut modes = BTreeMap::new();
        let mut remaining = MAX_BYTES;
        let entries = git(repo, &["ls-tree", "-rzlt", "--full-tree", id])?;
        for entry in entries.split_terminator('\0') {
            let (meta, path) = entry.split_once('\t').ok_or("invalid Git tree entry")?;
            let Some(&(expected, directory)) = wanted.get(&path.to_lowercase()) else {
                continue;
            };
            let fields: Vec<_> = meta.split_ascii_whitespace().collect();
            if path != expected {
                return Err("path casing conflicts with the Git tree".into());
            }
            if directory && matches!(fields.as_slice(), ["040000", "tree", _, _]) {
                continue;
            }
            let [mode @ ("100644" | "100755"), "blob", blob, size] = fields.as_slice() else {
                return Err("only regular files under ordinary directories are supported".into());
            };
            if directory || modes.insert(path.to_owned(), (*mode).into()).is_some() {
                return Err("conflicting paths in Git tree".into());
            }
            let bytes = size.parse::<usize>().map_err(|_| "invalid blob size")?;
            remaining = remaining
                .checked_sub(bytes)
                .ok_or("requested files exceed 160000 bytes")?;
            let text = git(repo, &["cat-file", "blob", blob])?;
            if bytes != text.len() {
                return Err("blob size mismatch".into());
            }
            check_text(&text)?;
            files.insert(path.to_owned(), text);
        }
        Ok(Self { files, modes })
    }
}

/// Reads committed bytes only. Missing paths are absent, while empty files map to "".
pub fn snapshot(repo: &Path, paths: &[String]) -> Result<(String, Files), String> {
    let base = target(repo)?;
    let original = Snapshot::read(repo, &base, paths)?;
    Ok((base, original.files))
}

pub(crate) fn review_sources(repo: &Path, id: &str, paths: &[String]) -> Result<Files, String> {
    if !canonical(id) {
        return Err("full commit ID required".into());
    }
    Ok(Snapshot::read(repo, id, paths)?.files)
}

/// Builds an unreferenced child of the current base with a private index.
pub fn stage(repo: &Path, base: &str, paths: &[String], edits: &Files) -> Result<String, String> {
    if target(repo)? != base {
        return Err("integration base has moved".into());
    }
    let original = Snapshot::read(repo, base, paths)?;
    if edits.keys().any(|k| !paths.contains(k)) {
        return Err("edit outside requested files".into());
    }
    let mut remaining = MAX_BYTES;
    for path in paths {
        if let Some(text) = edits.get(path).or_else(|| original.files.get(path)) {
            remaining = remaining
                .checked_sub(text.len())
                .ok_or("edited files exceed 160000 bytes")?;
            check_text(text)?;
        }
    }
    let dir = Scratch::new()?;
    let index = dir.0.join("index");
    let indexed = |args: &[&str], input: Option<&[u8]>| {
        run(command(repo).env("GIT_INDEX_FILE", &index), args, input)
    };
    let mut entries = String::new();
    for (path, text) in edits {
        if original.files.get(path) == Some(text) {
            continue;
        }
        let mode = original.modes.get(path).map_or("100644", String::as_str);
        let blob = run(
            &mut command(repo),
            &["hash-object", "-w", "--no-filters", "--stdin"],
            Some(text.as_bytes()),
        )?;
        entries.push_str(&format!("{mode} {}\t{path}\n", blob.trim()));
    }
    if entries.is_empty() {
        return Err("no file content changed".into());
    }
    indexed(&["read-tree", "--no-sparse-checkout", base], None)?;
    indexed(&["update-index", "--index-info"], Some(entries.as_bytes()))?;
    let tree = indexed(&["write-tree"], None)?;
    dir.close()?;
    let id = git(
        repo,
        &[
            "commit-tree",
            tree.trim(),
            "-p",
            base,
            "-m",
            "PocketCrew candidate",
        ],
    )?;
    Ok(id.trim().to_owned())
}

/// Returns only replacements and additions. Every changed path is checked, including modes.
pub fn inspect(
    repo: &Path,
    base: &str,
    candidate: &str,
    paths: &[String],
) -> Result<Files, String> {
    if target(repo)? != base
        || !canonical(candidate)
        || candidate.len() != base.len()
        || git(repo, &["cat-file", "-t", candidate])?.trim() != "commit"
    {
        return Err("expected a current base and full candidate commit ID".into());
    }
    let commit = git(repo, &["cat-file", "commit", candidate])?;
    let mut headers = commit.lines().take_while(|line| !line.is_empty());
    if !headers.next().is_some_and(|h| h.starts_with("tree "))
        || headers.next().and_then(|h| h.strip_prefix("parent ")) != Some(base)
        || headers.any(|h| h.starts_with("parent "))
    {
        return Err("candidate must have exactly the requested parent".into());
    }
    let before = Snapshot::read(repo, base, paths)?;
    let after = Snapshot::read(repo, candidate, paths)?;
    let changed = git(
        repo,
        &[
            "diff-tree",
            "-r",
            "-t",
            "-z",
            "--name-only",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
            base,
            candidate,
            "--",
        ],
    )?;
    let edits: Files = after
        .files
        .into_iter()
        .filter(|(path, text)| before.files.get(path) != Some(text))
        .collect();
    let mut expected = BTreeSet::new();
    for path in edits.keys() {
        let mode = before.modes.get(path).map_or("100644", String::as_str);
        if after.modes[path] != mode {
            return Err("unexpected file mode change".into());
        }
        expected.insert(path.as_str());
        expected.extend(path.match_indices('/').map(|(i, _)| &path[..i]));
    }
    if edits.is_empty()
        || changed.split_terminator('\0').any(|p| !expected.remove(p))
        || !expected.is_empty()
    {
        return Err("candidate differs from the requested replacements".into());
    }
    Ok(edits)
}

fn publish(repo: &Path, base: &str, candidate: &str) -> Result<(), String> {
    publish_ref(repo, TARGET, base, candidate)
}
fn publish_ref(repo: &Path, reference: &str, base: &str, candidate: &str) -> Result<(), String> {
    let mut update = command(repo)
        .args(["update-ref", "--stdin", "--no-deref"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| e.to_string())?;
    let mut input = update.stdin.take().unwrap();
    let mut output = BufReader::new(update.stdout.take().unwrap());
    let mut exchange = |request: &str, ack: &str| -> Result<(), String> {
        writeln!(input, "{request}").map_err(|e| e.to_string())?;
        let mut response = String::new();
        output.read_line(&mut response).map_err(|e| e.to_string())?;
        if response.trim() != ack {
            return Err("integration ref transaction failed".into());
        }
        Ok(())
    };
    let result = (|| {
        exchange("start", "start: ok")?;
        exchange(
            &format!("update {reference} {candidate} {base}\nprepare"),
            "prepare: ok",
        )?;
        // --no-deref still accepts a symbolic ref pointing to the old ID. Check under lock.
        if reference == TARGET {
            check_target(repo, base)?
        } else {
            idle_branch(repo, reference)?;
            if git(
                repo,
                &[
                    "for-each-ref",
                    "--format=%(refname) %(objectname) %(symref)",
                    reference,
                ],
            )?
            .trim()
                != format!("{reference} {base}")
            {
                return Err("work branch moved".into());
            }
        }
        exchange("commit", "commit: ok")
    })();
    drop(input);
    let status = update.wait().map_err(|e| e.to_string())?;
    result?;
    if !status.success() {
        return Err("integration ref transaction did not complete".into());
    }
    Ok(())
}

/// Reserve crew-integration for the service. Git cannot lock out external checkouts.
/// The verifier gets an independent, detached depth-one repository, not an OS sandbox.
pub fn land(
    repo: &Path,
    base: &str,
    candidate: &str,
    paths: &[String],
    verify: impl FnOnce(&Path) -> Result<(), String>,
) -> Result<(), String> {
    check_target(repo, base)?;
    inspect(repo, base, candidate, paths)?;
    pack::verify_local(repo, candidate, verify)?;
    publish(repo, base, candidate)
}
