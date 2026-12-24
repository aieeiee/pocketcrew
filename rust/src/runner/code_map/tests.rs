use super::*;

#[test]
fn bounds_recursion_and_drops_unrelated_definitions() {
    let src = "def check(x): return valid(x)\ndef valid(x): return plain(x) and check(x)\ndef plain(x): return more(x)\ndef more(x): return x\ndef unused(): pass";
    let map = excerpts("logic.py", src, &BTreeSet::from(["check".into()]));
    assert_eq!(map.len(), 3);
    assert_eq!(map[2]["symbol"], "plain");
    assert_eq!(map[2]["depth"], 2);
}

fn resolve(path: &str, source: &str, allowed: &str) -> Links {
    let mut links = Links::new();
    references(path, source, &[allowed.into()], &mut links);
    links
}

#[test]
fn follows_qualified_python_calls_and_aliases() {
    let calls = resolve(
        "tests/check.py",
        "from tools import math as m\nfrom tools.math import unit as u\nm.round_up(u())\n# m.unused()",
        "tools/",
    );
    assert_eq!(
        calls,
        Links::from([(
            "tools/math.py".into(),
            BTreeSet::from(["unit".into(), "round_up".into()])
        )])
    );
}

#[test]
fn rejects_unapproved_neighbors_and_private_paths() {
    for name in [
        "other",
        "shared_old",
        "shared.secrets",
        "shared..etc",
        "shared/evil",
    ] {
        let src = format!("import {name} as lib\nlib.run()");
        assert!(resolve("app.py", &src, "shared/").is_empty());
    }
}

#[test]
fn follows_crate_imports_without_unrelated_exports() {
    let src = "use crate::clock::tick;\nfn run() { tick(); }";
    let calls = resolve("src/lib.rs", src, "src/clock.rs");
    let parts = excerpts(
        "src/clock.rs",
        "pub fn tick() {\n    advance();\n}\npub fn unused() {}",
        &calls["src/clock.rs"],
    );
    assert_eq!(parts.len(), 1);
    assert_eq!(parts[0]["source"], "pub fn tick() {\n    advance();\n}");
}

#[test]
fn skips_ambiguous_sensitive_and_oversized_definitions() {
    let refs = BTreeSet::from(["run".to_owned()]);
    for source in [
        "def run(): pass\ndef run(): pass",
        "def run():\n    return api_key",
        &format!("def run():\n    return '{}'", "한".repeat(900)),
    ] {
        assert!(excerpts("mod.py", source, &refs).is_empty());
    }
}

#[test]
fn class_fields_include_decorators_and_stop_at_next_definition() {
    let refs = BTreeSet::from(["Item".into()]);
    let map = excerpts(
        "records.py",
        "import dataclasses\n@dataclasses.dataclass(frozen=True)\nclass Item:\n    name: str\n\nclass Other:\n    pass",
        &refs,
    );
    assert_eq!(map[0]["line"], 2);
    assert_eq!(
        map[0]["source"],
        "@dataclasses.dataclass(frozen=True)\nclass Item:\n    name: str"
    );
}

#[test]
fn review_permission_does_not_grant_write_access() {
    let policy: Policy =
        serde_json::from_value(json!({"review_sources":["lib/"],"files":["tests/"]})).unwrap();
    let order = Order::parse(&json!({"paths":["lib/x.py"]})).unwrap();
    assert!(!policy.permits(&order));
    let empty = serde_json::to_value(Policy::default()).unwrap();
    assert!(empty.get("review_sources").is_none());
}
