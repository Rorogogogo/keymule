//! When a token stops working. keymule learns the date from the service
//! where it says (GitHub sends `github-authentication-token-expiration` on
//! every response), or the user sets it (`keymule edit NAME --expires`).
//! The date lives in credentials.toml: it's a reminder, not a rule, so an
//! edited file can't do harm with it.
//!
//! Dates are calendar days in UTC, written `YYYY-MM-DD`.

use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Result, bail};

use crate::store::Store;

/// Warn this many days ahead.
pub const SOON_DAYS: i64 = 7;

/// GitHub's header with a fine-grained or classic token's expiry,
/// e.g. `2026-12-31 23:59:59 UTC` (absent for tokens that never expire).
pub const GITHUB_HEADER: &str = "github-authentication-token-expiration";

/// Days since 1970-01-01 for a calendar date (Howard Hinnant's algorithm).
fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m as i64 + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// `YYYY-MM-DD` for days since 1970-01-01.
fn civil_from_days(z: i64) -> String {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}")
}

/// The day number of a date that starts `YYYY-MM-DD` (anything after it,
/// like GitHub's ` 23:59:59 UTC`, is ignored). None if it isn't a real date.
fn day_of(s: &str) -> Option<i64> {
    let s = s.trim();
    let date = s.get(..10)?;
    let rest = &s[10..];
    if !(rest.is_empty() || rest.starts_with([' ', 'T'])) {
        return None;
    }
    let mut parts = date.split('-');
    let (y, m, d) = (parts.next()?, parts.next()?, parts.next()?);
    if y.len() != 4 || m.len() != 2 || d.len() != 2 {
        return None;
    }
    let (y, m, d): (i64, u32, u32) = (y.parse().ok()?, m.parse().ok()?, d.parse().ok()?);
    if !(1..=12).contains(&m) || d == 0 {
        return None;
    }
    let n = days_from_civil(y, m, d);
    // Rejects 2026-02-30 and the like: it wouldn't come back the same.
    (civil_from_days(n) == date).then_some(n)
}

/// A date as keymule stores it, `YYYY-MM-DD`.
pub fn normalize(s: &str) -> Option<String> {
    day_of(s).map(civil_from_days)
}

/// Parse what the user typed for `--expires`: a date, or `none` / empty to
/// clear it.
pub fn parse_input(s: &str) -> Result<Option<String>> {
    let t = s.trim();
    if t.is_empty() || t.eq_ignore_ascii_case("none") || t.eq_ignore_ascii_case("never") {
        return Ok(None);
    }
    match normalize(t) {
        Some(d) => Ok(Some(d)),
        None => bail!("expiry should be a date like 2027-01-31 (or none)"),
    }
}

fn today() -> i64 {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    secs.div_euclid(86_400)
}

/// Days from today until `date`: 0 on the day, negative once it's past.
pub fn days_left(date: &str) -> Option<i64> {
    days_left_at(date, today())
}

fn days_left_at(date: &str, today: i64) -> Option<i64> {
    day_of(date).map(|d| d - today)
}

/// "expires in 5 days", "expires today", "expired 3 days ago".
pub fn describe(days: i64) -> String {
    match days {
        d if d < -1 => format!("expired {} days ago", -d),
        -1 => "expired yesterday".into(),
        0 => "expires today".into(),
        1 => "expires tomorrow".into(),
        d => format!("expires in {d} days"),
    }
}

/// True when it's time to tell the user.
pub fn is_soon(days: i64) -> bool {
    days <= SOON_DAYS
}

/// The expiry a response announces, if any.
pub fn from_headers(headers: &reqwest::header::HeaderMap) -> Option<String> {
    headers
        .get(GITHUB_HEADER)
        .and_then(|v| v.to_str().ok())
        .and_then(normalize)
}

/// Remember what the service said about `name`'s expiry. Best effort: a
/// failure here never fails the request it came from.
pub fn note(name: &str, date: Option<&str>) {
    if cfg!(test) {
        return; // unit tests would write to the real credentials.toml
    }
    let Ok(mut store) = Store::load() else { return };
    let Some(cred) = store.creds.get_mut(name) else {
        return;
    };
    let date = date.map(str::to_string);
    if cred.expires != date {
        cred.expires = date;
        let _ = store.save();
    }
}

