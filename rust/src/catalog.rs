use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeSet;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Catalog {
    models: Vec<Model>,
    pools: Vec<Pool>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Model {
    id: String,
    name: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Pool {
    name: String,
    windows: Vec<Window>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Window {
    id: String,
    window: String,
    remaining_fraction: Option<f64>,
    reset_time: Option<String>,
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "lowercase")]
enum State {
    Available,
    Exhausted,
    Unknown,
}

impl Catalog {
    pub fn parse(models: &str, usage: &str) -> Result<Self, String> {
        let mut listed = Vec::new();
        let mut ids = BTreeSet::new();
        for line in models.lines().filter(|s| !s.trim().is_empty()) {
            let (id, name) = line.split_once('\t').ok_or("invalid model row")?;
            let name = name.trim();
            if !valid_id(id)
                || !ids.insert(id)
                || name.is_empty()
                || name.chars().any(char::is_control)
            {
                return Err("invalid or duplicate model".into());
            }
            listed.push(Model {
                id: id.into(),
                name: name.into(),
            });
        }
        if listed.is_empty() {
            return Err("empty model list".into());
        }
        let mut catalog = Self::usage_only(usage)?;
        catalog.models = listed;
        Ok(catalog)
    }

    pub(crate) fn usage_only(usage: &str) -> Result<Self, String> {
        let usage: Value = serde_json::from_str(usage).map_err(|_| "invalid usage JSON")?;
        if !matches!(usage["status"].as_str(), Some("SUCCESS" | "success"))
            || usage["command"]["name"] != "usage"
        {
            return Err("unsuccessful usage response".into());
        }
        let groups = usage["command"]["data"]["groups"]
            .as_array()
            .ok_or("missing usage groups")?;
        let mut pools = Vec::new();
        for group in groups {
            let name = group["name"]
                .as_str()
                .filter(|n| !n.trim().is_empty())
                .ok_or("missing group name")?;
            let windows = group["buckets"]
                .as_array()
                .into_iter()
                .flatten()
                .map(Window::parse)
                .collect();
            pools.push(Pool {
                name: name.into(),
                windows,
            });
        }
        Ok(Self {
            models: Vec::new(),
            pools,
        })
    }

    pub fn ids(&self) -> BTreeSet<String> {
        self.models.iter().map(|m| m.id.clone()).collect()
    }

    pub fn view(&self, now: u64) -> Value {
        let states: Vec<_> = self.pools.iter().map(|p| (p, p.state(now))).collect();
        let pools: Vec<_> = states
            .iter()
            .map(|(pool, state)| json!({"name":pool.name, "windows":pool.windows, "state":state}))
            .collect();
        let models: Vec<_> = self
            .models
            .iter()
            .map(|m| {
                let expected = match m.id.split_once('-') {
                    Some(("claude" | "gpt", rest)) if !rest.is_empty() => {
                        Some("Claude and GPT models")
                    }
                    Some(("gemini", rest)) if !rest.is_empty() => Some("Gemini Models"),
                    _ => None,
                };
                let mut matches = states
                    .iter()
                    .filter(|(p, _)| expected.is_some_and(|n| p.name.eq_ignore_ascii_case(n)));
                let (pool, state) = match (matches.next(), matches.next()) {
                    (Some((p, s)), None) => (Some(&p.name), *s),
                    _ => (None, State::Unknown),
                };
                json!({"id":m.id,"name":m.name,"pool":pool,"state":state})
            })
            .collect();
        json!({"models":models,"pools":pools})
    }
}

fn valid_id(id: &str) -> bool {
    id.starts_with(|c: char| c.is_ascii_alphanumeric())
        && id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"-._".contains(&c))
}

impl Window {
    fn parse(value: &Value) -> Self {
        let field = |key: &str| {
            value[key]
                .as_str()
                .filter(|v| valid_id(v))
                .unwrap_or_default()
                .to_owned()
        };
        let remaining_fraction = value["remaining_fraction"]
            .as_f64()
            .filter(|n| (0.0..=1.0).contains(n));
        let reset_time = value
            .get("reset_time")
            .filter(|v| {
                remaining_fraction != Some(1.0)
                    || !(v.is_null() || v.as_str() == Some("1970-01-01T00:00:00Z"))
            })
            .map(|v| {
                v.as_str()
                    .filter(|s| utc_seconds(s).is_some())
                    .unwrap_or_default()
                    .to_owned()
            });
        Self {
            id: field("id"),
            window: field("window"),
            remaining_fraction,
            reset_time,
        }
    }
}

impl Pool {
    fn state(&self, now: u64) -> State {
        let mut windows = BTreeSet::new();
        let mut ids = BTreeSet::new();
        let mut exhausted = false;
        for w in &self.windows {
            let Some(fraction) = w.remaining_fraction else {
                return State::Unknown;
            };
            if !valid_id(&w.id)
                || !ids.insert(&w.id)
                || !valid_id(&w.window)
                || !windows.insert(w.window.as_str())
                || !(0.0..=1.0).contains(&fraction)
                || w.reset_time
                    .as_ref()
                    .is_some_and(|s| utc_seconds(s).is_none_or(|t| t <= now))
            {
                return State::Unknown;
            }
            exhausted |= fraction == 0.0;
        }
        if !windows.contains("5h") || !windows.contains("weekly") {
            State::Unknown
        } else if exhausted {
            State::Exhausted
        } else {
            State::Available
        }
    }
}

// AGY emits UTC timestamps. Round fractional seconds down to expire conservatively.
pub fn utc_seconds(input: &str) -> Option<u64> {
    let raw = input.strip_suffix('Z')?;
    let date = if let Some((date, fraction)) = raw.split_once('.') {
        if fraction.is_empty() || !fraction.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        date
    } else {
        raw
    };
    let pattern = b"0000-00-00T00:00:00";
    if date.len() != pattern.len()
        || !date.bytes().zip(pattern).all(|(b, p)| {
            if *p == b'0' {
                b.is_ascii_digit()
            } else {
                b == *p
            }
        })
    {
        return None;
    }
    let year: u64 = date[..4].parse().ok()?;
    let month: usize = date[5..7].parse().ok()?;
    let day: u64 = date[8..10].parse().ok()?;
    let hour: u64 = date[11..13].parse().ok()?;
    let minute: u64 = date[14..16].parse().ok()?;
    let second: u64 = date[17..].parse().ok()?;
    let leap = year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400));
    let months = [
        31,
        28 + u64::from(leap),
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    ];
    if year < 1970
        || !(1..=12).contains(&month)
        || !(1..=months[month - 1]).contains(&day)
        || hour >= 24
        || minute >= 60
        || second >= 60
    {
        return None;
    }
    let leaps = |y: u64| y / 4 - y / 100 + y / 400;
    let days = (year - 1970) * 365 + leaps(year - 1) - leaps(1969)
        + months[..month - 1].iter().sum::<u64>()
        + day
        - 1;
    Some(days * 86400 + hour * 3600 + minute * 60 + second)
}

