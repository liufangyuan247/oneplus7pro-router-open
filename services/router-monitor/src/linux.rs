use crate::{model::*, netfilter};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::{Read, Write},
    net::{SocketAddr, TcpStream},
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::fs::MetadataExt,
    },
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

pub const GROUPS: u32 = 1 | 8 | 0x10 | 0x40 | 0x80 | 0x100 | 0x400 | 0x40000;
const HOME: &str = "/data/data/com.termux/files/home";
const ROUTE_TABLES: &[u32] = &[100, 254, 2022, 2023];
const RULE_PRIORITIES: &[u32] = &[4990, 4995, 5000, 8099, 9000];

pub fn deny_process_creation() -> Result<(), String> {
    // Kernel enforcement makes the no-fork budget survive future accidental
    // Command/thread additions. The monitor is intentionally single-threaded.
    let arch = if cfg!(target_arch = "aarch64") {
        0xc00000b7
    } else {
        0xc000003e
    };
    let denied = [
        libc::SYS_clone as u32,
        libc::SYS_execve as u32,
        libc::SYS_execveat as u32,
        libc::SYS_unshare as u32,
        libc::SYS_setns as u32,
        435,
    ];
    #[cfg(target_arch = "x86_64")]
    let denied = denied
        .into_iter()
        .chain([libc::SYS_fork as u32, libc::SYS_vfork as u32]);
    let mut filters = vec![
        libc::sock_filter {
            code: 0x20,
            jt: 0,
            jf: 0,
            k: 4,
        },
        libc::sock_filter {
            code: 0x15,
            jt: 1,
            jf: 0,
            k: arch,
        },
        libc::sock_filter {
            code: 0x06,
            jt: 0,
            jf: 0,
            k: 0,
        },
        libc::sock_filter {
            code: 0x20,
            jt: 0,
            jf: 0,
            k: 0,
        },
    ];
    for nr in denied {
        filters.push(libc::sock_filter {
            code: 0x15,
            jt: 0,
            jf: 1,
            k: nr,
        });
        filters.push(libc::sock_filter {
            code: 0x06,
            jt: 0,
            jf: 0,
            k: 0x00050000 | libc::EPERM as u32,
        });
    }
    filters.push(libc::sock_filter {
        code: 0x06,
        jt: 0,
        jf: 0,
        k: 0x7fff0000,
    });
    let program = libc::sock_fprog {
        len: filters.len() as u16,
        filter: filters.as_mut_ptr(),
    };
    if unsafe { libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) } != 0
        || unsafe { libc::prctl(libc::PR_SET_SECCOMP, 2, &program) } != 0
    {
        return Err("kernel no-fork enforcement unavailable".into());
    }
    Ok(())
}

pub fn netlink(groups: u32) -> Result<OwnedFd, String> {
    let raw = unsafe {
        libc::socket(
            libc::AF_NETLINK,
            libc::SOCK_RAW | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
            libc::NETLINK_ROUTE,
        )
    };
    if raw < 0 {
        return Err(format!(
            "netlink socket: {}",
            std::io::Error::last_os_error()
        ));
    }
    let fd = unsafe { OwnedFd::from_raw_fd(raw) };
    let mut addr: libc::sockaddr_nl = unsafe { std::mem::zeroed() };
    addr.nl_family = libc::AF_NETLINK as u16;
    addr.nl_groups = groups;
    if unsafe {
        libc::bind(
            fd.as_raw_fd(),
            (&addr as *const libc::sockaddr_nl).cast(),
            std::mem::size_of_val(&addr) as u32,
        )
    } != 0
    {
        return Err(format!("netlink bind: {}", std::io::Error::last_os_error()));
    }
    Ok(fd)
}

