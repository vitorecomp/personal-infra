//! The watch's state machine and notification texts: pure functions of the observations, no I/O.
//!
//! `State` is persisted as JSON (GPU_WATCH_STATE_FILE) in the same shape the earlier Python watcher
//! wrote (new fields only ever get defaults), so a restart or an upgrade neither repeats nor loses a
//! notification.

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Unsent notifications kept while ntfy is unreachable (the oldest are dropped first).
pub const MAX_PENDING: usize = 10;
/// A notification published later than this says how late it is.
const DELAY_NOTE_AFTER: f64 = 120.0;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Phase {
    /// No tunnel gets an HTTP answer (VM preempted, recreating or stopped, or its stack/tunnels are down).
    Down,
    /// A tunnel answers but DeepSeek is not usable yet: vLLM loading (model load, profile switch,
    /// deploy) or the LiteLLM gateway unhealthy.
    Up,
    /// DeepSeek is usable: the LiteLLM gateway answers 200 and vLLM reports healthy.
    Ready,
}

impl Phase {
    pub fn as_str(self) -> &'static str {
        match self {
            Phase::Down => "down",
            Phase::Up => "up",
            Phase::Ready => "ready",
        }
    }
}

/// How many probes in a row confirm a phase, and how long UP may last before it is reported as stuck.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Limits {
    pub down_after: u32,
    pub up_after: u32,
    /// Seconds in UP (not ready) after which one "not READY" notification is sent.
    pub stuck_after: f64,
}

/// What one probe saw. The switcher fields stay `None` unless the switcher answered with its state.
#[derive(Clone, Debug, Default, PartialEq, Serialize)]
pub struct Info {
    /// The LiteLLM gateway answered 200.
    pub gateway: bool,
    /// The gateway's HTTP status (0 = no answer).
    pub gateway_status: u16,
    /// The switcher answered 200.
    pub switcher: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub vllm: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub profile: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub gpus: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub image_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub image_ready: Option<bool>,
}

/// One queued ntfy message.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Notice {
    pub title: String,
    pub priority: String,
    pub tags: String,
    pub body: String,
    #[serde(default)]
    pub queued_at: Option<f64>,
}

/// The persisted watch state. Unknown or invalid content loads as the default (state unknown).
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct State {
    /// The last confirmed phase (`None` until the first one after the very first start).
    pub confirmed: Option<Phase>,
    /// When `confirmed` was entered.
    pub since: Option<f64>,
    /// When the machine last came up (cleared while it is down).
    pub up_since: Option<f64>,
    /// DeepSeek was ready at least once since the machine came up.
    pub ready_once: bool,
    /// The phase being confirmed and how many probes in a row saw it.
    pub candidate: Option<Phase>,
    pub streak: u32,
    /// The "not READY" notification was sent for the current UP period.
    pub stuck_notified: bool,
    pub pending: Vec<Notice>,
}

/// A confirmed change of phase, returned by [`State::step`] for logging.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Transition {
    pub from: Option<Phase>,
    pub to: Phase,
    pub silent: bool,
}

/// Derives the phase from the probes' HTTP statuses (0 = no answer) and the switcher's `/api/state` body.
/// Any HTTP answer through a tunnel means the machine is up; READY needs the gateway's 200 as well as
/// vLLM's health, because DeepSeek is only usable through the gateway.
pub fn observe(gateway_status: u16, switcher_status: u16, switcher_body: &[u8]) -> (Phase, Info) {
    let mut info = Info {
        gateway: gateway_status == 200,
        gateway_status,
        switcher: switcher_status == 200,
        ..Info::default()
    };
    if info.switcher {
        if let Ok(Value::Object(st)) = serde_json::from_slice::<Value>(switcher_body) {
            let health = st.get("health");
            let flag = |key: &str| health.and_then(|h| h.get(key)).and_then(Value::as_bool);
            info.vllm = Some(flag("vllm") == Some(true));
            info.profile = non_empty(st.get("effective"));
            info.gpus = st
                .get("gpu_count")
                .and_then(Value::as_u64)
                .filter(|n| *n > 0);
            info.image_model = non_empty(st.get("image_model"));
            info.image_ready = flag("image_server");
        }
    }
    let phase = if gateway_status == 0 && switcher_status == 0 {
        Phase::Down
    } else if info.gateway && info.vllm == Some(true) {
        Phase::Ready
    } else {
        Phase::Up
    };
    (phase, info)
}

