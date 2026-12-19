use super::*;
use std::collections::{BTreeMap, BTreeSet};

type Links = BTreeMap<String, BTreeSet<String>>;

#[cfg(test)]
mod tests;

fn ident(s: &str) -> bool {
    !s.is_empty() && s.len() <= 100 && s.chars().all(|c| c == '_' || c.is_alphanumeric())
}

fn references(path: &str, source: &str, allowed: &[String], links: &mut Links) {
    let rust = path.ends_with(".rs");
    if !rust && !path.ends_with(".py") {
        return;
    }
    let sep = if rust { "::" } else { "." };
    let mut names = BTreeMap::<&str, BTreeSet<&str>>::new();
    let mut used = BTreeSet::new();
    let mut imports = Vec::new();
    for raw in source.lines() {
        let line = raw
            .split(if rust { "//" } else { "#" })
            .next()
            .unwrap_or_default()
            .trim()
            .trim_end_matches(';');
        let words = line.split_whitespace().collect::<Vec<_>>();
        let (target, alias) = match words.as_slice() {
            ["from", base, "import", name, tail @ ..] if !rust => (format!("{base}.{name}"), tail),
            ["import", module, tail @ ..] if !rust => (module.to_string(), tail),
            ["use", module, tail @ ..] if rust && module.starts_with("crate::") => {
                (module[7..].to_string(), tail)
            }
            _ => {
                for token in
                    line.split(|c: char| !(c.is_alphanumeric() || c == '_' || sep.contains(c)))
                {
                    if let Some((name, field)) = token.split_once(sep) {
                        let field = field.split(sep).next().unwrap_or_default();
                        if ident(name) && ident(field) {
                            names.entry(name).or_default().insert(field);
                        }
                    }
                    used.insert(token.split(sep).next().unwrap_or_default());
                }
                continue;
            }
        };
        if target.len() > 240 || !target.split(sep).all(ident) {
            continue;
        }
        let suffix = target.rsplit(sep).next().unwrap();
        let local = match alias {
            [] => suffix,
            ["as", name] if ident(name) => name,
            _ => continue,
        };
        if imports.len() < 64 {
            imports.push((target.clone(), local.to_owned()));
        }
    }
    for (target, local) in imports {
        let mut record = |module: &str, symbol: &str| {
            let relative = module.replace(sep, "/");
            let file = if rust {
                format!("src/{relative}.rs")
            } else {
                format!("{relative}.py")
            };
            if links.len() < 24
                && allowed
                    .iter()
                    .any(|a| a == &file || a.ends_with('/') && file.starts_with(a))
                && candidate::validate_paths(std::slice::from_ref(&file)).is_ok()
            {
                links.entry(file).or_default().insert(symbol.to_string());
            }
        };
        if let Some(fields) = names.get(local.as_str()) {
            for field in fields.iter().take(24) {
                record(&target, field);
            }
        }
        if used.contains(local.as_str())
            && let Some((module, symbol)) = target.rsplit_once(sep)
        {
            record(module, symbol);
        }
    }
}

fn definition(line: &str, rust: bool) -> Option<&str> {
    let line = if rust {
        line.strip_prefix("pub ")
            .or_else(|| line.strip_prefix("pub(crate) "))
            .unwrap_or(line)
    } else {
        line
    };
    let line = line.strip_prefix("async ").unwrap_or(line);
    let (kind, rest) = line.split_once(' ')?;
    if !(if rust {
        matches!(kind, "fn" | "struct" | "enum" | "trait")
    } else {
        matches!(kind, "def" | "class")
    }) {
        return None;
    }
    rest.split(|c: char| !(c.is_alphanumeric() || c == '_'))
        .next()
        .filter(|s| ident(s))
}

fn private(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    crate::slots::looks_private(text)
        || [
            "private key",
            "password",
            "access_token",
            "refresh_token",
            "api_key",
            "api-key",
            "client_secret",
            "bearer ",
            "sk-",
            "ghp_",
            "github_pat_",
            "ya29.",
        ]
        .iter()
        .any(|key| lower.contains(key))
}

fn excerpts(file: &str, text: &str, refs: &BTreeSet<String>) -> Vec<Value> {
    let rust = file.ends_with(".rs");
    let lines: Vec<_> = text.lines().collect();
    let mut found = BTreeMap::new();
    for (i, line) in lines.iter().enumerate() {
        if let Some(name) = definition(line, rust) {
            found
                .entry(name)
                .and_modify(|v| *v = None)
                .or_insert(Some(i));
        }
    }
    let mut result = Vec::new();
    let mut pending = std::collections::VecDeque::from_iter(refs.iter().map(|s| (s.as_str(), 0)));
    while let Some((name, depth)) = pending.pop_front() {
        let Some(Some(i)) = found.remove(name) else {
            continue;
        };
        let mut start = i;
        while start > 0 && lines[start - 1].starts_with(if rust { "#[" } else { "@" }) {
            start -= 1;
        }
        let mut end = i + 1;
        while end < lines.len() {
            let line = lines[end];
            if !line.is_empty() && !line.starts_with(char::is_whitespace) {
                if rust && line.trim() == "}" {
                    end += 1;
                }
                break;
            }
            end += 1;
        }
        let body = lines[start..end].join("\n");
        let body = body.trim_end();
        if body.len() > 2000 || private(body) || (!rust && body.ends_with(':')) {
            continue;
        }
        if depth < 2 {
            let mut calls = BTreeSet::new();
            for line in &lines[i..end] {
                let code = line
                    .split(if rust { "//" } else { "#" })
                    .next()
                    .unwrap_or_default();
                for (offset, _) in code.match_indices('(') {
                    let callee = code[..offset]
                        .rsplit(|c: char| !c.is_alphanumeric() && c != '_' && c != '.')
                        .next()
                        .unwrap_or_default();
                    if let Some((symbol, _)) = found.get_key_value(callee) {
                        calls.insert(*symbol);
                    }
                }
            }
            pending.extend(calls.into_iter().take(12).map(|s| (s, depth + 1)));
        }
        result.push(json!({"path":file,"line":start+1,"symbol":name,"depth":depth,"source":body}));
        if result.len() == 24 {
            break;
        }
    }
    result
}

pub(super) fn attach(
    repo: &Path,
    commit: &str,
    changed: &Files,
    allowed: &[String],
    input: &mut Value,
) -> Result<Vec<String>, String> {
    let mut links = Links::new();
    for (path, source) in changed {
        references(path, source, allowed, &mut links);
    }
    links.retain(|path, _| !changed.contains_key(path));
    if links.is_empty() {
        return Ok(Vec::new());
    }
    let paths = links.keys().cloned().collect::<Vec<_>>();
    let sources = candidate::review_sources(repo, commit, &paths)?;
    let mut trace = Vec::new();
    let mut budget = 8192usize
        .saturating_sub(input.to_string().len() + 640)
        .min(4096);
    let mut items = sources
        .iter()
        .flat_map(|(path, text)| excerpts(path, text, &links[path]))
        .collect::<Vec<_>>();
    items.sort_by_key(|item| item["depth"].as_u64());
    for item in items {
        let path = item["path"].as_str().unwrap();
        let size = item.to_string().len() + 1;
        if size > budget || trace.len() >= 12 {
            continue;
        }
        budget -= size;
        trace.push(format!(
            "{}:{} {}",
            path,
            item["line"],
            item["symbol"].as_str().unwrap()
        ));
        if trace.len() == 1 {
            input["code_map"] = json!([]);
        }
        input["code_map"].as_array_mut().unwrap().push(item);
    }
    Ok(trace)
}
