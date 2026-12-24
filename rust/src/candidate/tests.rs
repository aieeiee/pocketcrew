use super::*;

fn repo() -> (Scratch, String, Vec<String>) {
    let dir = Scratch::new().unwrap();
    let root = &dir.0;
    git(root, &["init", "--template=", "-q", "-b", "main"]).unwrap();
    fs::create_dir(root.join("src")).unwrap();
    fs::write(root.join("src/lib.rs"), "old\n").unwrap();
    fs::write(root.join("empty"), "").unwrap();
    fs::write(root.join("private"), "unrelated\n").unwrap();
    git(root, &["add", "."]).unwrap();
    git(root, &["commit", "-q", "-m", "initial"]).unwrap();
    git(root, &["branch", "crew-integration"]).unwrap();
    let base = git(root, &["rev-parse", "HEAD"]).unwrap().trim().to_owned();
    (
        dir,
        base,
        vec![
            "src/lib.rs".into(),
            "docs/새 문서.md".into(),
            "empty".into(),
        ],
    )
}

fn edits() -> Files {
    Files::from([
        ("src/lib.rs".into(), "new\n\n".into()),
        ("docs/새 문서.md".into(), "기록".into()),
    ])
}

fn tip(root: &Path) -> String {
    git(root, &["rev-parse", TARGET]).unwrap().trim().into()
}

#[test]
fn reviewed_bytes_reach_only_the_integration_ref() {
    let (dir, base, paths) = repo();
    let root = &dir.0;
    fs::write(root.join("src/lib.rs"), "staged by user").unwrap();
    git(root, &["add", "src/lib.rs"]).unwrap();
    fs::write(root.join("src/lib.rs"), "user's unstaged changes").unwrap();
    fs::write(root.join("untracked"), "local only").unwrap();
    let index = fs::read(root.join(".git/index")).unwrap();
    let refs = git(root, &["show-ref"]).unwrap();
    let worktrees = git(root, &["worktree", "list", "--porcelain"]).unwrap();
    assert_eq!(
        snapshot(root, &paths).unwrap(),
        (
            base.clone(),
            Files::from([
                ("src/lib.rs".into(), "old\n".into()),
                ("empty".into(), String::new())
            ])
        )
    );
    let candidate = stage(root, &base, &paths, &edits()).unwrap();
    assert_eq!(inspect(root, &base, &candidate, &paths).unwrap(), edits());
    assert_eq!(git(root, &["show-ref"]).unwrap(), refs);
    let mut checkout = PathBuf::new();
    land(root, &base, &candidate, &paths, |tree| {
        checkout = tree.to_owned();
        assert_ne!(tree, root);
        assert_eq!(tip(root), base);
        assert_eq!(git(tree, &["rev-parse", "HEAD"])?.trim(), candidate);
        assert_eq!(git(tree, &["status", "--porcelain"])?, "");
        assert_eq!(git(tree, &["remote"])?, "");
        assert!(!tree.join(".git/objects/info/alternates").exists());
        assert!(!tree.join("untracked").exists());
        assert_eq!(git(root, &["worktree", "list", "--porcelain"])?, worktrees);
        for (path, contents) in edits() {
            assert_eq!(fs::read_to_string(tree.join(path)).unwrap(), contents);
        }
        Ok(())
    })
    .unwrap();
    assert!(!checkout.exists());
    assert_eq!(tip(root), candidate);
    assert_eq!(git(root, &["rev-parse", "HEAD"]).unwrap().trim(), base);
    assert_eq!(fs::read(root.join(".git/index")).unwrap(), index);
    assert_eq!(
        fs::read_to_string(root.join("src/lib.rs")).unwrap(),
        "user's unstaged changes"
    );
    assert_eq!(
        fs::read_to_string(root.join("untracked")).unwrap(),
        "local only"
    );
    assert!(land(root, &base, &candidate, &paths, |_| panic!()).is_err());
}