fn align(n: usize) -> usize {
    (n + 3) & !3
}
fn u32_at(raw: &[u8], n: usize) -> Result<u32, String> {
    Ok(u32::from_ne_bytes(
        raw.get(n..n + 4)
            .ok_or("short netlink value")?
            .try_into()
            .unwrap(),
    ))
}
fn attrs(raw: &[u8]) -> Result<BTreeMap<u16, Vec<u8>>, String> {
    let mut out = BTreeMap::new();
    let mut i = 0;
    while i + 4 <= raw.len() {
        let len = u16::from_ne_bytes(raw[i..i + 2].try_into().unwrap()) as usize;
        let kind = u16::from_ne_bytes(raw[i + 2..i + 4].try_into().unwrap()) & 0x3fff;
        if len < 4 || i + len > raw.len() {
            return Err("invalid netlink attribute".into());
        }
        out.insert(kind, raw[i + 4..i + len].to_vec());
        i += align(len);
    }
    Ok(out)
}

pub fn canonical_message(
    kind: u16,
    payload: &[u8],
    indexes: &BTreeSet<u32>,
) -> Result<Option<Vec<u8>>, String> {
    let header = if kind == 20 {
        8
    } else if kind == 36 {
        20
    } else {
        12
    };
    if payload.len() < header {
        return Err("short netlink message".into());
    }
    if kind != 36 && ![2, 10].contains(&payload[0]) {
        return Ok(None);
    }
    let mut attributes = attrs(&payload[header..])?;
    let mut fixed = payload[..header].to_vec();
    match kind {
        24 => {
            let table = attributes
                .get(&15)
                .map(|v| u32_at(v, 0))
                .transpose()?
                .unwrap_or(payload[4] as u32);
            if !ROUTE_TABLES.contains(&table) || u32_at(payload, 8)? & 0x200 != 0 {
                return Ok(None);
            }
            attributes.remove(&12); // RTA_CACHEINFO: traffic counters/timestamps.
            attributes.remove(&23); // RTA_EXPIRES: a countdown, not config drift.
            fixed[8..12].fill(0); // Notification/offload flags aren't policy.
        }
        32 => {
            let priority = attributes
                .get(&6)
                .map(|v| u32_at(v, 0))
                .transpose()?
                .unwrap_or(0);
            if !RULE_PRIORITIES.contains(&priority) {
                return Ok(None);
            }
        }
        20 => {
            if !indexes.contains(&u32_at(payload, 4)?) {
                return Ok(None);
            }
            attributes.remove(&6); // IFA_CACHEINFO includes changing lifetimes.
        }
        36 => {
            if !indexes.contains(&u32_at(payload, 4)?) {
                return Ok(None);
            }
            attributes.retain(|kind, _| [1, 2, 8].contains(kind));
            fixed[16..20].fill(0); // tcm_info is a runtime reference count.
        }
        _ => return Ok(None),
    }
    let mut value = kind.to_ne_bytes().to_vec();
    value.extend(fixed);
    for (kind, bytes) in attributes {
        value.extend(kind.to_ne_bytes());
        value.extend((bytes.len() as u32).to_ne_bytes());
        value.extend(bytes);
    }
    Ok(Some(value))
}

