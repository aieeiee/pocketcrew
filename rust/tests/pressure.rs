use pocketcrew_core::pressure::snapshot;
use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
};

struct Repo(PathBuf);
impl Drop for Repo {
    fn drop(&mut self) {
        if self.0.parent() == Some(std::env::temp_dir().as_path())
            && self.0.symlink_metadata().unwrap().is_dir()
        {
            fs::remove_dir_all(&self.0).unwrap()
        }
    }
}
impl Repo {
    fn git(&self, args: &[&str]) -> String {
        let mut cmd = Command::new("git");
        for (key, _) in std::env::vars_os() {
            if key
                .to_string_lossy()
                .to_ascii_uppercase()
                .starts_with("GIT_")
            {
                cmd.env_remove(key);
            }
        }
        let out = cmd
            .current_dir(&self.0)
            .args(args)
            .env(
                "GIT_CONFIG_GLOBAL",
                if cfg!(windows) { "NUL" } else { "/dev/null" },
            )
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8(out.stdout).unwrap().trim().to_string()
    }
}
#[test]
fn triage_remote_refs_without_modifying_repository() {
    let path = std::env::temp_dir().join(format!(
        "crew-pressure-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir(&path).unwrap();
    let r = Repo(path);
    r.git(&["init", "-b", "main"]);
    r.git(&["config", "user.name", "Test"]);
    r.git(&["config", "user.email", "test@example.invalid"]);
    r.git(&["commit", "--allow-empty", "-m", "hidden title"]);
    let base = "refs/remotes/origin/main";
    r.git(&["update-ref", base, "HEAD"]);
    assert_eq!(snapshot(&r.0, base, 0).unwrap()["unique_tips"], 0);
    r.git(&["checkout", "-b", "test"]);
    for n in 0..6 {
        r.git(&["commit", "--allow-empty", "-m", "hidden title"]);
        r.git(&[
            "update-ref",
            &format!("refs/remotes/origin/topic{n}"),
            "HEAD",
        ]);
    }
    r.git(&["update-ref", "refs/remotes/origin/alias", "HEAD"]);
    r.git(&[
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/topic5",
    ]);
    r.git(&[
        "symbolic-ref",
        "refs/remotes/origin/shortcut",
        "refs/remotes/origin/topic5",
    ]);
    r.git(&["update-ref", "refs/remotes/other/HEAD", "HEAD"]);
    r.git(&["config", "remote.origin.promisor", "true"]);
    let partial = snapshot(&r.0, base, 0).unwrap();
    assert_eq!(partial["partial"], true);
    assert!(partial["independent_tips"].is_null());
    r.git(&["config", "--unset", "remote.origin.promisor"]);
    let refs = r.git(&["show-ref"]);
    let index = fs::read(r.0.join(".git/index")).unwrap();
    let first = snapshot(&r.0, base, 0).unwrap();
    assert_eq!(first, snapshot(&r.0, base, 0).unwrap());
    assert_eq!(first["local_branches"], 2);
    assert_eq!(first["worktrees"], 1);
    assert_eq!(first["unmerged_remote_branches"], 7);
    assert_eq!(first["unique_tips"], 6);
    assert_eq!(first["duplicate_refs"], 1);
    assert_eq!(first["next_offset"], 5);
    assert_eq!(first["independent_tips"], 1);
    assert_eq!(first["items"][0]["independent"], true);
    assert_eq!(first["items"][1]["independent"], false);
    assert_eq!(first["items"][0]["sha"], r.git(&["rev-parse", "HEAD"]));
    assert_eq!(first["partial"], false);
    assert_eq!(first["shallow"], false);
    assert!(!first.to_string().contains("hidden title"));
    let last = snapshot(&r.0, base, 5).unwrap();
    assert!(last["next_offset"].is_null());
    let mut tips = first["items"].as_array().unwrap().clone();
    tips.extend(last["items"].as_array().unwrap().clone());
    assert_eq!(tips.len(), 6);
    let alias = tips.iter().find(|t| t["alias_count"] == 1).unwrap();
    assert_eq!(alias["representative_ref"], "refs/remotes/origin/alias");
    assert_eq!(alias["sha"], r.git(&["rev-parse", "HEAD"]));
    assert_eq!(
        snapshot(&r.0, base, u64::MAX).unwrap()["items"],
        serde_json::json!([])
    );
    for name in [
        "HEAD",
        "main",
        "refs/heads/nope",
        "refs/heads/test~1",
        "refs/tags/v1",
        "refs/remotes/origin/HEAD",
    ] {
        assert!(snapshot(&r.0, name, 0).is_err());
    }
    assert!(snapshot(Path::new("."), base, 0).is_err());
    assert_eq!(r.git(&["show-ref"]), refs);
    assert_eq!(fs::read(r.0.join(".git/index")).unwrap(), index);
}