#[test]
fn failed_or_dirty_verification_cannot_publish() {
    let (dir, base, paths) = repo();
    let root = &dir.0;
    let candidate = stage(root, &base, &paths, &edits()).unwrap();
    let mut checkout = PathBuf::new();
    assert_eq!(
        land(root, &base, &candidate, &paths, |tree| {
            checkout = tree.to_owned();
            Err("CI failed".into())
        })
        .unwrap_err(),
        "CI failed"
    );
    assert!(!checkout.exists());
    assert_eq!(tip(root), base);
    assert!(
        land(root, &base, &candidate, &paths, |tree| {
            fs::write(tree.join("src/lib.rs"), "changed during verification").unwrap();
            Ok(())
        })
        .is_err()
    );
    assert_eq!(tip(root), base);
}

#[test]
fn refuses_branch_races_and_checked_out_or_symbolic_targets() {
    let (dir, base, paths) = repo();
    let root = &dir.0;
    let candidate = stage(root, &base, &paths, &edits()).unwrap();
    let concurrent = stage(
        root,
        &base,
        &paths,
        &Files::from([("empty".into(), "other".into())]),
    )
    .unwrap();
    assert!(
        land(root, &base, &candidate, &paths, |_| {
            git(root, &["update-ref", TARGET, &concurrent, &base])?;
            Ok(())
        })
        .is_err()
    );
    assert_eq!(tip(root), concurrent);
    git(root, &["update-ref", TARGET, &base, &concurrent]).unwrap();
    assert!(
        land(root, &base, &candidate, &paths, |_| {
            git(root, &["switch", "-q", "crew-integration"])?;
            Ok(())
        })
        .is_err()
    );
    assert!(land(root, &base, &candidate, &paths, |_| panic!()).is_err());
    git(root, &["switch", "-q", "main"]).unwrap();
    assert!(
        land(root, &base, &candidate, &paths, |_| {
            git(root, &["symbolic-ref", TARGET, "refs/heads/main"])?;
            Ok(())
        })
        .is_err()
    );
    assert_eq!(
        git(root, &["symbolic-ref", TARGET]).unwrap().trim(),
        "refs/heads/main"
    );
    assert_eq!(tip(root), base);
    assert!(snapshot(root, &paths).is_err());
    assert!(land(root, &base, &candidate, &paths, |_| panic!()).is_err());
}

#[test]
fn denies_nonportable_and_sensitive_paths_before_reading_blobs() {
    for path in [
        "",
        ".",
        "..",
        "/root",
        "../lib.rs",
        "dir//file",
        "x/",
        "a/../b",
        ".Git/HEAD",
        ".gitconfig",
        ".env.local",
        "src/.ssh/id_ed25519",
        "auth.json",
        "key.pem",
        "token.json",
        "prod.key",
        "secrets/live.txt",
        "credentials.json",
        "C:/tmp",
        r"src\lib.rs",
        "a:stream",
        "src/*",
        "a\0b",
        "q\nq",
        "q\tq",
        "CON.txt",
        "lpt1",
        "aux ",
        "foo.",
        "git~1/config",
        "-input",
        ":(exclude)a",
    ] {
        assert!(validate_paths(&[path.to_owned()]).is_err(), "{path:?}");
    }
    assert!(validate_paths(&[]).is_err());
    assert!(validate_paths(&(0..65).map(|i| format!("p{i}")).collect::<Vec<_>>()).is_err());
    for paths in [
        ["a", "a"],
        ["A", "a"],
        ["a", "a/b"],
        ["a/b", "a"],
        ["src/b", "Src/c"],
    ] {
        assert!(validate_paths(&paths.map(String::from)).is_err());
    }
    assert!(validate_paths(&["docs/첫 문서.md".into(), "docs/다음 문서.md".into()]).is_ok());
}