fn dump(kind: u16, family: u8, seq: u32, indexes: &BTreeSet<u32>) -> Result<Vec<Vec<u8>>, String> {
    let fd = netlink(0)?;
    let body = if kind == 22 {
        8
    } else if kind == 38 {
        20
    } else {
        12
    };
    let mut message = vec![0u8; 16 + body];
    message[..4].copy_from_slice(&((16 + body) as u32).to_ne_bytes());
    message[4..6].copy_from_slice(&kind.to_ne_bytes());
    message[6..8].copy_from_slice(&0x301u16.to_ne_bytes());
    message[8..12].copy_from_slice(&seq.to_ne_bytes());
    message[16] = family;
    let mut kernel: libc::sockaddr_nl = unsafe { std::mem::zeroed() };
    kernel.nl_family = libc::AF_NETLINK as u16;
    if unsafe {
        libc::sendto(
            fd.as_raw_fd(),
            message.as_ptr().cast(),
            message.len(),
            0,
            (&kernel as *const libc::sockaddr_nl).cast(),
            std::mem::size_of_val(&kernel) as u32,
        )
    } < 0
    {
        return Err("netlink dump send failed".into());
    }
    let until = Instant::now() + Duration::from_millis(600);
    let mut result = vec![];
    loop {
        if Instant::now() >= until {
            return Err("netlink dump timed out".into());
        }
        let mut poll = libc::pollfd {
            fd: fd.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        if unsafe { libc::poll(&mut poll, 1, 100) } < 0 {
            return Err("netlink dump poll failed".into());
        }
        if poll.revents == 0 {
            continue;
        }
        let mut raw = vec![0; 65536];
        let n = unsafe {
            libc::recv(
                fd.as_raw_fd(),
                raw.as_mut_ptr().cast(),
                raw.len(),
                libc::MSG_TRUNC,
            )
        };
        if n < 0 || n as usize > raw.len() {
            return Err("netlink dump truncated/unavailable".into());
        }
        raw.truncate(n as usize);
        let mut i = 0;
        while i + 16 <= raw.len() {
            let len = u32_at(&raw, i)? as usize;
            if len < 16 || i + len > raw.len() {
                return Err("malformed netlink dump".into());
            }
            let record = &raw[i..i + len];
            let kind = u16::from_ne_bytes(record[4..6].try_into().unwrap());
            if u32_at(record, 8)? == seq {
                let flags = u16::from_ne_bytes(record[6..8].try_into().unwrap());
                if flags & 0x10 != 0 {
                    return Err("netlink dump interrupted by concurrent change".into());
                }
                if kind == 3 {
                    return Ok(result);
                }
                if kind == 2 {
                    return Err("netlink dump rejected".into());
                }
                if let Some(v) = canonical_message(kind, &record[16..], indexes)? {
                    result.push(v);
                }
            }
            i += align(len);
            if result.len() > 8192 {
                return Err("netlink dump exceeds budget".into());
            }
        }
    }
}

fn line(path: &Path) -> String {
    fs::read_to_string(path).unwrap_or_default().trim().into()
}

fn decoded(value: &[u8]) -> Result<(u16, &[u8], BTreeMap<u16, Vec<u8>>), String> {
    let kind = u16::from_ne_bytes(
        value
            .get(..2)
            .ok_or("short canonical state")?
            .try_into()
            .unwrap(),
    );
    let head = if kind == 20 {
        8
    } else if kind == 36 {
        20
    } else {
        12
    };
    let fixed = value.get(2..2 + head).ok_or("short canonical header")?;
    let mut offset = 2 + head;
    let mut attrs = BTreeMap::new();
    while offset < value.len() {
        let kind = u16::from_ne_bytes(
            value
                .get(offset..offset + 2)
                .ok_or("short canonical attr")?
                .try_into()
                .unwrap(),
        );
        let len = u32_at(value, offset + 2)? as usize;
        offset += 6;
        attrs.insert(
            kind,
            value
                .get(offset..offset + len)
                .ok_or("short canonical value")?
                .to_vec(),
        );
        offset += len;
    }
    Ok((kind, fixed, attrs))
}

fn readiness(
    network: &[Vec<u8>],
    firewall: &[Vec<u8>],
    links: &[Link],
    roles: &str,
    plane: &str,
) -> Result<Vec<String>, String> {
    let roles: Vec<_> = roles.split_whitespace().collect();
    if roles.len() != 3 {
        return Ok(vec!["interface-roles".into()]);
    }
    let index = |name: &str| {
        links
            .iter()
            .find(|l| l.name == name)
            .and_then(|l| l.ifindex.parse::<u32>().ok())
            .unwrap_or(0)
    };
    let (wan, lan, ppp) = (index(roles[0]), index(roles[1]), index(roles[2]));
    let mut needed = BTreeSet::from([
        "lan-address",
        "modem-address",
        "lan-route",
        "modem-route",
        "wan-default",
        "main-v4-default",
        "main-v6-default",
        "wan-rule",
    ]);
    if plane == "mihomo" {
        needed.insert("proxy-rule");
    }
    for value in network {
        let (kind, f, a) = decoded(value)?;
        let number = |key: u16| a.get(&key).and_then(|v| u32_at(v, 0).ok()).unwrap_or(0);
        if kind == 20 && f[0] == 2 && f[1] == 24 {
            let local = a.get(&2).or_else(|| a.get(&1));
            if u32_at(f, 4)? == lan && local.is_some_and(|v| v == &[192, 168, 2, 1]) {
                needed.remove("lan-address");
            }
            if u32_at(f, 4)? == wan && local.is_some_and(|v| v == &[192, 168, 1, 2]) {
                needed.remove("modem-address");
            }
        }
        if kind == 24 {
            let table = if a.contains_key(&15) {
                number(15)
            } else {
                f[4] as u32
            };
            let direct = a.get(&5).is_none_or(|v| v.iter().all(|b| *b == 0));
            if f[7] == 1 && direct && f[1] == 0 && number(4) == ppp && ppp != 0 {
                if table == 100 && number(6) == 0 && f[0] == 2 {
                    needed.remove("wan-default");
                }
                if table == 254 && number(6) == 50 {
                    needed.remove(if f[0] == 2 {
                        "main-v4-default"
                    } else {
                        "main-v6-default"
                    });
                }
            }
            if table == 100 && f[0] == 2 && f[1] == 24 && number(6) == 0 && direct {
                if number(4) == lan
                    && a.get(&1).is_some_and(|v| v == &[192, 168, 2, 0])
                    && a.get(&7).is_some_and(|v| v == &[192, 168, 2, 1])
                {
                    needed.remove("lan-route");
                }
                if number(4) == wan
                    && a.get(&1).is_some_and(|v| v == &[192, 168, 1, 0])
                    && a.get(&7).is_some_and(|v| v == &[192, 168, 1, 2])
                {
                    needed.remove("modem-route");
                }
            }
        }
        if kind == 32 && f[0] == 2 {
            let table = if a.contains_key(&15) {
                number(15)
            } else {
                f[4] as u32
            };
            if number(6) == 9000 && table == 100 {
                needed.remove("wan-rule");
            }
            if number(6) == 5000
                && table == 2022
                && f[2] == 24
                && a.get(&2).is_some_and(|v| v == &[192, 168, 2, 0])
            {
                needed.remove("proxy-rule");
            }
        }
    }
    let mut problems: Vec<String> = needed.into_iter().map(str::to_owned).collect();
    for name in [roles[0], roles[1], roles[2]] {
        if !links
            .iter()
            .any(|l| l.name == name && l.flags & 1 != 0 && (l.carrier == "1" || name == roles[2]))
        {
            problems.push("link-not-up".into());
        }
    }
    for (table, chain) in [
        ("false/filter", "OP7_INPUT"),
        ("false/filter", "OP7_FORWARD"),
        ("false/filter", "OP7_OUTPUT"),
        ("false/nat", "OP7_DNS_OUTPUT"),
        ("false/nat", "OP7_POSTROUTING"),
        ("true/filter", "OP7_INPUT"),
        ("true/filter", "OP7_FORWARD"),
    ] {
        if !firewall.iter().any(|v| {
            let fields: Vec<_> = v.split(|b| *b == 0).take(3).collect();
            fields.len() == 3
                && fields[0] == table.as_bytes()
                && fields[1].starts_with(b"hook-")
                && fields[2] == chain.as_bytes()
        }) {
            problems.push(format!("hook:{table}/{chain}"));
        }
    }
    Ok(problems)
}
fn stamp(path: &Path) -> Option<FileStamp> {
    fs::metadata(path).ok().map(|m| FileStamp {
        inode: m.ino(),
        size: m.len(),
        seconds: m.mtime(),
        nanos: m.mtime_nsec(),
    })
}

pub fn process(pid: u32) -> Option<Process> {
    let dir = PathBuf::from(format!("/proc/{pid}"));
    let (start, state) = parse_stat(&fs::read_to_string(dir.join("stat")).ok()?).ok()?;
    let status = fs::read_to_string(dir.join("status")).ok()?;
    let uid = status
        .lines()
        .find(|s| s.starts_with("Uid:"))?
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()?;
    // readlink avoids the cmdline-read spin observed on disappearing processes
    // on this kernel. A PID and executable/start-time together pin identity.
    let exe = fs::read_link(dir.join("exe"))
        .ok()?
        .to_string_lossy()
        .to_string();
    Some(Process {
        pid,
        start,
        state,
        uid,
        exe,
    })
}

fn tracked_process(pidfile: &Path, expected: &str) -> Option<Process> {
    let pid = line(pidfile).parse().ok()?;
    let p = process(pid)?;
    if Path::new(&p.exe).file_name()?.to_str()? != expected {
        return None;
    }
    Some(p)
}

fn mihomo_process() -> Option<Process> {
    if let Some(p) = tracked_process(
        &PathBuf::from(format!("{HOME}/router-data/mihomo/supervised-core.pid")),
        "mihomo",
    ) {
        if p.uid == 0 {
            return Some(p);
        }
    }
    let status = fs::read(format!(
        "{HOME}/router-stack/services/mihomo/supervise/status"
    ))
    .ok()?;
    let pid = u32_at(&status, 12).ok()?;
    let p = process(pid)?;
    if p.uid != 0 || Path::new(&p.exe).file_name()?.to_str()? != "mihomo" {
        return None;
    }
    Some(p)
}

fn mode() -> Result<String, String> {
    let addr: SocketAddr = "127.0.0.1:9091".parse().unwrap();
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(250))
        .map_err(|_| "controller unavailable")?;
    stream
        .set_read_timeout(Some(Duration::from_millis(250)))
        .map_err(|_| "controller timeout option failed")?;
    stream
        .set_write_timeout(Some(Duration::from_millis(250)))
        .map_err(|_| "controller timeout option failed")?;
    stream
        .write_all(b"GET /configs HTTP/1.0\r\nHost: 127.0.0.1:9091\r\nConnection: close\r\n\r\n")
        .map_err(|_| "controller request failed")?;
    let mut raw = vec![];
    stream
        .take(2 * 1024 * 1024)
        .read_to_end(&mut raw)
        .map_err(|_| "controller response failed")?;
    let split = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or("controller response has no headers")?;
    if !raw[..split].starts_with(b"HTTP/1.0 200") && !raw[..split].starts_with(b"HTTP/1.1 200") {
        return Err("controller rejected request".into());
    }
    let value: serde_json::Value =
        serde_json::from_slice(&raw[split + 4..]).map_err(|_| "controller JSON invalid")?;
    let mode = value["mode"].as_str().ok_or("controller mode missing")?;
    if !["rule", "global", "direct"].contains(&mode) {
        return Err("controller mode unsupported".into());
    }
    Ok(mode.into())
}