#[cfg(test)]
mod tests {
    use super::*;

    const MODELS: &str = "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\r\ngpt-next\tGPT Next\ngemini-4-neon-high\tGemini 4 Neon (High)\nother-v2\tOther";

    fn group(name: &str) -> Value {
        json!({"name":name,"buckets":[
            {"id":"a","window":"5h","remaining_fraction":1,"extra":"excluded"},
            {"id":"b","window":"weekly","remaining_fraction":0.25}
        ]})
    }

    fn usage(groups: Value) -> String {
        json!({"status":"success","command":{"name":"usage","data":{"groups":groups,"metadata":"excluded"}}}).to_string()
    }

    #[test]
    fn shared_limits_preserve_actual_model_list_and_exclude_metadata() {
        let mut shared = group("Claude and GPT models");
        shared["buckets"][1]["remaining_fraction"] = json!(0);
        shared["buckets"][1]["reset_time"] = json!("2026-12-19T23:39:40Z");
        let catalog =
            Catalog::parse(MODELS, &usage(json!([shared, group("Gemini Models")]))).unwrap();
        assert_eq!(
            catalog.ids(),
            BTreeSet::from(
                [
                    "claude-opus-5-5-low",
                    "gpt-next",
                    "gemini-4-neon-high",
                    "other-v2"
                ]
                .map(String::from)
            )
        );
        let encoded = serde_json::to_string(&catalog).unwrap();
        assert!(!encoded.contains("excluded"));
        let persisted: Catalog = serde_json::from_str(&encoded).unwrap();
        let view = persisted.view(1_700_000_000);
        assert_eq!(
            view["pools"][0]["windows"][1]["reset_time"],
            "2026-12-19T23:39:40Z"
        );
        let models = &view["models"];
        assert_eq!(models[0]["pool"], "Claude and GPT models");
        assert_eq!(models[0]["state"], "exhausted");
        assert_eq!(models[1]["state"], "exhausted");
        assert_eq!(models[2]["state"], "available");
        assert_eq!(models[3]["state"], "unknown");
        assert!(models[3]["pool"].is_null());
    }