fn non_empty(value: Option<&Value>) -> Option<String> {
    value
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
}

/// Why DeepSeek is not usable yet, e.g. "the LiteLLM gateway answers HTTP 500".
pub fn not_ready_reason(info: &Info) -> String {
    let mut why = Vec::new();
    match info.vllm {
        Some(true) => {}
        Some(false) => why.push("vLLM is still loading".to_owned()),
        None => why.push("the switcher does not report vLLM's health".to_owned()),
    }
    if !info.gateway {
        why.push(match info.gateway_status {
            0 => "the LiteLLM gateway does not answer".to_owned(),
            status => format!("the LiteLLM gateway answers HTTP {status}"),
        });
    }
    if why.is_empty() {
        "it is being confirmed".to_owned()
    } else {
        why.join(" and ")
    }
}

/// The details appended to UP / READY / started messages, e.g. "profile deepseek, 4 GPUs".
pub fn describe(info: &Info) -> String {
    let mut parts = Vec::new();
    if let Some(profile) = &info.profile {
        parts.push(format!("profile {profile}"));
    }
    if let Some(gpus) = info.gpus {
        parts.push(format!("{gpus} GPUs"));
    }
    if let Some(model) = &info.image_model {
        let status = if info.image_ready == Some(true) {
            "ready"
        } else {
            "loading"
        };
        parts.push(format!("image model {model} {status}"));
    }
    parts.join(", ")
}

/// A human duration in whole minutes: "under a minute", "45m", "3h 5m", "2d 4h" (minutes dropped from days).
pub fn duration(seconds: f64) -> String {
    let minutes = if seconds.is_finite() && seconds > 0.0 {
        (seconds / 60.0) as u64
    } else {
        0
    };
    if minutes < 1 {
        return "under a minute".to_owned();
    }
    let (days, hours, mins) = (minutes / 1440, minutes % 1440 / 60, minutes % 60);
    let mut parts = Vec::new();
    if days > 0 {
        parts.push(format!("{days}d"));
    }
    if hours > 0 {
        parts.push(format!("{hours}h"));
    }
    if mins > 0 && days == 0 {
        parts.push(format!("{mins}m"));
    }
    parts.join(" ")
}

fn notice(title: &str, priority: &str, tags: &str, body: String) -> Notice {
    Notice {
        title: title.to_owned(),
        priority: priority.to_owned(),
        tags: tags.to_owned(),
        body,
        queued_at: None,
    }
}

fn with_details(text: String, info: &Info) -> String {
    let details = describe(info);
    if details.is_empty() {
        text
    } else {
        format!("{text} ({details})")
    }
}