pub fn snapshot(base: &Path, net_class: &Path) -> Result<Snapshot, String> {
    let mut files = BTreeMap::new();
    files.insert("config".into(), stamp(&base.join("config")));
    let mut state = BTreeMap::new();
    for name in [
        "pppd.pid",
        "dnsmasq.pid",
        "runtime/interfaces",
        "runtime/lan-data-plane",
        "runtime/dnsmasq-policy",
        "runtime/pppoe-backend",
        "runtime/pppoe-kernel-proven",
    ] {
        state.insert(name.into(), line(&base.join(name)));
    }
    state.insert(
        "mihomo/runtime-mode".into(),
        line(&PathBuf::from(format!(
            "{HOME}/router-data/mihomo/runtime-mode"
        ))),
    );
    for name in ["config.yaml"] {
        files.insert(
            format!("mihomo/{name}"),
            stamp(&PathBuf::from(format!("{HOME}/router-data/mihomo/{name}"))),
        );
    }
    let mut names: BTreeSet<String> = line(&base.join("runtime/interfaces"))
        .split_whitespace()
        .map(str::to_owned)
        .collect();
    names.insert("op7tun".into());
    names.insert("wlan0".into());
    for entry in fs::read_dir(net_class).map_err(|_| "network sysfs unavailable")? {
        let name = entry
            .map_err(|_| "network sysfs changed")?
            .file_name()
            .to_string_lossy()
            .to_string();
        if name.starts_with("eth") || name.starts_with("ppp") {
            names.insert(name);
        }
    }
    let mut links = vec![];
    let mut indexes = BTreeSet::new();
    for name in names {
        let path = net_class.join(&name);
        if !path.exists() {
            continue;
        }
        let ifindex = line(&path.join("ifindex"));
        if let Ok(value) = ifindex.parse() {
            indexes.insert(value);
        }
        let flags = u64::from_str_radix(line(&path.join("flags")).trim_start_matches("0x"), 16)
            .map_err(|_| "link flags unreadable")?
            & 0x10041;
        links.push(Link {
            name,
            ifindex,
            address: line(&path.join("address")),
            carrier: line(&path.join("carrier")),
            flags,
            queue_length: line(&path.join("tx_queue_len")),
        });
    }
    let mut network = vec![];
    for (i, (kind, family)) in [
        (26, 2),
        (26, 10),
        (34, 2),
        (34, 10),
        (22, 2),
        (22, 10),
        (38, 0),
    ]
    .into_iter()
    .enumerate()
    {
        network.extend(dump(kind, family, 100 + i as u32, &indexes)?);
    }
    network.sort();
    let mut firewall = vec![];
    for (ipv6, table) in [
        (false, "filter"),
        (false, "nat"),
        (false, "mangle"),
        (true, "filter"),
    ] {
        let mut entries = netfilter::read_table(table, ipv6)?;
        for entry in &mut entries {
            let mut key = format!("{ipv6}/{table}\0").into_bytes();
            key.append(entry);
            *entry = key;
        }
        firewall.extend(entries);
    }
    let mihomo = mihomo_process();
    let mode = if mihomo.is_some() {
        mode().unwrap_or_else(|_| "unavailable".into())
    } else {
        "stopped".into()
    };
    let processes = BTreeMap::from([
        (
            "pppd".into(),
            tracked_process(&base.join("pppd.pid"), "pppd"),
        ),
        (
            "dnsmasq".into(),
            tracked_process(&base.join("dnsmasq.pid"), "dnsmasq"),
        ),
        ("mihomo".into(), mihomo),
    ]);
    let ready_problems = readiness(
        &network,
        &firewall,
        &links,
        &line(&base.join("runtime/interfaces")),
        &line(&base.join("runtime/lan-data-plane")),
    )?;
    Ok(Snapshot {
        files,
        state,
        processes,
        links,
        network,
        firewall,
        mode,
        active: base.join("active").is_file(),
        armed: base.join("armed").is_file(),
        kernel_trial: line(&base.join("runtime/pppoe-backend")) == "kernel"
            && !base.join("runtime/pppoe-kernel-proven").exists(),
        ready_problems,
    })
}

