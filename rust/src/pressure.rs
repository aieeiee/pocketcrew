use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    path::Path,
    process::{Command, Stdio},
};

fn git(repo: &Path, args: &[&str]) -> Result<String, String> {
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
        .current_dir(repo)
        .args([
            "--no-lazy-fetch",
            "--no-optional-locks",
            "--no-replace-objects",
        ])
        .args(args)
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_ALLOW_PROTOCOL", "")
        .stdin(Stdio::null())
        .output()
        .map_err(|_| "cannot start Git")?;
    if args[0] == "config" && out.status.code() == Some(1) && out.stderr.is_empty() {
        return Ok(String::new());
    }
    if !out.status.success() || !out.stderr.is_empty() {
        return Err(format!(
            "git {} failed or warned; check repo root, full base ref and local history",
            args[0]
        ));
    }
    String::from_utf8(out.stdout).map_err(|_| "invalid Git output".into())
}

pub fn local_head(repo: &Path, base: &str) -> Result<String, String> {
    if !repo.is_absolute() || !repo.join(".git").exists() || !base.starts_with("refs/remotes/") {
        return Err("expected repository and remote tracking ref".into());
    }
    git(repo, &["check-ref-format", base])?;
    let sha = git(repo, &["show-ref", "--hash", "--verify", base])?
        .trim()
        .to_owned();
    if !matches!(sha.len(), 40 | 64) || !sha.bytes().all(|c| c.is_ascii_hexdigit()) {
        return Err("invalid tracking SHA".into());
    }
    Ok(sha)
}

pub fn changes(repo: &Path, base: &str, offset: u64) -> Result<Value, String> {
    let sha = local_head(repo, base)?;
    let parents = git(repo, &["rev-list", "--parents", "-n", "1", &sha])?;
    let parent = parents
        .split_whitespace()
        .nth(1)
        .ok_or("first parent unavailable")?;
    let files = git(
        repo,
        &[
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "--no-renames",
            "-z",
            parent,
            &sha,
            "--",
        ],
    )?;
    let paths = files.split_terminator('\0').collect::<Vec<_>>();
    let start = usize::try_from(offset)
        .unwrap_or(usize::MAX)
        .min(paths.len());
    let end = (start + 20).min(paths.len());
    Ok(
        json!({"base":base,"head":sha,"first_parent":parent,"total":paths.len(),"paths":&paths[start..end],
      "next_offset":(end<paths.len()).then_some(end),"source":"local tracking ref, no fetch"}),
    )
}

struct Tip<'a> {
    sha: &'a str,
    date: &'a str,
    time: i64,
    name: &'a str,
    aliases: usize,
}

/// Local ref ancestry only. Do not use this view as authorization to merge or delete.
pub fn snapshot(repo: &Path, base: &str, offset: u64) -> Result<Value, String> {
    if !repo.is_absolute() || !repo.is_dir() || !repo.join(".git").exists() {
        return Err("expected an absolute repository worktree root".into());
    }
    if !(base.starts_with("refs/heads/") || base.starts_with("refs/remotes/"))
        || base.ends_with("/HEAD")
    {
        return Err("expected a full branch ref".into());
    }
    git(repo, &["check-ref-format", base])?;
    let resolve = || git(repo, &["show-ref", "--hash", "--verify", base]);
    let resolved = resolve()?;
    let sha = resolved.trim();
    if !matches!(sha.len(), 40 | 64)
        || !sha.bytes().all(|b| b.is_ascii_hexdigit())
        || git(repo, &["cat-file", "-t", sha])?.trim() != "commit"
    {
        return Err("base must point to a commit".into());
    }
    let shallow = git(repo, &["rev-parse", "--is-shallow-repository"])?
        .trim()
        .parse::<bool>()
        .map_err(|_| "invalid shallow flag")?;
    let partial = !git(
        repo,
        &[
            "config",
            "--name-only",
            "--get-regexp",
            r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$",
        ],
    )?
    .is_empty();
    let local = git(
        repo,
        &["for-each-ref", "--format=%(refname)", "refs/heads/"],
    )?
    .lines()
    .count();
    let trees = git(repo, &["worktree", "list", "--porcelain", "-z"])?
        .split('\0')
        .filter(|s| s.starts_with("worktree "))
        .count();
    let data = git(
        repo,
        &[
            "for-each-ref",
            "--no-merged",
            sha,
            "--sort=refname",
            "--format=%(refname)%09%(symref)%09%(objectname)%09%(committerdate:unix)%09%(committerdate:iso8601-strict)",
            "refs/remotes/",
        ],
    )?;
    if resolved != resolve()? {
        return Err("base moved, retry snapshot".into());
    }
    let mut groups = BTreeMap::new();
    let mut count = 0usize;
    for line in data.lines() {
        let fields: Vec<_> = line.split('\t').collect();
        let [name, sym, id, epoch, date] = fields.as_slice() else {
            return Err("unexpected ref record".into());
        };
        if !sym.is_empty() || name.ends_with("/HEAD") {
            continue;
        }
        count += 1;
        groups
            .entry(*id)
            .and_modify(|tip: &mut Tip<'_>| tip.aliases += 1)
            .or_insert(Tip {
                sha: id,
                date,
                time: epoch.parse().map_err(|_| "invalid commit date")?,
                name,
                aliases: 0,
            });
    }
    let mut tips: Vec<_> = groups.into_values().collect();
    // Bound the argument list on Windows. Every tip remains available even if ranking is skipped.
    let roots = if tips.len() <= 256 && !shallow && !partial {
        let mut cmd = vec!["merge-base", "--independent"];
        cmd.extend(tips.iter().map(|t| t.sha));
        let ids = if tips.is_empty() {
            String::new()
        } else {
            git(repo, &cmd)?
        };
        Some(
            ids.lines()
                .map(str::to_owned)
                .collect::<std::collections::BTreeSet<_>>(),
        )
    } else {
        None
    };
    tips.sort_by_key(|tip| {
        (
            roots.as_ref().is_some_and(|s| !s.contains(tip.sha)),
            std::cmp::Reverse(tip.time),
            tip.sha,
        )
    });
    let start = usize::try_from(offset)
        .unwrap_or(usize::MAX)
        .min(tips.len());
    let end = (start + 5).min(tips.len());
    let items: Vec<_> = tips[start..end]
        .iter()
        .map(|tip| {
            json!({
                "sha":tip.sha,"short_sha":tip.sha.chars().take(12).collect::<String>(),
                "date":tip.date,"representative_ref":tip.name,"alias_count":tip.aliases,
                "independent":roots.as_ref().map(|s|s.contains(tip.sha))
            })
        })
        .collect();
    let mut warnings = vec![
        "Local tracking refs may be stale. No fetch performed.",
        "Ancestry only; squash or cherry-pick may already include the change.",
    ];
    if shallow {
        warnings.push("Shallow history may hide ancestry.")
    }
    if partial {
        warnings.push("Partial clone configuration detected. No lazy fetch performed.")
    }
    if roots.is_none() {
        warnings.push("Independent ranking skipped for partial/shallow history or over 256 tips.");
    }
    Ok(
        json!({"base":base,"base_sha":sha,"local_branches":local,"worktrees":trees,
        "independent_tips":roots.as_ref().map(|s|s.len()),
        "unmerged_remote_branches":count,"unique_tips":tips.len(),"duplicate_refs":count-tips.len(),
        "shallow":shallow,"partial":partial,"warnings":warnings,"offset":offset,
        "next_offset":(end<tips.len()).then_some(end),"items":items}),
    )
}