    #[test]
    fn full_windows_accept_agy_no_reset_sentinels() {
        let mut pool = group("Claude and GPT models");
        for reset in [Value::Null, json!("1970-01-01T00:00:00Z")] {
            pool["buckets"][0]["reset_time"] = reset;
            let input = usage(json!([pool])).replace("success", "SUCCESS");
            let view = Catalog::parse(MODELS, &input).unwrap().view(1709164800);
            assert_eq!(view["models"][0]["state"], "available");
            assert_eq!(view["pools"][0]["windows"][0]["reset_time"], Value::Null);
        }
    }

    #[test]
    fn stale_or_invalid_reset_never_reopens_a_pool() {
        let mut pool = group("Gemini Models");
        pool["buckets"][0]["remaining_fraction"] = json!(0.5);
        for reset in [
            json!("1970-01-01T00:00:00Z"),
            json!("2024-02-29T00:00:00.001Z"),
            json!("2023-02-29T00:00:00Z"),
            json!("bad"),
            Value::Null,
        ] {
            pool["buckets"][0]["reset_time"] = reset.clone();
            let catalog = Catalog::parse(MODELS, &usage(json!([pool]))).unwrap();
            let before = if reset == "2024-02-29T00:00:00.001Z" {
                "available"
            } else {
                "unknown"
            };
            assert_eq!(catalog.view(1709164799)["models"][2]["state"], before);
            assert_eq!(catalog.view(1709164800)["models"][2]["state"], "unknown");
        }
    }

    #[test]
    fn incomplete_or_conflicting_windows_are_unknown() {
        let gemini = group("Gemini Models");
        let short = &gemini["buckets"][0];
        let long = &gemini["buckets"][1];
        for windows in [
            json!([]),
            json!([short]),
            json!([long]),
            json!([short, long, short]),
            json!([short, long, null]),
        ] {
            let mut pool = gemini.clone();
            pool["buckets"] = windows;
            let catalog = Catalog::parse(MODELS, &usage(json!([pool]))).unwrap();
            assert_eq!(catalog.view(0)["models"][2]["state"], "unknown");
        }
        for fraction in [json!(2), json!(-1), json!("0.1"), Value::Null] {
            let mut pool = gemini.clone();
            pool["buckets"][1]["remaining_fraction"] = fraction;
            let catalog = Catalog::parse(MODELS, &usage(json!([pool]))).unwrap();
            assert_eq!(catalog.view(0)["models"][2]["state"], "unknown");
        }
    }

    #[test]
    fn missing_or_ambiguous_pool_is_not_assigned() {
        let pool = group("Gemini Models");
        for groups in [
            json!([]),
            json!([pool, pool]),
            json!([group("Gemini Models Preview")]),
        ] {
            let catalog = Catalog::parse(MODELS, &usage(groups)).unwrap();
            let model = &catalog.view(0)["models"][2];
            assert!(model["pool"].is_null());
            assert_eq!(model["state"], "unknown");
        }
    }

    #[test]
    fn rejects_malformed_inputs() {
        for models in ["", "warning", "--flag\tName", "x\tA\nx\tB"] {
            assert!(Catalog::parse(models, &usage(json!([]))).is_err());
        }
        for input in [
            "{}",
            "bad",
            r#"{"status":"error","command":{"name":"usage","data":{"groups":[]}}}"#,
        ] {
            assert!(Catalog::parse(MODELS, input).is_err());
        }
    }
}