/// After a rotate: the old token's date no longer applies. Keep the stored
/// date only if verifying the new token just put a different one there.
pub fn forget_unless_relearned(name: &str, old: Option<&str>) {
    if cfg!(test) {
        return;
    }
    let now = Store::load()
        .ok()
        .and_then(|s| s.creds.get(name).and_then(|c| c.expires.clone()));
    if now.is_some() && now.as_deref() == old {
        note(name, None);
    }
}

/// Credentials that expire within [`SOON_DAYS`] (or already have), soonest
/// first.
// Only the macOS menu bar uses it.
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub fn soon(store: &Store) -> Vec<(String, i64)> {
    let mut out: Vec<_> = store
        .creds
        .iter()
        .filter_map(|(name, c)| {
            let days = days_left(c.expires.as_deref()?)?;
            is_soon(days).then(|| (name.clone(), days))
        })
        .collect();
    out.sort_by_key(|(n, d)| (*d, n.clone()));
    out
}

/// The menu bar's line for [`soon`]'s list, in menu title case:
/// "github Expires in 3 Days…", "2 Tokens Expire Soon…".
// Only the macOS menu bar uses it.
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub fn menu_text(soon: &[(String, i64)]) -> Option<String> {
    match soon {
        [] => None,
        [(name, days)] => {
            let when = match *days {
                d if d < 0 => "Has Expired".to_string(),
                0 => "Expires Today".to_string(),
                1 => "Expires Tomorrow".to_string(),
                d => format!("Expires in {d} Days"),
            };
            Some(format!("⚠ {name} {when}…"))
        }
        many if many.iter().any(|(_, d)| *d < 0) => {
            Some(format!("⚠ {} Tokens Expired or Expiring…", many.len()))
        }
        many => Some(format!("⚠ {} Tokens Expire This Week…", many.len())),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn menu_line() {
        assert_eq!(menu_text(&[]), None);
        assert_eq!(
            menu_text(&[("github".into(), 3)]).unwrap(),
            "⚠ github Expires in 3 Days…"
        );
        assert_eq!(
            menu_text(&[("github".into(), -2)]).unwrap(),
            "⚠ github Has Expired…"
        );
        assert_eq!(
            menu_text(&[("a".into(), 1), ("b".into(), 6)]).unwrap(),
            "⚠ 2 Tokens Expire This Week…"
        );
    }

    #[test]
    fn reads_dates_and_githubs_header() {
        assert_eq!(normalize("2026-12-31"), Some("2026-12-31".into()));
        assert_eq!(
            normalize("2026-12-31 23:59:59 UTC"),
            Some("2026-12-31".into())
        );
        assert_eq!(normalize("2027-02-28T00:00:00Z"), Some("2027-02-28".into()));
        assert_eq!(normalize("2028-02-29"), Some("2028-02-29".into()));
        for bad in [
            "2027-02-29",
            "2026-13-01",
            "2026-00-10",
            "26-12-31",
            "2026-12-31x",
            "soon",
        ] {
            assert_eq!(normalize(bad), None, "{bad}");
        }
    }

    #[test]
    fn counts_days_across_months_and_years() {
        let today = day_of("2026-12-29").unwrap();
        assert_eq!(days_left_at("2026-12-29", today), Some(0));
        assert_eq!(days_left_at("2027-01-05", today), Some(7));
        assert_eq!(days_left_at("2026-12-26", today), Some(-3));
        assert_eq!(civil_from_days(0), "1970-01-01");
        assert_eq!(day_of("1970-01-01"), Some(0));
    }

    #[test]
    fn says_it_plainly() {
        assert_eq!(describe(5), "expires in 5 days");
        assert_eq!(describe(1), "expires tomorrow");
        assert_eq!(describe(0), "expires today");
        assert_eq!(describe(-1), "expired yesterday");
        assert_eq!(describe(-4), "expired 4 days ago");
        assert!(is_soon(7) && is_soon(-2) && !is_soon(8));
    }

    #[test]
    fn user_input_can_clear_it() {
        assert_eq!(parse_input("none").unwrap(), None);
        assert_eq!(parse_input("").unwrap(), None);
        assert_eq!(
            parse_input(" 2027-01-31 ").unwrap(),
            Some("2027-01-31".into())
        );
        assert!(parse_input("next month").is_err());
    }

    #[test]
    fn takes_the_header_from_a_response() {
        let mut h = reqwest::header::HeaderMap::new();
        assert_eq!(from_headers(&h), None);
        h.insert(GITHUB_HEADER, "2027-03-01 08:00:00 UTC".parse().unwrap());
        assert_eq!(from_headers(&h), Some("2027-03-01".into()));
    }
}
