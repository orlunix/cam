//! Fixed-offset local scheduling matches Python's datetime.now().astimezone().
use super::{invalid, number, string};
use crate::Result;
use cam_json::{unix_json as json, UnixText, UnixValue as Value};
use chrono::{
    DateTime, Duration, FixedOffset, Local, NaiveDate, NaiveDateTime, TimeZone, Timelike,
};
use std::sync::OnceLock;

pub type Clock = DateTime<FixedOffset>;
pub fn policy() -> &'static Value {
    static POLICY: OnceLock<Value> = OnceLock::new();
    POLICY.get_or_init(|| {
        serde_json::from_str(include_str!("../../assets/schedule-policy.json"))
            .expect("embedded schedule policy")
    })
}
pub fn now() -> Clock {
    Local::now().fixed_offset()
}
pub fn iso(time: Clock) -> String {
    time.format("%Y-%m-%dT%H:%M:%S%:z").to_string()
}
pub fn parse_iso(text: &str) -> Option<Clock> {
    if let Ok(date) = DateTime::parse_from_rfc3339(text) {
        return Some(date);
    }
    let offset = *Local::now().offset();
    for pattern in [
        "%Y-%m-%dT%H:%M:%S%.f",
        "%Y-%m-%d %H:%M:%S%.f",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M",
    ] {
        if let Ok(date) = NaiveDateTime::parse_from_str(text, pattern) {
            return offset.from_local_datetime(&date).single();
        }
    }
    NaiveDate::parse_from_str(text, "%Y-%m-%d")
        .ok()?
        .and_hms_opt(0, 0, 0)
        .and_then(|date| offset.from_local_datetime(&date).single())
}
fn add(time: Clock, seconds: i64) -> Result<Clock> {
    time.checked_add_signed(Duration::milliseconds(
        seconds
            .checked_mul(1000)
            .ok_or_else(|| invalid("schedule timestamp out of range"))?,
    ))
    .ok_or_else(|| invalid("schedule timestamp out of range"))
}
pub fn duration(text: &str) -> Result<i64> {
    static PATTERN: OnceLock<regex::Regex> = OnceLock::new();
    let captures = PATTERN
        .get_or_init(|| regex::Regex::new(policy()["_DUR_RE"].as_str().unwrap()).unwrap())
        .captures(text.trim())
        .ok_or_else(|| invalid(format!("bad duration {text:?} — use Nm or Nh")))?;
    let n = captures[1]
        .parse::<i64>()
        .ok()
        .filter(|n| *n > 0)
        .ok_or_else(|| invalid("duration must be positive"))?;
    n.checked_mul(if &captures[2] == "m" { 60 } else { 3600 })
        .ok_or_else(|| invalid("duration out of range"))
}
pub fn parse(kind: &str, text: &str, time: Clock) -> Result<Value> {
    match kind {
        "every" => Ok(json!({"type":"interval","every_seconds":duration(text)?})),
        "in" => Ok(json!({"type":"once","run_at":iso(add(time,duration(text)?)?)})),
        "at" => Ok(
            json!({"type":"once","run_at":iso(parse_iso(text.trim()).ok_or_else(||invalid(format!("bad --at {text:?} — use ISO 8601 (e.g. 2026-05-12T09:30:00-07:00)")))?)}),
        ),
        "daily" => {
            static PATTERN: OnceLock<regex::Regex> = OnceLock::new();
            if !PATTERN
                .get_or_init(|| regex::Regex::new(policy()["_HHMM_RE"].as_str().unwrap()).unwrap())
                .is_match(text.trim())
            {
                return Err(invalid(format!("bad daily time {text:?} — use HH:MM")));
            }
            let (h, m) = text.trim().split_once(':').unwrap();
            Ok(
                json!({"type":"daily","time":format!("{:02}:{m}",h.parse::<u32>().map_err(|_|invalid("invalid daily hour"))?),"timezone":"local"}),
            )
        }
        _ => Err(invalid("a schedule preset is required")),
    }
}
fn daily(schedule: &Value, time: Clock) -> Result<Clock> {
    let text = schedule["time"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("00:00");
    let (h, m) = text
        .split_once(':')
        .ok_or_else(|| invalid("invalid daily time"))?;
    let mut candidate = time
        .with_hour(h.parse().map_err(|_| invalid("invalid daily hour"))?)
        .and_then(|d| d.with_minute(m.parse().ok()?))
        .and_then(|d| d.with_second(0))
        .and_then(|d| d.with_nanosecond(0))
        .ok_or_else(|| invalid("invalid daily time"))?;
    if candidate <= time {
        candidate = add(candidate, 86400)?;
    }
    Ok(candidate)
}
pub fn initial(schedule: &Value, time: Clock) -> Result<Value> {
    Ok(match string(schedule, "type") {
        "interval" => json!(iso(add(
            time,
            number(&schedule["every_seconds"], 0).max(0)
        )?)),
        "daily" => json!(iso(daily(schedule, time)?)),
        "once" => schedule.get("run_at").cloned().unwrap_or(Value::Null),
        _ => Value::Null,
    })
}
pub fn advance(schedule: &Value, time: Clock) -> Result<Value> {
    let mut schedule = schedule.clone();
    let next = match string(&schedule, "type") {
        "interval" => {
            let every = number(&schedule["every_seconds"], 0);
            if every <= 0 {
                Value::Null
            } else {
                let current = parse_iso(string(&schedule, "next_due_at")).unwrap_or(time);
                let current = if current <= time {
                    let steps = time.signed_duration_since(current).num_seconds() / every + 1;
                    add(
                        current,
                        every
                            .checked_mul(steps)
                            .ok_or_else(|| invalid("schedule interval out of range"))?,
                    )?
                } else {
                    current
                };
                json!(iso(current))
            }
        }
        "daily" => json!(iso(daily(&schedule, time)?)),
        "once" => Value::Null,
        _ => return Ok(schedule),
    };
    schedule["next_due_at"] = next;
    Ok(schedule)
}
pub fn due(record: &Value, time: Clock) -> Option<String> {
    if !super::enabled(record) {
        return None;
    }
    let next = record["schedule"]["next_due_at"].as_str()?;
    (parse_iso(next)? <= time).then(|| next.into())
}
pub fn label(record: &Value) -> String {
    let schedule = &record["schedule"];
    match string(schedule, "type") {
        "interval" => {
            let n = number(&schedule["every_seconds"], 0);
            if n != 0 && n % 3600 == 0 {
                format!("every {}h", n / 3600)
            } else if n != 0 {
                format!("every {}m", n / 60)
            } else {
                "interval".into()
            }
        }
        "daily" => format!(
            "daily {}",
            schedule["time"]
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("??:??")
        ),
        "once" => format!(
            "once @ {}",
            schedule["run_at"]
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("?")
        ),
        other => {
            if other.is_empty() {
                "?".into()
            } else {
                other.into()
            }
        }
    }
}
pub fn build_job(
    name: impl Into<UnixText>,
    schedule: &Value,
    command: Value,
    options: &Value,
    config: &Value,
    time: Clock,
    host: &str,
    creator: Value,
) -> Result<Value> {
    let name = name.into();
    let mut schedule = schedule.clone();
    if schedule.get("next_due_at").is_none() {
        schedule["next_due_at"] = initial(&schedule, time)?;
    }
    let ttl = options
        .get("ttl_days")
        .filter(|v| !v.is_null())
        .unwrap_or(&config["default_ttl_days"]);
    let expires = if options["no_expire"] == true {
        Value::Null
    } else if let Some(exp) = options["expires_at"].as_str().filter(|s| !s.is_empty()) {
        parse_iso(exp)
            .ok_or_else(|| invalid(format!("bad --expires-at {exp:?} — use ISO 8601")))?;
        json!(exp)
    } else if ttl.is_null() {
        Value::Null
    } else {
        json!(iso(add(
            time,
            super::integer(ttl)?
                .checked_mul(86400)
                .ok_or_else(|| invalid("TTL out of range"))?
        )?))
    };
    let max = options
        .get("max_attempts")
        .filter(|v| !v.is_null())
        .unwrap_or(&config["max_attempts"]);
    let stamp = iso(time);
    Ok(json!({
        "version":1,"id":super::id(),"name":name,"enabled":true,
        "kind":schedule["type"],
        "host":options["host"].as_str().filter(|s|!s.is_empty()).unwrap_or(host),
        "created_by":creator,"schedule":schedule,
        "policy":{"ttl_days":ttl,"expires_at":expires,"max_attempts":max},
        "command":command,
        "state":{
            "attempts":0,"created_at":stamp,"updated_at":stamp,
            "last_due_at":null,"last_run_id":null,"last_status":null
        }
    }))
}
pub fn build_loop(
    name: impl Into<UnixText>,
    schedule: &Value,
    prompt: &str,
    owner: &Value,
    max: Option<i64>,
    time: Clock,
) -> Result<Value> {
    let name = name.into();
    let mut schedule = schedule.clone();
    if schedule.get("next_due_at").is_none() {
        schedule["next_due_at"] = initial(&schedule, time)?;
    }
    let field = |key: &str| {
        owner["task"]
            .get(key)
            .filter(|v| !v.is_null())
            .or_else(|| owner.get(key))
            .cloned()
            .unwrap_or(json!(""))
    };
    let stamp = iso(time);
    Ok(json!({
        "id":super::id(),"name":name,"enabled":true,"executor":"monitor",
        "owner":{
            "type":"agent","agent_id":owner["id"],"agent_name":field("name"),
            "tmux_session":field("tmux_session"),"hostname":owner["hostname"].as_str().unwrap_or("")
        },
        "schedule":schedule,
        "action":{
            "type":"prompt","text":prompt,
            "delivery":{"method":"camc-msg-send","to":owner["id"],"no_wait":true,"expect_reply":false}
        },
        "policy":{
            "ttl_days":null,"expires_at":null,"max_attempts":max.unwrap_or(3),
            "busy_policy":"defer","misfire_policy":"skip"
        },
        "state":{
            "attempts":0,"created_at":stamp,"updated_at":stamp,"last_due_at":null,
            "last_dispatched_at":null,"last_msg_id":null,"last_status":null,"last_error":null
        }
    }))
}
