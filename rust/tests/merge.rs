use pocketcrew_core::merge::land;
use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering};

struct Repo(PathBuf);

impl Repo {
    fn git(&self, args: &[&str]) -> String {
        let out = Command::new("git")
            .current_dir(&self.0)
            .args(args)
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8(out.stdout).unwrap().trim().into()
    }

    fn fixture(test: &str) -> (Self, String, String) {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "crew-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&dir).unwrap();
        let repo = Self(dir);
        repo.git(&["init", "-b", "main"]);
        repo.git(&["config", "user.email", "test@example.invalid"]);
        repo.git(&["config", "user.name", "Test"]);
        repo.git(&["config", "commit.gpgsign", "false"]);
        fs::write(
            repo.0.join("Cargo.toml"),
            "[package]\nname='fixture'\nversion='0.1.0'\nedition='2024'\n[lib]\npath='lib.rs'\n",
        )
        .unwrap();
        fs::write(repo.0.join("lib.rs"), "").unwrap();
        assert!(
            Command::new("cargo")
                .current_dir(&repo.0)
                .args(["generate-lockfile", "--offline"])
                .status()
                .unwrap()
                .success()
        );
        repo.git(&["add", "."]);
        repo.git(&["commit", "-m", "initial"]);
        repo.git(&["branch", "crew-integration"]);
        let base = repo.git(&["rev-parse", "HEAD"]);
        fs::write(repo.0.join("lib.rs"), test).unwrap();
        repo.git(&["commit", "-am", "change"]);
        let reviewed = repo.git(&["rev-parse", "HEAD"]);
        (repo, base, reviewed)
    }
}

impl Drop for Repo {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

#[test]
fn lands_verified_merge_without_changing_checkout() {
    let (repo, base, reviewed) = Repo::fixture("#[test] fn works() {}");
    fs::write(repo.0.join("lib.rs"), "uncommitted").unwrap();
    let landed = land(&repo.0, &base, &reviewed).unwrap();
    assert_eq!(repo.git(&["rev-parse", "crew-integration"]), landed);
    assert_eq!(
        repo.git(&["show", "-s", "--format=%P", &landed]),
        format!("{base} {reviewed}")
    );
    assert_eq!(repo.git(&["rev-parse", "HEAD"]), reviewed);
    assert_eq!(
        fs::read_to_string(repo.0.join("lib.rs")).unwrap(),
        "uncommitted"
    );
    assert!(land(&repo.0, &base, &reviewed).is_err());
    assert_eq!(repo.git(&["rev-parse", "crew-integration"]), landed);
}

#[test]
fn failed_validation_preserves_branch_and_removes_temporary_tree() {
    let (repo, base, reviewed) = Repo::fixture("#[test] fn broken() { panic!() }");
    let before = repo.git(&["worktree", "list", "--porcelain"]);
    assert!(
        land(&repo.0, &base, &reviewed)
            .unwrap_err()
            .contains("cargo test")
    );
    assert_eq!(repo.git(&["rev-parse", "crew-integration"]), base);
    assert_eq!(repo.git(&["worktree", "list", "--porcelain"]), before);
}

#[test]
fn rejects_symbolic_inputs_and_checked_out_target() {
    let (repo, base, reviewed) = Repo::fixture("pub fn works() {}");
    assert!(land(&repo.0, &base, "HEAD").is_err());
    repo.git(&["switch", "crew-integration"]);
    assert!(land(&repo.0, &base, &reviewed).is_err());
    assert_eq!(repo.git(&["rev-parse", "HEAD"]), base);
}

#[test]
fn conflicting_changes_never_advance_target() {
    let (repo, _, reviewed) = Repo::fixture("pub fn feature() {}");
    repo.git(&["switch", "crew-integration"]);
    fs::write(repo.0.join("lib.rs"), "pub fn upstream() {}").unwrap();
    repo.git(&["commit", "-am", "concurrent change"]);
    let new_base = repo.git(&["rev-parse", "HEAD"]);
    repo.git(&["switch", "main"]);
    assert!(
        land(&repo.0, &new_base, &reviewed)
            .unwrap_err()
            .contains("conflict")
    );
    assert_eq!(repo.git(&["rev-parse", "crew-integration"]), new_base);
}
