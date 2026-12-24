use std::path::Path;
use std::process::{Command, Stdio};

const TARGET: &str = "refs/heads/crew-integration";

fn git_command(repo: &Path) -> Command {
    let mut cmd = Command::new("git");
    cmd.current_dir(repo)
        .env_remove("CREW_USERS")
        .env_remove("CREW_TOKEN")
        .env_remove("GIT_DIR")
        .env_remove("GIT_INDEX_FILE")
        .env_remove("GIT_WORK_TREE")
        .env_remove("GIT_COMMON_DIR")
        .env("GIT_NO_REPLACE_OBJECTS", "1")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_TERMINAL_PROMPT", "0");
    cmd
}

fn git(repo: &Path, args: &[&str]) -> Result<String, String> {
    let out = git_command(repo)
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if args[0] == "merge-tree" && out.status.code() == Some(1) {
        return Err("merge conflict requires review".into());
    }
    if !out.status.success() {
        return Err(format!(
            "git {} failed: {}",
            args[0],
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&out.stdout).trim().to_owned())
}

fn check_target(repo: &Path, base: &str) -> Result<(), String> {
    if git(repo, &["show-ref", "--verify", "--hash", TARGET])? != base {
        return Err("integration base has moved".into());
    }
    if git(repo, &["worktree", "list", "--porcelain", "-z"])?
        .split('\0')
        .any(|field| field.strip_prefix("branch ") == Some(TARGET))
    {
        return Err("crew-integration is checked out".into());
    }
    Ok(())
}

fn verify(repo: &Path, candidate: &str) -> Result<(), String> {
    crate::candidate::verify_local(repo, candidate, |tree| {
        let test = Command::new("cargo")
            .env_remove("CREW_USERS")
            .env_remove("CREW_TOKEN")
            .args(["test", "--locked", "--offline"])
            .current_dir(tree)
            .env("CARGO_TARGET_DIR", tree.join(".git").join("target"))
            .stdin(Stdio::null())
            .status()
            .map_err(|e| e.to_string())?;
        if !test.success() {
            return Err("cargo test failed".into());
        }
        Ok(())
    })
}

/// Runs repository code locally. Only enable for trusted repositories and reviewed commits.
/// Reserve crew-integration for the service; Git cannot lock out concurrent external checkouts.
pub fn land(repo: &Path, expected_base: &str, reviewed: &str) -> Result<String, String> {
    for id in [expected_base, reviewed] {
        if !matches!(id.len(), 40 | 64)
            || !id.bytes().all(|b| b.is_ascii_hexdigit())
            || git(
                repo,
                &["rev-parse", "--verify", &format!("{id}^{{commit}}")],
            )? != id
        {
            return Err("full canonical commit IDs required".into());
        }
    }
    check_target(repo, expected_base)?;
    if git(repo, &["merge-base", expected_base, reviewed])? == reviewed {
        return Err("reviewed commit already integrated".into());
    }
    let tree = git(
        repo,
        &["merge-tree", "--write-tree", expected_base, reviewed],
    )?;
    let candidate = git(
        repo,
        &[
            "commit-tree",
            &tree,
            "-p",
            expected_base,
            "-p",
            reviewed,
            "-m",
            "PocketCrew verified integration",
        ],
    )?;
    verify(repo, &candidate)?;
    check_target(repo, expected_base)?;
    git(
        repo,
        &[
            "update-ref",
            "--no-deref",
            TARGET,
            &candidate,
            expected_base,
        ],
    )?;
    Ok(candidate)
}