pub fn drain(fd: i32) -> Result<u64, String> {
    let mut count = 0;
    let mut bytes = [0u8; 65536];
    loop {
        let n = unsafe { libc::read(fd, bytes.as_mut_ptr().cast(), bytes.len()) };
        if n > 0 {
            count += 1;
            if count >= 128 {
                break;
            }
        } else if n < 0 && std::io::Error::last_os_error().kind() == std::io::ErrorKind::WouldBlock
        {
            break;
        } else if n < 0 {
            return Err("event socket overflow/unavailable".into());
        } else {
            break;
        }
    }
    Ok(count)
}

pub fn drain_inotify(fd: i32) -> Result<u64, String> {
    let mut count = 0;
    let mut bytes = [0u8; 65536];
    loop {
        let n = unsafe { libc::read(fd, bytes.as_mut_ptr().cast(), bytes.len()) };
        if n < 0 && std::io::Error::last_os_error().kind() == std::io::ErrorKind::WouldBlock {
            break;
        }
        if n <= 0 {
            return Err("inotify read failed".into());
        }
        let mut i = 0;
        while i + 16 <= n as usize {
            let mask = u32_at(&bytes, i + 4)?;
            let len = u32_at(&bytes, i + 12)? as usize;
            if i + 16 + len > n as usize {
                return Err("inotify record truncated".into());
            }
            if mask & (libc::IN_Q_OVERFLOW | libc::IN_DELETE_SELF | libc::IN_MOVE_SELF) != 0 {
                return Err("inotify watch lost/overflowed".into());
            }
            let name = &bytes[i + 16..i + 16 + len];
            let name = name.split(|v| *v == 0).next().unwrap_or_default();
            if [
                b"config".as_slice(),
                b"armed",
                b"active",
                b"pppd.pid",
                b"dnsmasq.pid",
                b"interfaces",
                b"lan-data-plane",
                b"dnsmasq-policy",
                b"pppoe-backend",
                b"pppoe-kernel-proven",
                b"runtime-mode",
                b"config.yaml",
            ]
            .contains(&name)
            {
                count += 1;
            }
            i += 16 + len;
        }
    }
    Ok(count)
}