/// The notification for a confirmed transition, or `None` when it stays silent (ready -> up).
pub fn message(
    prev: Option<Phase>,
    new: Phase,
    state: &State,
    info: &Info,
    now: f64,
) -> Option<Notice> {
    let Some(prev) = prev else {
        // Default priority: low (2) is silent on Android.
        let mut body = format!(
            "Watching the GPU dev machine: it is {} now",
            new.as_str().to_uppercase()
        );
        if new == Phase::Up {
            body = format!("{body} ({})", not_ready_reason(info));
        }
        return Some(notice(
            "GPU watch started",
            "3",
            "eyes",
            with_details(format!("{body}."), info),
        ));
    };
    if new == Phase::Down {
        let up_for = state
            .up_since
            .map(|t| format!(" after being up for {}", duration(now - t)))
            .unwrap_or_default();
        let body = format!(
            "Its tunnels to personal-host stopped answering{up_for} \
             (Spot preemption, VM recreation, or the stack is stopped)."
        );
        return Some(notice("GPU dev machine is DOWN", "4", "red_circle", body));
    }
    let down_for = match (prev, state.since) {
        (Phase::Down, Some(since)) => format!(" after {} down", duration(now - since)),
        _ => String::new(),
    };
    match (prev, new) {
        (Phase::Down, Phase::Up) => {
            let body = format!(
                "The tunnels answer again{down_for}; DeepSeek is not READY yet: {}.",
                not_ready_reason(info)
            );
            Some(notice(
                "GPU dev machine is UP",
                "3",
                "yellow_circle",
                with_details(body, info),
            ))
        }
        (_, Phase::Ready) => {
            let (title, lead) = if prev == Phase::Down {
                (
                    "GPU dev machine is UP, DeepSeek READY",
                    format!("Back{down_for}; vLLM and the LiteLLM gateway are serving."),
                )
            } else if state.ready_once {
                (
                    "DeepSeek is READY again",
                    "vLLM and the LiteLLM gateway are serving again after a reload.".to_owned(),
                )
            } else {
                let took = state
                    .up_since
                    .map(|t| format!(" {} after the machine came up", duration(now - t)))
                    .unwrap_or_default();
                (
                    "DeepSeek is READY",
                    format!("vLLM and the LiteLLM gateway are serving{took}."),
                )
            };
            Some(notice(title, "3", "green_circle", with_details(lead, info)))
        }
        _ => None, // ready -> up: a model reload while the machine stays reachable
    }
}

/// The one-off notification when UP lasts `stuck_after` without becoming READY.
fn stuck_message(state: &State, info: &Info, now: f64) -> Notice {
    let since = state.since.unwrap_or(now);
    let after = if state.ready_once {
        "a reload began"
    } else {
        "the machine came up"
    };
    let body = format!(
        "Still not READY {} after {after}: {}.",
        duration(now - since),
        not_ready_reason(info)
    );
    notice(
        "DeepSeek is not READY",
        "4",
        "warning",
        with_details(body, info),
    )
}

/// The body as published: notes the delay when the message waited for ntfy.
pub fn delivered_body(n: &Notice, now: f64) -> String {
    match n.queued_at {
        Some(queued) if now - queued > DELAY_NOTE_AFTER => {
            format!(
                "{} (delayed {}: ntfy was unreachable)",
                n.body,
                duration(now - queued)
            )
        }
        _ => n.body.clone(),
    }
}

impl State {
    /// Streaks restart with the process; the confirmed state and pending messages do not.
    pub fn restart(&mut self) {
        self.candidate = None;
        self.streak = 0;
    }

    fn queue(&mut self, mut msg: Notice, now: f64) {
        msg.queued_at = Some(now);
        self.pending.push(msg);
        let excess = self.pending.len().saturating_sub(MAX_PENDING);
        self.pending.drain(..excess);
    }

    /// Feeds one observation. A phase only counts once seen `down_after` (down) / `up_after` (up,
    /// ready) times in a row, so a tunnel reconnect or one slow probe never notifies. Returns the
    /// confirmed transition, whose message (if any) is queued in `pending`. Also queues one "not
    /// READY" message when UP lasts `stuck_after` seconds.
    pub fn step(
        &mut self,
        observed: Phase,
        info: &Info,
        limits: Limits,
        now: f64,
    ) -> Option<Transition> {
        let transition = self.confirm(observed, info, limits, now);
        if observed == Phase::Up
            && self.confirmed == Some(Phase::Up)
            && !self.stuck_notified
            && self
                .since
                .is_some_and(|since| now - since >= limits.stuck_after)
        {
            self.queue(stuck_message(self, info, now), now);
            self.stuck_notified = true;
        }
        transition
    }

