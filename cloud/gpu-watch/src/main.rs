//! GPU dev machine watch: ntfy notifications when the machine goes down, comes up, and DeepSeek is ready.
//!
//! Runs on personal-host (cloud/gpu-watch, `network_mode: host`), where the GPU machine's reverse SSH
//! tunnels end on the loopback. Every GPU_WATCH_INTERVAL seconds it probes, without any credentials:
//!   LiteLLM   GET http://127.0.0.1:4000/health/liveliness
//!   switcher  GET http://127.0.0.1:3090/api/state   (vLLM health, effective profile, GPU count)
//! and derives one phase: down (no tunnel answers), up (a tunnel answers, DeepSeek not usable yet) or
//! ready (the gateway answers 200 and vLLM is healthy; see `watch`). Notifications: -> down (high
//! priority), down -> up, -> ready, and once per UP period that lasts GPU_WATCH_STUCK_AFTER minutes
//! without becoming ready (high priority, with the reason); ready -> up (a model reload while the
//! machine stays up) is silent. The confirmed state and any unsent notifications persist in
//! GPU_WATCH_STATE_FILE; a failed publish is retried on every tick, in order.
//!
//! Configuration (environment): NTFY_CHANNEL (topic, required), NTFY_SERVER (default https://ntfy.sh),
//! NTFY_TOKEN (optional, for a protected topic), GPU_WATCH_GATEWAY_URL, GPU_WATCH_SWITCHER_URL,
//! GPU_WATCH_INTERVAL (30), GPU_WATCH_DOWN_AFTER (4), GPU_WATCH_UP_AFTER (2),
//! GPU_WATCH_STUCK_AFTER (30, minutes), GPU_WATCH_STATE_FILE.
//! The topic is never logged.

mod watch;

use std::env;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use watch::{Info, Limits, Notice, Phase, State};

const DEFAULT_STATE_FILE: &str = "/state/state.json";
const DEFAULT_GATEWAY_URL: &str = "http://127.0.0.1:4000/health/liveliness";
const DEFAULT_SWITCHER_URL: &str = "http://127.0.0.1:3090/api/state";
const USER_AGENT: &str = concat!("personal-infra-gpu-watch/", env!("CARGO_PKG_VERSION"));
const PROBE_TIMEOUT: Duration = Duration::from_secs(5);
const PUBLISH_TIMEOUT: Duration = Duration::from_secs(15);
const PROBE_BODY_LIMIT: u64 = 256 * 1024;

const USAGE: &str = "\
Usage: gpu-watch [--once | --test-notify | --healthcheck] [--dry-run]

Notify ntfy when the GPU dev machine goes down / comes up / is ready.

  --once          Probe once, print the observed state as JSON and exit
  --dry-run       Never publish or write state; print the notifications instead
  --test-notify   Publish one test notification and exit
  --healthcheck   Exit 0 when the watch loop ran recently (container healthcheck)
  -h, --help      Show this help";

#[derive(Default)]
struct Args {
    once: bool,
    dry_run: bool,
    test_notify: bool,
    healthcheck: bool,
}

fn parse_args(args: impl IntoIterator<Item = String>) -> Result<Option<Args>, String> {
    let mut parsed = Args::default();
    for arg in args {
        match arg.as_str() {
            "--once" => parsed.once = true,
            "--dry-run" => parsed.dry_run = true,
            "--test-notify" => parsed.test_notify = true,
            "--healthcheck" => parsed.healthcheck = true,
            "-h" | "--help" => return Ok(None),
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(Some(parsed))
}

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// `2026-12-02T18:51:06Z` for a Unix time (UTC; days-to-civil from Howard Hinnant's algorithm).
fn utc_timestamp(unix: f64) -> String {
    let secs = unix.max(0.0) as i64;
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

fn log(msg: &str) {
    println!("{} {msg}", utc_timestamp(now()));
}

fn env_str(name: &str) -> String {
    env::var(name)
        .map(|v| v.trim().to_owned())
        .unwrap_or_default()
}

fn env_or(name: &str, default: &str) -> String {
    Some(env_str(name))
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| default.to_owned())
}

/// A positive count from the environment (at least 1; the default when unset or not a number).
fn env_count(name: &str, default: u32) -> u32 {
    env_str(name)
        .parse::<i64>()
        .map(|n| n.clamp(1, i64::from(u32::MAX)) as u32)
        .unwrap_or(default)
}

fn agent(timeout: Duration, use_env_proxy: bool) -> ureq::Agent {
    let mut config = ureq::Agent::config_builder()
        .timeout_global(Some(timeout))
        .http_status_as_error(false)
        .user_agent(USER_AGENT);
    if !use_env_proxy {
        config = config.proxy(None); // loopback probes never go through a proxy
    }
    config.build().into()
}

// ---------------------------------------------------------------------------
// Probe
// ---------------------------------------------------------------------------

struct Prober {
    agent: ureq::Agent,
    gateway_url: String,
    switcher_url: String,
}

impl Prober {
    fn from_env() -> Self {
        Prober {
            agent: agent(PROBE_TIMEOUT, false),
            gateway_url: env_or("GPU_WATCH_GATEWAY_URL", DEFAULT_GATEWAY_URL),
            switcher_url: env_or("GPU_WATCH_SWITCHER_URL", DEFAULT_SWITCHER_URL),
        }
    }

    /// HTTP status (0 = no answer) and, for a 200, the body (empty when unreadable or too large).
    fn fetch(&self, url: &str) -> (u16, Vec<u8>) {
        match self.agent.get(url).call() {
            Ok(mut resp) => {
                let status = resp.status().as_u16();
                let body = if status == 200 {
                    resp.body_mut()
                        .with_config()
                        .limit(PROBE_BODY_LIMIT)
                        .read_to_vec()
                        .unwrap_or_default()
                } else {
                    Vec::new()
                };
                (status, body)
            }
            Err(_) => (0, Vec::new()),
        }
    }

    fn probe(&self) -> (Phase, Info) {
        let (gateway, _) = self.fetch(&self.gateway_url);
        let (switcher, body) = self.fetch(&self.switcher_url);
        watch::observe(gateway, switcher, &body)
    }
}

// ---------------------------------------------------------------------------
// ntfy
// ---------------------------------------------------------------------------

/// Percent-encodes everything but RFC 3986 unreserved characters (the topic is one path segment).
fn encode_segment(segment: &str) -> String {
    segment
        .bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                char::from(b).to_string()
            }
            _ => format!("%{b:02X}"),
        })
        .collect()
}