pub fn inotify(base: &Path) -> Result<OwnedFd, String> {
    use std::ffi::CString;
    let raw = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
    if raw < 0 {
        return Err("inotify unavailable".into());
    }
    let fd = unsafe { OwnedFd::from_raw_fd(raw) };
    for path in [
        base.to_path_buf(),
        base.join("runtime"),
        PathBuf::from(format!("{HOME}/router-data/mihomo")),
    ] {
        let value =
            CString::new(path.as_os_str().as_encoded_bytes()).map_err(|_| "invalid watch path")?;
        if unsafe {
            libc::inotify_add_watch(
                fd.as_raw_fd(),
                value.as_ptr(),
                libc::IN_CREATE
                    | libc::IN_DELETE
                    | libc::IN_MOVED_TO
                    | libc::IN_MOVED_FROM
                    | libc::IN_CLOSE_WRITE
                    | libc::IN_DELETE_SELF
                    | libc::IN_MOVE_SELF,
            )
        } < 0
        {
            return Err("inotify watch unavailable".into());
        }
    }
    Ok(fd)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn attr(kind: u16, value: &[u8]) -> Vec<u8> {
        let mut b = ((value.len() + 4) as u16).to_ne_bytes().to_vec();
        b.extend(kind.to_ne_bytes());
        b.extend(value);
        b.resize(align(b.len()), 0);
        b
    }
    #[test]
    fn route_cache_counters_do_not_trigger_reconciliation() {
        let mut a = vec![0; 12];
        a[0] = 2;
        a[4] = 100;
        a.extend(attr(4, &3u32.to_ne_bytes()));
        a.extend(attr(12, &[1; 32]));
        let mut b = vec![0; 12];
        b[0] = 2;
        b[4] = 100;
        b.extend(attr(4, &3u32.to_ne_bytes()));
        b.extend(attr(12, &[99; 32]));
        assert_eq!(
            canonical_message(24, &a, &BTreeSet::new()).unwrap(),
            canonical_message(24, &b, &BTreeSet::new()).unwrap()
        );
        b[16..20].copy_from_slice(&4u32.to_ne_bytes());
        assert_ne!(
            canonical_message(24, &a, &BTreeSet::new()).unwrap(),
            canonical_message(24, &b, &BTreeSet::new()).unwrap()
        );
    }
    #[test]
    fn offline_required_network_state_and_missing_objects() {
        let ids = BTreeSet::from([2, 3, 4]);
        let mut records = vec![];
        for (idx, ip) in [(2, [192, 168, 1, 2]), (3, [192, 168, 2, 1])] {
            let mut b = vec![0; 8];
            b[0] = 2;
            b[1] = 24;
            b[4..8].copy_from_slice(&(idx as u32).to_ne_bytes());
            b.extend(attr(2, &ip));
            records.push(canonical_message(20, &b, &ids).unwrap().unwrap());
        }
        for (family, table, prefix, iface, dst, src, metric) in [
            (
                2,
                100,
                24,
                3,
                Some([192, 168, 2, 0]),
                Some([192, 168, 2, 1]),
                0,
            ),
            (
                2,
                100,
                24,
                2,
                Some([192, 168, 1, 0]),
                Some([192, 168, 1, 2]),
                0,
            ),
            (2, 100, 0, 4, None, None, 0),
            (2, 254, 0, 4, None, None, 50),
            (10, 254, 0, 4, None, None, 50),
        ] {
            let mut b = vec![0; 12];
            b[0] = family;
            b[1] = prefix;
            b[4] = table;
            b[7] = 1;
            b.extend(attr(4, &(iface as u32).to_ne_bytes()));
            b.extend(attr(6, &(metric as u32).to_ne_bytes()));
            if let Some(ip) = dst {
                b.extend(attr(1, &ip));
            }
            if let Some(ip) = src {
                b.extend(attr(7, &ip));
            }
            records.push(canonical_message(24, &b, &ids).unwrap().unwrap());
        }
        let mut rule = vec![0; 12];
        rule[0] = 2;
        rule[4] = 100;
        rule.extend(attr(6, &9000u32.to_ne_bytes()));
        records.push(canonical_message(32, &rule, &ids).unwrap().unwrap());
        let mut fw = vec![];
        for (table, chain) in [
            ("false/filter", "OP7_INPUT"),
            ("false/filter", "OP7_FORWARD"),
            ("false/filter", "OP7_OUTPUT"),
            ("false/nat", "OP7_DNS_OUTPUT"),
            ("false/nat", "OP7_POSTROUTING"),
            ("true/filter", "OP7_INPUT"),
            ("true/filter", "OP7_FORWARD"),
        ] {
            fw.push(format!("{table}\0hook-1\0{chain}\0").into_bytes());
        }
        let links: Vec<_> = [("wan", 2), ("lan", 3), ("ppp", 4)]
            .into_iter()
            .map(|(name, index)| Link {
                name: name.into(),
                ifindex: index.to_string(),
                address: "".into(),
                carrier: "1".into(),
                flags: 1,
                queue_length: "1024".into(),
            })
            .collect();
        assert!(readiness(&records, &fw, &links, "wan lan ppp", "direct")
            .unwrap()
            .is_empty());
        for index in 0..records.len() {
            let mut broken = records.clone();
            broken.remove(index);
            assert!(
                !readiness(&broken, &fw, &links, "wan lan ppp", "direct")
                    .unwrap()
                    .is_empty(),
                "removed required record {index}"
            );
        }
        for index in 0..fw.len() {
            let mut broken = fw.clone();
            broken.remove(index);
            assert!(
                !readiness(&records, &broken, &links, "wan lan ppp", "direct")
                    .unwrap()
                    .is_empty()
            );
        }
        let mut broken = links.clone();
        broken[0].carrier = "0".into();
        assert!(!readiness(&records, &fw, &broken, "wan lan ppp", "direct")
            .unwrap()
            .is_empty());
    }

    #[test]
    fn queue_stats_and_reference_counts_are_not_policy_changes() {
        let mut a = vec![0; 20];
        a[4..8].copy_from_slice(&4u32.to_ne_bytes());
        a.extend(attr(1, b"fq_codel\0"));
        a.extend(attr(3, &[1; 32]));
        let mut b = vec![0; 20];
        b[4..8].copy_from_slice(&4u32.to_ne_bytes());
        b[16..20].copy_from_slice(&99u32.to_ne_bytes());
        b.extend(attr(1, b"fq_codel\0"));
        b.extend(attr(3, &[88; 32]));
        let ids = BTreeSet::from([4]);
        assert_eq!(
            canonical_message(36, &a, &ids).unwrap(),
            canonical_message(36, &b, &ids).unwrap()
        );
        let mut changed = vec![0; 20];
        changed[4..8].copy_from_slice(&4u32.to_ne_bytes());
        changed.extend(attr(1, b"pfifo\0"));
        assert_ne!(
            canonical_message(36, &a, &ids).unwrap(),
            canonical_message(36, &changed, &ids).unwrap()
        );
    }

    #[test]
    fn unrelated_android_tables_are_ignored() {
        let mut a = vec![0; 12];
        a[0] = 2;
        a[4] = 42;
        assert_eq!(canonical_message(24, &a, &BTreeSet::new()).unwrap(), None);
    }
}
