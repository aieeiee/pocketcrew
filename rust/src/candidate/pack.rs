use super::{Scratch, canonical, command, git};
use std::{
    fs,
    io::{Read, Write},
    path::Path,
    process::Stdio,
};

const MAX_PACK: usize = 96 * 1024 * 1024;

fn clean_head(tree: &Path, candidate: &str, before: bool) -> Result<(), String> {
    let mut args = vec!["status", "--porcelain", "--ignore-submodules=none"];
    if before {
        args.extend(["--untracked-files=all", "--ignored=matching"]);
    } else {
        args.push("--untracked-files=no");
    }
    if !canonical(candidate)
        || fs::read_to_string(tree.join(".git/HEAD"))
            .map_err(|e| e.to_string())?
            .trim()
            != candidate
        || git(tree, &["rev-parse", "--verify", "HEAD"])?.trim() != candidate
        || !git(tree, &args)?.is_empty()
    {
        return Err("verification requires an unchanged, detached candidate checkout".into());
    }
    Ok(())
}

fn check_objects(tree: &Path, candidate: &str) -> Result<(), String> {
    if !canonical(candidate)
        || fs::read_to_string(tree.join(".git/shallow"))
            .map_err(|e| e.to_string())?
            .trim()
            != candidate
        || !git(
            tree,
            &[
                "fsck",
                "--strict",
                "--no-reflogs",
                "--unreachable",
                candidate,
            ],
        )?
        .is_empty()
    {
        return Err("expected exactly the candidate's shallow Git objects".into());
    }
    Ok(())
}

fn verify_checkout(
    candidate: &str,
    populate: impl FnOnce(&Path) -> Result<(), String>,
    verify: impl FnOnce(&Path) -> Result<(), String>,
) -> Result<(), String> {
    if !canonical(candidate) {
        return Err("full candidate ID required".into());
    }
    let dir = Scratch::new()?;
    let tree = &dir.0;
    let format = if candidate.len() == 40 {
        "sha1"
    } else {
        "sha256"
    };
    git(
        tree,
        &[
            "init",
            "-q",
            "--template=",
            "-b",
            "scratch",
            &format!("--object-format={format}"),
        ],
    )?;
    fs::write(tree.join(".git/shallow"), format!("{candidate}\n")).map_err(|e| e.to_string())?;
    let info = tree.join(".git/info");
    fs::create_dir_all(&info).map_err(|e| e.to_string())?;
    fs::write(
        info.join("attributes"),
        "* -text -ident -filter !working-tree-encoding !eol !crlf\n",
    )
    .map_err(|e| e.to_string())?;
    populate(tree)?;
    check_objects(tree, candidate)?;
    git(
        tree,
        &[
            "checkout",
            "-q",
            "--detach",
            "--no-recurse-submodules",
            candidate,
        ],
    )?;
    clean_head(tree, candidate, true)?;
    let verified = verify(tree).and_then(|()| clean_head(tree, candidate, false));
    dir.close()?;
    verified
}

pub(crate) fn verify_local(
    repo: &Path,
    candidate: &str,
    verify: impl FnOnce(&Path) -> Result<(), String>,
) -> Result<(), String> {
    verify_checkout(
        candidate,
        |tree| {
            // Git writes temporary packs on the repository volume. Stream instead of
            // asking Git to rename a D: pack into a checkout on C:.
            let mut source = command(repo)
                .env("GIT_SHALLOW_FILE", tree.join(".git/shallow"))
                .args(["pack-objects", "--revs", "--stdout", "-q"])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|_| "Cannot start candidate export")?;
            let written = writeln!(source.stdin.take().unwrap(), "{candidate}");
            let index = command(tree)
                .args(["index-pack", "--strict", "--stdin"])
                .stdin(Stdio::from(source.stdout.take().unwrap()))
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
            let exported = source.wait();
            if written.is_err()
                || !exported.is_ok_and(|s| s.success())
                || !index.is_ok_and(|s| s.success())
            {
                return Err("Could not transfer verified candidate between volumes".into());
            }
            Ok(())
        },
        verify,
    )
}

