//! Only a lead can queue work for the native dispatcher. Plain tasks remain manual.
use crate::fleet::Key;
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct Order {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub development: Option<String>,
    pub paths: Vec<String>,
    pub worker: Option<Key>,
    pub reviewer: Option<Key>,
    pub model: Option<String>,
    pub review_model: Option<String>,
}

fn choice(v: &Value, who: &str, number: &str) -> Result<Option<Key>, String> {
    match (v.get(who), v.get(number)) {
        (None, None) => Ok(None),
        (Some(p), Some(n)) => {
            let provider = crate::slots::display_name(p.as_str().ok_or("invalid provider")?)?;
            Ok(Some(Key {
                provider,
                number: n.as_u64().filter(|n| *n > 0).ok_or("invalid slot number")?,
            }))
        }
        _ => Err("provider and slot number must be supplied together".into()),
    }
}

impl Order {
    pub fn parse(args: &Value) -> Result<Self, String> {
        let paths: Vec<String> = args
            .get("paths")
            .map(|v| serde_json::from_value(v.clone()))
            .transpose()
            .map_err(|_| "expected relative file paths")?
            .unwrap_or_default();
        if !paths.is_empty() {
            crate::candidate::validate_paths(&paths)?;
        }
        let model_id = |k: &str| -> Result<Option<String>, String> {
            args.get(k)
                .map(|v| {
                    v.as_str()
                        .filter(|s| crate::fleet::valid_model(s))
                        .map(str::to_owned)
                        .ok_or_else(|| "invalid model".into())
                })
                .transpose()
        };
        let worker = choice(args, "provider", "number")?;
        let reviewer = choice(args, "review_provider", "review_number")?;
        if let (Some(a), Some(b)) = (&worker, &reviewer)
            && crate::fleet::same_slot(a, b)
        {
            return Err("review requires another connection".into());
        }
        Ok(Self {
            development: args["development"].as_str().map(str::to_owned),
            paths,
            worker,
            reviewer,
            model: model_id("model")?,
            review_model: model_id("review_model")?,
        })
    }
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Revision {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub branch: Option<String>,
    pub base: String,
    pub commit: String,
}
