use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct Process {
    pub pid: u32,
    pub start: u64,
    pub state: char,
    pub uid: u32,
    pub exe: String,
}

// A process's comm can contain whitespace and closing parentheses. Never use
// whitespace field 22 or existence/kill(0) alone to establish its identity.
pub fn parse_stat(raw: &str) -> Result<(u64, char), String> {
    let (_, fields) = raw.rsplit_once(") ").ok_or("bad process stat")?;
    let fields: Vec<_> = fields.split_whitespace().collect();
    let state = fields
        .first()
        .and_then(|s| s.chars().next())
        .ok_or("missing state")?;
    let start = fields
        .get(19)
        .ok_or("missing start time")?
        .parse()
        .map_err(|_| "bad start time")?;
    if matches!(state, 'Z' | 'X' | 'x') {
        return Err("process exited".into());
    }
    Ok((start, state))
}

pub fn process_same(a: &Process, b: &Process) -> bool {
    // Runnable and sleeping are both live states, not change notifications.
    a.pid == b.pid && a.start == b.start && a.uid == b.uid && a.exe == b.exe
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FileStamp {
    pub inode: u64,
    pub size: u64,
    pub seconds: i64,
    pub nanos: i64,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct Link {
    pub name: String,
    pub ifindex: String,
    pub address: String,
    pub carrier: String,
    pub flags: u64,
    pub queue_length: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Snapshot {
    pub files: BTreeMap<String, Option<FileStamp>>,
    pub state: BTreeMap<String, String>,
    pub processes: BTreeMap<String, Option<Process>>,
    pub links: Vec<Link>,
    pub network: Vec<Vec<u8>>,
    pub firewall: Vec<Vec<u8>>,
    pub mode: String,
    pub active: bool,
    pub armed: bool,
    pub kernel_trial: bool,
    pub ready_problems: Vec<String>,
}

impl Snapshot {
    pub fn reason(&self, other: &Self) -> Option<&'static str> {
        if self.files != other.files
            || self.state != other.state
            || self.active != other.active
            || self.armed != other.armed
        {
            return Some("configuration");
        }
        if self.links != other.links {
            return Some("link");
        }
        if self.processes.len() != other.processes.len() {
            return Some("process");
        }
        for (name, old) in &self.processes {
            match (old, other.processes.get(name).and_then(|v| v.as_ref())) {
                (Some(a), Some(b)) if process_same(a, b) => (),
                (None, None) => (),
                _ => return Some("process"),
            }
        }
        if self.network != other.network {
            return Some("route");
        }
        if self.firewall != other.firewall {
            return Some("firewall");
        }
        if self.mode != other.mode {
            return Some("proxy-mode");
        }
        None
    }

    pub fn healthy_to_wait(&self) -> bool {
        self.active
            && self.armed
            && self.ready_problems.is_empty()
            && self.processes.get("pppd").is_some_and(Option::is_some)
            && self.processes.get("dnsmasq").is_some_and(Option::is_some)
            && (self.state.get("runtime/lan-data-plane").map(String::as_str) != Some("mihomo")
                || self.processes.get("mihomo").is_some_and(Option::is_some)
                    && ["rule", "global"].contains(&self.mode.as_str()))
    }
}

// This gate is deliberately independent of event frequency: unchanged state
// can never request a reconciliation, even during a netlink event storm.
pub fn reconcile_reason(
    baseline: &Snapshot,
    current: &Snapshot,
    audit_due: bool,
) -> Option<&'static str> {
    if !current.healthy_to_wait() {
        return Some("not-ready");
    }
    baseline.reason(current).or(if audit_due {
        Some("safety-audit")
    } else {
        None
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn process() -> Process {
        Process {
            pid: 12,
            start: 123,
            state: 'S',
            uid: 0,
            exe: "/system/bin/pppd".into(),
        }
    }
    fn state() -> Snapshot {
        Snapshot {
            files: BTreeMap::new(),
            state: BTreeMap::new(),
            processes: BTreeMap::from([
                ("pppd".into(), Some(process())),
                ("dnsmasq".into(), Some(process())),
            ]),
            links: vec![],
            network: vec![],
            firewall: vec![],
            mode: "rule".into(),
            active: true,
            armed: true,
            kernel_trial: false,
            ready_problems: vec![],
        }
    }
    #[test]
    fn parses_comm_with_spaces_and_parentheses_and_rejects_zombies() {
        let raw = format!(
            "12 (comm with ) spaces) S {} 123 0 0",
            vec!["0"; 18].join(" ")
        );
        assert_eq!(parse_stat(&raw).unwrap(), (123, 'S'));
        assert!(parse_stat(&raw.replace(") S ", ") Z ")).is_err());
    }
    #[test]
    fn pid_reuse_is_a_change_but_scheduling_is_not() {
        let a = state();
        let mut b = a.clone();
        b.processes.get_mut("pppd").unwrap().as_mut().unwrap().state = 'R';
        assert_eq!(a.reason(&b), None);
        b.processes.get_mut("pppd").unwrap().as_mut().unwrap().start += 1;
        assert_eq!(a.reason(&b), Some("process"));
    }
    #[test]
    fn stable_state_does_not_request_repairs_for_any_number_of_events() {
        let a = state();
        for _ in 0..100_000 {
            assert_eq!(reconcile_reason(&a, &a, false), None);
        }
        assert_eq!(reconcile_reason(&a, &a, true), Some("safety-audit"));
        let mut broken = a.clone();
        broken.ready_problems.push("lan-address".into());
        assert_eq!(reconcile_reason(&broken, &broken, false), Some("not-ready"));
        let mut b = a.clone();
        b.processes.insert("dnsmasq".into(), None);
        assert_eq!(reconcile_reason(&a, &b, false), Some("not-ready"));
    }

    #[test]
    fn unavailable_controller_requests_fail_open_reconciliation_and_can_recover() {
        let mut a = state();
        a.state
            .insert("runtime/lan-data-plane".into(), "mihomo".into());
        a.processes.insert("mihomo".into(), Some(process()));
        let mut b = a.clone();
        b.mode = "unavailable".into();
        assert_eq!(reconcile_reason(&a, &b, false), Some("not-ready"));
        b.state
            .insert("runtime/lan-data-plane".into(), "direct".into());
        assert!(b.healthy_to_wait());
        let mut c = b.clone();
        c.mode = "rule".into();
        assert_eq!(reconcile_reason(&b, &c, false), Some("proxy-mode"));
    }
}