/// Extract the single pack from the fresh, clean checkout supplied by land.
pub fn pack(tree: &Path, candidate: &str) -> Result<Vec<u8>, String> {
    clean_head(tree, candidate, true)?;
    let mut found = None;
    for entry in fs::read_dir(tree.join(".git/objects/pack")).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let path = entry.path();
        if path.extension().and_then(|s| s.to_str()) == Some("pack")
            && (!entry.file_type().map_err(|e| e.to_string())?.is_file()
                || found.replace(path).is_some())
        {
            return Err("expected a single regular Git pack".into());
        }
    }
    let file = fs::File::open(found.ok_or("missing candidate pack")?).map_err(|e| e.to_string())?;
    let size = file.metadata().map_err(|e| e.to_string())?.len();
    if size > MAX_PACK as u64 {
        return Err("candidate pack exceeds 96 MiB".into());
    }
    check_objects(tree, candidate)?;
    let mut bytes = Vec::with_capacity(size as usize);
    file.take((MAX_PACK + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(|e| e.to_string())?;
    if bytes.len() != size as usize || !bytes.starts_with(b"PACK") {
        return Err("expected a Git pack of at most 96 MiB".into());
    }
    Ok(bytes)
}

/// Check the transport bytes and the exact candidate before running trusted CI.
pub fn unpack_verify(
    bytes: &[u8],
    candidate: &str,
    verify: impl FnOnce(&Path) -> Result<(), String>,
) -> Result<(), String> {
    if !canonical(candidate)
        || !bytes.starts_with(b"PACK")
        || bytes.len() < 12 + candidate.len() / 2
        || bytes.len() > MAX_PACK
    {
        return Err("invalid candidate or Git pack size".into());
    }
    verify_checkout(
        candidate,
        |tree| {
            let checksum: String = bytes[bytes.len() - candidate.len() / 2..]
                .iter()
                .map(|byte| format!("{byte:02x}"))
                .collect();
            let relative = format!(".git/objects/pack/pack-{checksum}.pack");
            fs::write(tree.join(&relative), bytes).map_err(|e| e.to_string())?;
            if git(tree, &["index-pack", "--strict", &relative])?.trim() != checksum {
                return Err("candidate Git pack checksum mismatch".into());
            }
            Ok(())
        },
        verify,
    )
}

#[cfg(test)]
mod tests {
    use super::super::{Files, TARGET, land, stage};
    use super::*;
    use std::path::PathBuf;

    const REVIEWED: &str = "$Id$\n수정\n";

    fn fixture(hash: &str) -> (Scratch, String, String, Vec<String>) {
        let dir = Scratch::new().unwrap();
        let root = &dir.0;
        git(
            root,
            &[
                "init",
                "-q",
                "--template=",
                "-b",
                "main",
                &format!("--object-format={hash}"),
            ],
        )
        .unwrap();
        fs::write(
            root.join(".gitattributes"),
            "*.rs text eol=crlf ident filter=blocked\n",
        )
        .unwrap();
        fs::write(root.join("lib.rs"), "old\n").unwrap();
        git(root, &["add", "."]).unwrap();
        git(root, &["update-index", "--chmod=+x", "lib.rs"]).unwrap();
        git(root, &["commit", "-q", "-m", "seed"]).unwrap();
        git(root, &["branch", "crew-integration"]).unwrap();
        git(
            root,
            &["config", "--local", "filter.blocked.required", "true"],
        )
        .unwrap();
        git(
            root,
            &["config", "--local", "filter.blocked.clean", "exit 1"],
        )
        .unwrap();
        fs::create_dir_all(root.join(".git/hooks")).unwrap();
        let hook = root.join(".git/hooks/reference-transaction");
        fs::write(&hook, "#!/bin/sh\necho invoked > hook-ran\nexit 1\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&hook, fs::Permissions::from_mode(0o755)).unwrap();
        }
        let base = git(root, &["rev-parse", TARGET]).unwrap().trim().to_owned();
        let paths = vec!["lib.rs".into()];
        let candidate = stage(
            root,
            &base,
            &paths,
            &Files::from([("lib.rs".into(), REVIEWED.into())]),
        )
        .unwrap();
        (dir, base, candidate, paths)
    }

    #[test]
    fn sha256_round_trip_preserves_exact_reviewed_bytes_and_executable_mode() {
        let (dir, base, candidate, paths) = fixture("sha256");
        assert_eq!(candidate.len(), 64);
        let mut receiver = PathBuf::new();
        land(&dir.0, &base, &candidate, &paths, |source| {
            assert_eq!(
                fs::read(source.join("lib.rs")).unwrap(),
                REVIEWED.as_bytes()
            );
            assert!(pack(source, &base).is_err());
            let bytes = pack(source, &candidate)?;
            unpack_verify(&bytes, &candidate, |tree| {
                receiver = tree.to_owned();
                assert_ne!(tree, source);
                assert_eq!(git(tree, &["rev-parse", "HEAD"])?.trim(), candidate);
                assert!(git(tree, &["ls-tree", "HEAD", "lib.rs"])?.starts_with("100755 "));
                assert_eq!(fs::read(tree.join("lib.rs")).unwrap(), REVIEWED.as_bytes());
                assert!(git(tree, &["cat-file", "-e", &base]).is_err());
                assert_eq!(pack(tree, &candidate)?, bytes);
                fs::write(tree.join("build.log"), "CI output").unwrap();
                assert!(pack(tree, &candidate).is_err());
                Ok(())
            })
        })
        .unwrap();
        assert!(!receiver.exists());
        assert_eq!(
            git(&dir.0, &["rev-parse", TARGET]).unwrap().trim(),
            candidate
        );
        assert!(!dir.0.join("hook-ran").exists());
    }

    #[test]
    fn receiver_rejects_wrong_hash_corruption_and_trailing_or_excess_bytes() {
        let (dir, base, candidate, paths) = fixture("sha1");
        git(
            &dir.0,
            &["symbolic-ref", "HEAD", "refs/heads/Crew-Integration"],
        )
        .unwrap();
        assert!(land(&dir.0, &base, &candidate, &paths, |_| panic!()).is_err());
        git(&dir.0, &["symbolic-ref", "HEAD", "refs/heads/main"]).unwrap();
        let mut bytes = Vec::new();
        let result = land(&dir.0, &base, &candidate, &paths, |tree| {
            bytes = pack(tree, &candidate)?;
            Err("withheld".into())
        });
        assert_eq!(result.unwrap_err(), "withheld");
        assert!(unpack_verify(&bytes, &base, |_| panic!()).is_err());
        assert!(unpack_verify(&bytes, "HEAD", |_| panic!()).is_err());
        assert!(unpack_verify(&bytes[..16], &candidate, |_| panic!()).is_err());
        bytes[12] ^= 1;
        assert!(unpack_verify(&bytes, &candidate, |_| panic!()).is_err());
        bytes[12] ^= 1;
        bytes.extend_from_slice(b"junk");
        assert!(unpack_verify(&bytes, &candidate, |_| panic!()).is_err());
        bytes.resize(MAX_PACK + 1, 0);
        assert!(unpack_verify(&bytes, &candidate, |_| panic!()).is_err());
        assert_eq!(git(&dir.0, &["rev-parse", TARGET]).unwrap().trim(), base);
    }

    #[test]
    fn failed_or_dirty_receiver_cannot_advance_the_source_branch() {
        let (dir, base, candidate, paths) = fixture("sha1");
        let mut receiver = PathBuf::new();
        let result = land(&dir.0, &base, &candidate, &paths, |tree| {
            let bytes = pack(tree, &candidate)?;
            assert!(
                unpack_verify(&bytes, &candidate, |temp| {
                    receiver = temp.to_owned();
                    fs::write(temp.join("lib.rs"), "CI modified tracked data").unwrap();
                    Ok(())
                })
                .is_err()
            );
            assert!(!receiver.exists());
            unpack_verify(&bytes, &candidate, |temp| {
                receiver = temp.to_owned();
                Err("remote CI failed".into())
            })
        });
        assert_eq!(result.unwrap_err(), "remote CI failed");
        assert!(!receiver.exists());
        assert_eq!(git(&dir.0, &["rev-parse", TARGET]).unwrap().trim(), base);
    }
}
