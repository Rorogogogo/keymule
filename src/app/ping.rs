//! An opt-in install count. `keymule init` asks once, in a keymule dialog
//! whose default answer is no. On yes, it sends one request to keymule's
//! website with a random install id, the version, and the OS and CPU
//! (`{"id":"3f…","version":"0.22.0","os":"macos","arch":"aarch64"}`), and
//! never again for that install. No names, paths, credentials or anything
//! from the machine. The website keeps only counts: ids go into Redis
//! HyperLogLogs, which count distinct values but can't list them.
//!
//! Never asked or sent when `DO_NOT_TRACK`, `KEYMULE_NO_PING` or `CI` is
//! set. `keymule ping on|off` changes the answer later.

use std::path::PathBuf;
use std::time::Duration;

use anyhow::Result;
use serde::{Deserialize, Serialize};

const URL: &str = "https://keymule.nomoreide.com/api/ping";
const VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct State {
    /// The question was answered (or the answer was set with `keymule ping`).
    #[serde(default)]
    pub asked: bool,
    #[serde(default)]
    pub yes: bool,
    /// Random, made on the first yes. Not derived from anything.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub id: String,
    #[serde(default)]
    pub sent: bool,
}

/// What `offer_once` did, for `keymule init` to print.
#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    /// Turned off by DO_NOT_TRACK, KEYMULE_NO_PING or CI.
    Disabled,
    /// Answered before; this is what was answered.
    AlreadyAnswered(bool),
    /// Asked now.
    Answered { yes: bool, sent: bool },
}

pub fn disabled() -> bool {
    let set = |k: &str| std::env::var(k).is_ok_and(|v| !v.is_empty() && v != "0" && v != "false");
    set("DO_NOT_TRACK") || set("KEYMULE_NO_PING") || set("CI")
}

fn path() -> Result<PathBuf> {
    Ok(crate::store::config_dir()?.join("ping.json"))
}

pub fn load() -> State {
    path()
        .ok()
        .and_then(|p| std::fs::read_to_string(p).ok())
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

fn save(s: &State) -> Result<()> {
    let p = path()?;
    if let Some(dir) = p.parent() {
        std::fs::create_dir_all(dir)?;
    }
    std::fs::write(p, serde_json::to_string_pretty(s)?)?;
    Ok(())
}

pub fn question() -> String {
    "Count this install?\n\n\
     keymule would send one anonymous ping to keymule.nomoreide.com: a random id, the \
     version and the OS. Nothing about you, your machine or your keys. It helps show whether \
     anyone uses keymule. Change your mind with keymule ping off"
        .into()
}

fn new_id() -> Result<String> {
    let mut b = [0u8; 16];
    getrandom::fill(&mut b).map_err(|e| anyhow::anyhow!("no randomness: {e}"))?;
    Ok(b.iter().map(|x| format!("{x:02x}")).collect())
}

fn os() -> &'static str {
    match std::env::consts::OS {
        "macos" => "macos",
        "linux" => "linux",
        "windows" => "windows",
        _ => "other",
    }
}

fn arch() -> &'static str {
    match std::env::consts::ARCH {
        "aarch64" => "aarch64",
        "x86_64" => "x86_64",
        _ => "other",
    }
}

/// The request body. Exactly these four fields.
pub fn payload(id: &str) -> serde_json::Value {
    serde_json::json!({ "id": id, "version": VERSION, "os": os(), "arch": arch() })
}

/// Send the ping once for this install. Best effort: waits at most five
/// seconds and never fails setup.
fn send(state: &mut State) -> bool {
    if state.sent || !state.yes || disabled() || cfg!(test) {
        return state.sent;
    }
    let body = payload(&state.id);
    // Debug builds can point it at a test server.
    #[cfg(debug_assertions)]
    let url = std::env::var("KEYMULE_PING_URL").unwrap_or_else(|_| URL.into());
    #[cfg(not(debug_assertions))]
    let url = URL.to_string();
    // Its own thread and runtime: init may already be on a tokio thread.
    let ok = std::thread::spawn(move || {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .ok()?;
        rt.block_on(async {
            let r = reqwest::Client::builder()
                .timeout(Duration::from_secs(5))
                .user_agent(format!("keymule/{VERSION}"))
                .build()
                .ok()?
                .post(url)
                .json(&body)
                .send()
                .await
                .ok()?;
            r.status().is_success().then_some(())
        })
    })
    .join()
    .ok()
    .flatten()
    .is_some();
    if ok {
        state.sent = true;
        let _ = save(state);
    }
    ok
}

/// Record a yes or no (making the id on a yes) and send on yes.
pub fn set(yes: bool) -> Result<State> {
    let mut s = load();
    s.asked = true;
    s.yes = yes;
    if yes && s.id.is_empty() {
        s.id = new_id()?;
    }
    save(&s)?;
    send(&mut s);
    Ok(s)
}

/// First setup: ask once with `ask` (a dialog), then never again. A ping
/// that failed to go out (offline) is retried on the next `keymule init`.
pub fn offer_once(ask: impl FnOnce(&str) -> Result<bool>) -> Result<Outcome> {
    if disabled() {
        return Ok(Outcome::Disabled);
    }
    let mut s = load();
    if s.asked {
        send(&mut s);
        return Ok(Outcome::AlreadyAnswered(s.yes));
    }
    let yes = ask(&question())?;
    let s = set(yes)?;
    Ok(Outcome::Answered { yes, sent: s.sent })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sends_only_four_plain_fields() {
        let p = payload("00112233445566778899aabbccddeeff");
        let keys: Vec<_> = p.as_object().unwrap().keys().cloned().collect();
        assert_eq!(keys, ["id", "version", "os", "arch"]);
        assert_eq!(p["version"], VERSION);
        assert!(["macos", "linux", "windows", "other"].contains(&p["os"].as_str().unwrap()));
    }

    #[test]
    fn ids_are_random_hex() {
        let (a, b) = (new_id().unwrap(), new_id().unwrap());
        assert_eq!(a.len(), 32);
        assert!(a.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(a, b);
    }

    #[test]
    fn old_or_missing_state_means_not_asked() {
        let s: State = serde_json::from_str("{}").unwrap();
        assert!(!s.asked && !s.yes && !s.sent && s.id.is_empty());
    }
}