#[test]
fn edits_are_a_bounded_nonempty_subset_of_regular_files() {
    let (dir, base, paths) = repo();
    let root = &dir.0;
    for path in [
        "src",
        "src/lib.rs/child",
        "SRC/lib.rs",
        "Src/child",
        "src/Lib.rs",
    ] {
        assert!(snapshot(root, &[path.into()]).is_err(), "{path}");
    }
    for bad in [
        Files::new(),
        Files::from([("src/lib.rs".into(), "old\n".into())]),
        Files::from([("private".into(), "changed".into())]),
        Files::from([("empty".into(), "zero\0byte".into())]),
        Files::from([("empty".into(), "a".repeat(159_997))]),
    ] {
        assert!(stage(root, &base, &paths, &bad).is_err());
    }
    let limit = Files::from([("src/lib.rs".into(), "ok".repeat(80_000))]);
    let id = stage(root, &base, &paths, &limit).unwrap();
    assert_eq!(inspect(root, &base, &id, &paths).unwrap(), limit);
    assert_eq!(tip(root), base);
}

fn indexed_commit(root: &Path, parents: &[&str]) -> String {
    let tree = git(root, &["write-tree"]).unwrap();
    let mut args = vec!["commit-tree", tree.trim(), "-m", "external revision"];
    for parent in parents {
        args.extend(["-p", parent]);
    }
    git(root, &args).unwrap().trim().to_owned()
}

#[test]
fn rejects_link_ancestors_binary_content_and_oversized_input() {
    let (dir, base, _) = repo();
    let root = &dir.0;
    fs::write(root.join("binary"), [0, 1, 2]).unwrap();
    fs::write(root.join("notutf8"), [0xff, 0xff]).unwrap();
    fs::write(root.join("oversized"), "f".repeat(160001)).unwrap();
    git(root, &["add", "."]).unwrap();
    let blob = run(
        &mut command(root),
        &["hash-object", "-w", "--stdin"],
        Some(b"private"),
    )
    .unwrap();
    git(
        root,
        &[
            "update-index",
            "--add",
            "--cacheinfo",
            "120000",
            blob.trim(),
            "link",
        ],
    )
    .unwrap();
    git(
        root,
        &[
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            &base,
            "submodule",
        ],
    )
    .unwrap();
    let id = indexed_commit(root, &[&base]);
    git(root, &["update-ref", TARGET, &id, &base]).unwrap();
    for path in [
        "link",
        "link/child",
        "submodule",
        "submodule/file",
        "binary",
        "notutf8",
        "oversized",
    ] {
        assert!(snapshot(root, &[path.into()]).is_err(), "{path}");
    }
    assert!(
        stage(
            root,
            &id,
            &["link".into()],
            &Files::from([("link".into(), "ordinary".into())])
        )
        .is_err()
    );
    assert_eq!(tip(root), id);
}

#[test]
fn independent_inspection_rejects_forged_candidates() {
    let (dir, base, paths) = repo();
    let root = &dir.0;
    let valid = stage(root, &base, &paths, &edits()).unwrap();
    let empty = indexed_commit(root, &[&base]);
    fs::write(root.join("src/lib.rs"), "changed\n").unwrap();
    git(root, &["add", "src/lib.rs"]).unwrap();
    let wrong_parent = indexed_commit(root, &[&empty]);
    let merge = indexed_commit(root, &[&base, &empty]);
    git(root, &["update-index", "--chmod=+x", "src/lib.rs"]).unwrap();
    let mode = indexed_commit(root, &[&base]);
    git(root, &["update-index", "--chmod=-x", "src/lib.rs"]).unwrap();
    git(root, &["update-index", "--force-remove", "empty"]).unwrap();
    let deletion = indexed_commit(root, &[&base]);
    git(root, &["add", "empty"]).unwrap();
    fs::write(root.join("private"), "unapproved").unwrap();
    git(root, &["add", "private"]).unwrap();
    let outside = indexed_commit(root, &[&base]);
    for invalid in [
        "HEAD",
        &valid[..8],
        &valid.to_ascii_uppercase(),
        &base,
        &empty,
        &wrong_parent,
        &merge,
        &mode,
        &deletion,
        &outside,
    ] {
        assert!(inspect(root, &base, invalid, &paths).is_err(), "{invalid}");
    }
    assert!(inspect(root, "HEAD", &valid, &paths).is_err());
    assert!(land(root, &base, &outside, &paths, |_| panic!()).is_err());
    assert!(inspect(root, &base, &valid, &paths).is_ok());
    assert_eq!(tip(root), base);
}