struct Ntfy {
    agent: ureq::Agent,
    url: String,
    token: String,
    /// Strings that must never reach the log (the topic, raw and encoded).
    secrets: Vec<String>,
}

impl Ntfy {
    fn new(server: &str, topic: &str, token: String) -> Self {
        let encoded = encode_segment(topic);
        Ntfy {
            agent: agent(PUBLISH_TIMEOUT, true),
            url: format!("{}/{encoded}", server.trim_end_matches('/')),
            token,
            secrets: [topic.to_owned(), encoded]
                .into_iter()
                .filter(|s| !s.is_empty())
                .collect(),
        }
    }

    fn redact(&self, text: String) -> String {
        self.secrets
            .iter()
            .fold(text, |acc, s| acc.replace(s.as_str(), "<topic>"))
    }

    fn publish(&self, n: &Notice, body: &str) -> bool {
        let mut req = self
            .agent
            .post(&self.url)
            .header("Title", &n.title)
            .header("Priority", &n.priority)
            .header("Tags", &n.tags);
        if !self.token.is_empty() {
            req = req.header("Authorization", format!("Bearer {}", self.token));
        }
        match req.send(body) {
            Ok(resp) if resp.status().is_success() => true,
            Ok(resp) => {
                log(&format!(
                    "[error] ntfy publish failed: HTTP {}",
                    resp.status().as_u16()
                ));
                false
            }
            Err(err) => {
                log(&format!(
                    "[error] ntfy publish failed: {}",
                    self.redact(err.to_string())
                ));
                false
            }
        }
    }
}

/// Publishes the pending notifications in order; stops at the first failure (retried next tick).
fn flush(state: &mut State, ntfy: Option<&Ntfy>, now: f64) {
    while let Some(n) = state.pending.first() {
        let body = watch::delivered_body(n, now);
        match ntfy {
            None => log(&format!("[dry-run] would notify: {}: {body}", n.title)),
            Some(ntfy) if ntfy.publish(n, &body) => log(&format!("notified: {}", n.title)),
            Some(_) => return,
        }
        state.pending.remove(0);
    }
}

// ---------------------------------------------------------------------------
// Persistence
// ---------------------------------------------------------------------------

/// The saved state, or the default (state unknown) when missing or unreadable.
fn load_state(path: &Path) -> State {
    fs::read(path)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
        .unwrap_or_default()
}

fn save_state(path: &Path, state: &State) -> io::Result<()> {
    let tmp = path.with_extension("tmp");
    fs::write(
        &tmp,
        serde_json::to_vec_pretty(state).map_err(io::Error::other)?,
    )?;
    fs::rename(&tmp, path)
}

/// Healthy when the loop touched the heartbeat within three intervals (plus slack for a slow publish).
fn healthcheck(heartbeat: &Path, interval: u32) -> ExitCode {
    let max_age = Duration::from_secs(3 * u64::from(interval) + 30);
    match fs::metadata(heartbeat).and_then(|m| m.modified()) {
        Ok(mtime) => match SystemTime::now().duration_since(mtime) {
            Ok(age) if age >= max_age => ExitCode::FAILURE,
            _ => ExitCode::SUCCESS, // fresh, or written "in the future"
        },
        Err(_) => ExitCode::FAILURE,
    }
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

#[derive(Serialize)]
struct Observation<'a> {
    state: Phase,
    #[serde(flatten)]
    info: &'a Info,
}

