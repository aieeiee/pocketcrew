//! Per-provider slots are identities. Connections and current observations are optional.
use serde::{Deserialize, Serialize};
mod store;
pub use store::{Fleet, available, validate_endpoint};
pub(crate) use store::{same_slot, valid_model, validate_observation};

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Key {
    pub provider: String,
    pub number: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Endpoint {
    pub driver: String,
    pub profile: Option<String>,
    pub host: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Observation {
    pub signed_in: bool,
    #[serde(default)]
    pub telemetry_at: Option<u64>,
    #[serde(default)]
    pub identity: Option<String>,
    #[serde(default)]
    pub executable: bool,
    pub models: Vec<Model>,
    pub windows: Vec<Window>,
    pub note: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Model {
    pub id: String,
    pub pool: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Window {
    pub pool: String,
    pub name: String,
    pub remaining: Option<f64>,
    pub reset: Option<u64>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Entry {
    pub key: Key,
    pub endpoint: Endpoint,
    pub observed_at: Option<u64>,
    pub observation: Option<Observation>,
    pub busy_until: Option<u64>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Request {
    pub key: Option<Key>,
    pub exclude: Vec<Key>,
    #[serde(default)]
    pub include: Vec<Key>,
    pub exclude_identity: Option<String>,
    pub model: Option<String>,
    pub reserve: f64,
    pub allow_unknown: bool,
    pub ttl: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Reservation {
    pub key: Key,
    pub endpoint: Endpoint,
    pub model: String,
    pub token: String,
    pub device: Option<String>,
    pub identity: String,
}