    fn confirm(
        &mut self,
        observed: Phase,
        info: &Info,
        limits: Limits,
        now: f64,
    ) -> Option<Transition> {
        if self.candidate == Some(observed) {
            self.streak = self.streak.saturating_add(1);
        } else {
            self.candidate = Some(observed);
            self.streak = 1;
        }
        let needed = if observed == Phase::Down {
            limits.down_after
        } else {
            limits.up_after
        };
        let prev = self.confirmed;
        if prev == Some(observed) || self.streak < needed {
            return None;
        }
        let msg = message(prev, observed, self, info, now);
        let silent = msg.is_none();
        if let Some(msg) = msg {
            self.queue(msg, now);
        }
        if observed == Phase::Down {
            self.up_since = None;
            self.ready_once = false;
        } else if matches!(prev, None | Some(Phase::Down)) {
            self.up_since = Some(now);
        }
        if observed == Phase::Ready {
            self.ready_once = true;
        }
        self.confirmed = Some(observed);
        self.since = Some(now);
        self.stuck_notified = false;
        Some(Transition {
            from: prev,
            to: observed,
            silent,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMITS: Limits = Limits {
        down_after: 4,
        up_after: 2,
        stuck_after: 1800.0,
    };
    const TICK: f64 = 30.0;

    /// What a probe sees in each phase (UP: vLLM still loading).
    fn info_for(phase: Phase) -> Info {
        match phase {
            Phase::Down => Info::default(),
            Phase::Up => observe(200, 200, br#"{"health":{"vllm":false}}"#).1,
            Phase::Ready => observe(200, 200, br#"{"health":{"vllm":true}}"#).1,
        }
    }

    /// Feeds `n` identical observations, one tick apart, and returns the titles queued meanwhile.
    fn feed(state: &mut State, clock: &mut f64, phase: Phase, n: usize) -> Vec<String> {
        let info = info_for(phase);
        let before = state.pending.len();
        for _ in 0..n {
            *clock += TICK;
            state.step(phase, &info, LIMITS, *clock);
        }
        state.pending[before..]
            .iter()
            .map(|n| n.title.clone())
            .collect()
    }

    #[test]
    fn durations() {
        assert_eq!(duration(-5.0), "under a minute");
        assert_eq!(duration(59.0), "under a minute");
        assert_eq!(duration(90.0), "1m");
        assert_eq!(duration(3600.0), "1h");
        assert_eq!(duration(3_660.0), "1h 1m");
        assert_eq!(duration(86_400.0 + 120.0), "1d");
        assert_eq!(duration(90_000.0), "1d 1h");
        assert_eq!(duration(f64::NAN), "under a minute");
    }

    #[test]
    fn observe_derives_the_phase() {
        let healthy = br#"{"health":{"vllm":true}}"#;
        assert_eq!(observe(0, 0, b"").0, Phase::Down);
        assert_eq!(observe(503, 0, b"").0, Phase::Up); // any HTTP answer: the machine is up
        assert_eq!(observe(200, 0, b"").0, Phase::Up);
        assert_eq!(observe(0, 200, b"not json").0, Phase::Up);
        assert_eq!(observe(0, 200, br#"[1,2]"#).0, Phase::Up);
        assert_eq!(
            observe(200, 200, br#"{"health":{"vllm":"true"}}"#).0,
            Phase::Up
        );
        // vLLM healthy is not enough: DeepSeek is only usable through the gateway.
        assert_eq!(observe(0, 200, healthy).0, Phase::Up);
        assert_eq!(observe(500, 200, healthy).0, Phase::Up);
        assert_eq!(observe(200, 200, healthy).0, Phase::Ready);
        let body = br#"{"effective":"deepseek-image","gpu_count":8,"image_model":"flux","health":{"vllm":true,"image_server":false}}"#;
        let (phase, info) = observe(200, 200, body);
        assert_eq!(phase, Phase::Ready);
        assert_eq!(
            describe(&info),
            "profile deepseek-image, 8 GPUs, image model flux loading"
        );
        assert_eq!(describe(&observe(200, 0, b"").1), "");
    }

    #[test]
    fn reasons() {
        let healthy = br#"{"health":{"vllm":true}}"#;
        let loading = br#"{"health":{"vllm":false}}"#;
        let reason = |g, s, b: &[u8]| not_ready_reason(&observe(g, s, b).1);
        assert_eq!(
            reason(500, 200, healthy),
            "the LiteLLM gateway answers HTTP 500"
        );
        assert_eq!(reason(200, 200, loading), "vLLM is still loading");
        assert_eq!(
            reason(0, 200, loading),
            "vLLM is still loading and the LiteLLM gateway does not answer"
        );
        assert_eq!(
            reason(200, 0, b""),
            "the switcher does not report vLLM's health"
        );
        assert_eq!(reason(200, 200, healthy), "it is being confirmed");
    }

    #[test]
    fn full_cycle_notifies_each_transition_once() {
        let (mut st, mut t) = (State::default(), 0.0);
        assert_eq!(feed(&mut st, &mut t, Phase::Ready, 1), Vec::<String>::new());
        assert_eq!(
            feed(&mut st, &mut t, Phase::Ready, 5),
            ["GPU watch started"]
        );
        assert!(
            st.pending[0]
                .body
                .starts_with("Watching the GPU dev machine: it is READY now.")
        );
        assert_eq!(feed(&mut st, &mut t, Phase::Down, 3), Vec::<String>::new());
        assert_eq!(
            feed(&mut st, &mut t, Phase::Down, 10),
            ["GPU dev machine is DOWN"]
        );
        assert!(st.pending[1].body.contains("after being up for 4m"));
        assert_eq!(
            feed(&mut st, &mut t, Phase::Up, 4),
            ["GPU dev machine is UP"]
        );
        assert!(
            st.pending[2]
                .body
                .contains("after 5m down; DeepSeek is not READY yet: vLLM is still loading."),
            "{}",
            st.pending[2].body
        );
        assert_eq!(
            feed(&mut st, &mut t, Phase::Ready, 2),
            ["DeepSeek is READY"]
        );
        assert!(
            st.pending[3].body.contains("2m after the machine came up"),
            "{}",
            st.pending[3].body
        );
        assert_eq!(feed(&mut st, &mut t, Phase::Up, 5), Vec::<String>::new()); // reload: silent
        assert_eq!(st.confirmed, Some(Phase::Up));
        assert_eq!(
            feed(&mut st, &mut t, Phase::Ready, 2),
            ["DeepSeek is READY again"]
        );
        assert_eq!(
            feed(&mut st, &mut t, Phase::Down, 4),
            ["GPU dev machine is DOWN"]
        );
        assert_eq!(
            feed(&mut st, &mut t, Phase::Ready, 2),
            ["GPU dev machine is UP, DeepSeek READY"]
        );
        assert!(st.pending.iter().all(|n| n.queued_at.is_some()));
    }

    #[test]
    fn a_broken_gateway_is_up_and_reported_once_when_stuck() {
        let (mut st, mut t) = (State::default(), 0.0);
        feed(&mut st, &mut t, Phase::Ready, 2);
        feed(&mut st, &mut t, Phase::Down, 4);
        // Back, vLLM healthy, gateway answering 500 (the 2026-12-04 LiteLLM dependency break).
        let (phase, info) = observe(500, 200, br#"{"health":{"vllm":true}}"#);
        assert_eq!(phase, Phase::Up);
        let mut titles = Vec::new();
        for _ in 0..200 {
            t += TICK;
            let before = st.pending.len();
            st.step(phase, &info, LIMITS, t);
            titles.extend(st.pending[before..].iter().map(|n| n.title.clone()));
        }
        assert_eq!(titles, ["GPU dev machine is UP", "DeepSeek is not READY"]);
        let stuck = st.pending.last().unwrap();
        assert_eq!(stuck.priority, "4");
        assert_eq!(
            stuck.body,
            "Still not READY 30m after the machine came up: the LiteLLM gateway answers HTTP 500."
        );
        assert_eq!(
            feed(&mut st, &mut t, Phase::Ready, 2),
            ["DeepSeek is READY"]
        );
        // A later reload that never finishes is reported again, once.
        feed(&mut st, &mut t, Phase::Up, 2);
        assert_eq!(
            feed(&mut st, &mut t, Phase::Up, 100),
            ["DeepSeek is not READY"]
        );
        assert!(
            st.pending
                .last()
                .unwrap()
                .body
                .contains("after a reload began: vLLM is still loading.")
        );
    }

    #[test]
    fn short_outages_and_blips_are_silent() {
        let (mut st, mut t) = (State::default(), 0.0);
        feed(&mut st, &mut t, Phase::Ready, 2);
        for _ in 0..5 {
            assert!(feed(&mut st, &mut t, Phase::Down, 3).is_empty());
            assert!(feed(&mut st, &mut t, Phase::Ready, 1).is_empty());
        }
        assert_eq!(st.confirmed, Some(Phase::Ready));
    }

    #[test]
    fn transitions_report_silence() {
        let mut st = State {
            confirmed: Some(Phase::Ready),
            ..State::default()
        };
        let info = Info::default();
        let limits = Limits {
            up_after: 1,
            ..LIMITS
        };
        assert_eq!(
            st.step(Phase::Up, &info, limits, 1.0),
            Some(Transition {
                from: Some(Phase::Ready),
                to: Phase::Up,
                silent: true
            })
        );
        assert_eq!(st.step(Phase::Up, &info, limits, 2.0), None);
    }

    #[test]
    fn pending_is_capped() {
        let (mut st, mut t) = (State::default(), 0.0);
        for _ in 0..8 {
            feed(&mut st, &mut t, Phase::Ready, 2);
            feed(&mut st, &mut t, Phase::Down, 4);
        }
        assert_eq!(st.pending.len(), MAX_PENDING);
        assert_eq!(st.pending.last().unwrap().title, "GPU dev machine is DOWN");
    }

    #[test]
    fn delay_note() {
        let n = Notice {
            queued_at: Some(1000.0),
            ..notice("t", "3", "x", "body".into())
        };
        assert_eq!(delivered_body(&n, 1100.0), "body");
        assert_eq!(
            delivered_body(&n, 1000.0 + 600.0),
            "body (delayed 10m: ntfy was unreachable)"
        );
    }

    #[test]
    fn loads_older_states() {
        let python = r#"{
 "candidate": "ready", "streak": 597, "confirmed": "ready", "since": 1764701497.6,
 "up_since": 1764701497.6, "ready_once": true,
 "pending": [{"title": "GPU dev machine is DOWN", "priority": "4", "tags": "red_circle", "body": "b", "queued_at": 1764701500.1}]
}"#;
        let st: State = serde_json::from_str(python).unwrap();
        assert_eq!(
            (
                st.confirmed,
                st.streak,
                st.ready_once,
                st.stuck_notified,
                st.pending.len()
            ),
            (Some(Phase::Ready), 597, true, false, 1)
        );
        let first_start: State =
            serde_json::from_str(r#"{"candidate": null, "streak": 0}"#).unwrap();
        assert_eq!(first_start, State::default());
        assert!(serde_json::from_str::<State>(r#"{"confirmed": "sideways"}"#).is_err());
        let round_trip: State = serde_json::from_str(&serde_json::to_string(&st).unwrap()).unwrap();
        assert_eq!(round_trip, st);
    }
}