fn main() -> ExitCode {
    let args = match parse_args(env::args().skip(1)) {
        Ok(Some(args)) => args,
        Ok(None) => {
            println!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        Err(err) => {
            eprintln!("{err}\n\n{USAGE}");
            return ExitCode::from(2);
        }
    };

    let interval = env_count("GPU_WATCH_INTERVAL", 30);
    let state_file = PathBuf::from(env_or("GPU_WATCH_STATE_FILE", DEFAULT_STATE_FILE));
    let heartbeat = state_file.with_file_name("heartbeat");
    if args.healthcheck {
        return healthcheck(&heartbeat, interval);
    }

    let prober = Prober::from_env();
    if args.once {
        let (state, info) = prober.probe();
        match serde_json::to_string(&Observation { state, info: &info }) {
            Ok(json) => println!("{json}"),
            Err(err) => {
                eprintln!("[error] cannot encode the observation: {err}");
                return ExitCode::FAILURE;
            }
        }
        return ExitCode::SUCCESS;
    }

    let topic = env_str("NTFY_CHANNEL");
    if topic.is_empty() && !args.dry_run {
        log("[error] NTFY_CHANNEL is not set");
        return ExitCode::from(2);
    }
    let ntfy = (!args.dry_run).then(|| {
        Ntfy::new(
            &env_or("NTFY_SERVER", "https://ntfy.sh"),
            &topic,
            env_str("NTFY_TOKEN"),
        )
    });

    if args.test_notify {
        let test = Notice {
            title: "GPU watch test".into(),
            priority: "3".into(),
            tags: "test_tube".into(),
            body: "Test notification from personal-host.".into(),
            queued_at: None,
        };
        let outcome = match &ntfy {
            None => Some("(dry-run)"),
            Some(ntfy) => ntfy.publish(&test, &test.body).then_some("sent"),
        };
        log(&format!(
            "test notification {}",
            outcome.unwrap_or("FAILED")
        ));
        return if outcome.is_some() {
            ExitCode::SUCCESS
        } else {
            ExitCode::FAILURE
        };
    }

    let limits = Limits {
        down_after: env_count("GPU_WATCH_DOWN_AFTER", 4),
        up_after: env_count("GPU_WATCH_UP_AFTER", 2),
        stuck_after: 60.0 * f64::from(env_count("GPU_WATCH_STUCK_AFTER", 30)),
    };
    let mut state = if args.dry_run {
        State::default()
    } else {
        load_state(&state_file)
    };
    state.restart();
    log(&format!(
        "watching (every {interval}s; down after {}, up/ready after {} probes in a row; not-ready alert after {}m; last state: {})",
        limits.down_after,
        limits.up_after,
        limits.stuck_after / 60.0,
        state.confirmed.map_or("unknown", Phase::as_str)
    ));
    loop {
        let now = now();
        let (observed, info) = prober.probe();
        if let Some(t) = state.step(observed, &info, limits, now) {
            let from = t.from.map_or("unknown", Phase::as_str);
            log(&format!(
                "state {from} -> {}{}",
                t.to.as_str(),
                if t.silent { " (silent)" } else { "" }
            ));
        }
        flush(&mut state, ntfy.as_ref(), now);
        if !args.dry_run {
            if let Err(err) =
                save_state(&state_file, &state).and_then(|()| fs::write(&heartbeat, b""))
            {
                log(&format!(
                    "[error] cannot write {}: {err}",
                    state_file.display()
                ));
            }
        }
        thread::sleep(Duration::from_secs(u64::from(interval)));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timestamps() {
        assert_eq!(utc_timestamp(0.0), "1970-01-01T00:00:00Z");
        assert_eq!(utc_timestamp(951_782_400.0), "2000-02-29T00:00:00Z");
        assert_eq!(utc_timestamp(1_796_237_466.9), "2026-12-02T18:51:06Z");
    }

    #[test]
    fn topic_encoding() {
        assert_eq!(encode_segment("abc-DEF_1.2~"), "abc-DEF_1.2~");
        assert_eq!(encode_segment("a b/c?é"), "a%20b%2Fc%3F%C3%A9");
    }

    #[test]
    fn redaction_hides_the_topic() {
        let ntfy = Ntfy::new("https://ntfy.sh/", "my topic", String::new());
        assert_eq!(ntfy.url, "https://ntfy.sh/my%20topic");
        assert_eq!(
            ntfy.redact("POST https://ntfy.sh/my%20topic: my topic".into()),
            "POST https://ntfy.sh/<topic>: <topic>"
        );
    }

    #[test]
    fn arguments() {
        let parse = |a: &[&str]| parse_args(a.iter().map(|s| s.to_string()));
        assert!(
            parse(&["--once", "--dry-run"])
                .unwrap()
                .is_some_and(|a| a.once && a.dry_run && !a.test_notify)
        );
        assert!(parse(&["--help"]).unwrap().is_none());
        assert!(parse(&["--bogus"]).is_err());
    }
}
