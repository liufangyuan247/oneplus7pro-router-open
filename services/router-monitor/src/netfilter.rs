use std::collections::BTreeMap;

const OWNED: &[&str] = &[
    "OP7_INPUT",
    "OP7_FORWARD",
    "OP7_OUTPUT",
    "OP7_DNS_OUTPUT",
    "OP7_POSTROUTING",
    "OP7_TPROXY",
];
fn u16_at(b: &[u8], n: usize) -> Result<usize, String> {
    Ok(u16::from_ne_bytes(
        b.get(n..n + 2)
            .ok_or("short netfilter header")?
            .try_into()
            .unwrap(),
    ) as usize)
}
fn i32_at(b: &[u8], n: usize) -> Result<i32, String> {
    Ok(i32::from_ne_bytes(
        b.get(n..n + 4).ok_or("short target")?.try_into().unwrap(),
    ))
}
fn name(raw: &[u8]) -> Result<String, String> {
    std::str::from_utf8(raw.split(|v| *v == 0).next().unwrap_or_default())
        .map(str::to_owned)
        .map_err(|_| "invalid netfilter name".into())
}

// Linux's legacy xtables ABI is fixed for this static ARM64 build. Only GET
// operations are used. Exclude changing packet counters and unrelated chains,
// including OP7_SECURITY: this helper never owns KMS/access-boundary rules.
pub fn canonical_table(raw: &[u8], ipv6: bool, hooks: &[u32]) -> Result<Vec<Vec<u8>>, String> {
    let (target_field, next_field, counters, header) = if ipv6 {
        (140, 142, 152, 168)
    } else {
        (88, 90, 96, 112)
    };
    let mut entries = vec![];
    let mut labels = BTreeMap::<usize, String>::new();
    for (i, off) in hooks.iter().enumerate() {
        if *off != u32::MAX {
            labels.insert(*off as usize, format!("hook-{i}"));
        }
    }
    let mut offset = 0;
    while offset < raw.len() {
        let bytes = &raw[offset..];
        let next = u16_at(bytes, next_field)?;
        let target = u16_at(bytes, target_field)?;
        if next < header + 32
            || next % 8 != 0
            || target < header
            || target + 32 > next
            || offset + next > raw.len()
        {
            return Err("invalid netfilter entry bounds".into());
        }
        let entry = &raw[offset..offset + next];
        let target_size = u16_at(entry, target)?;
        if target_size < 32 || target + target_size > next {
            return Err("invalid netfilter target bounds".into());
        }
        let target_name = name(&entry[target + 2..target + 31])?;
        if target_name == "ERROR" {
            let chain = name(
                entry
                    .get(target + 32..target + 62)
                    .ok_or("short error target")?,
            )?;
            labels.insert(offset, chain.clone());
            labels.insert(offset + next, chain);
        }
        entries.push((offset, target, target_name, entry.to_vec()));
        offset += next;
    }
    let mut current = String::new();
    let mut result = vec![];
    for (offset, target, target_name, mut entry) in entries {
        if let Some(label) = labels.get(&offset) {
            current = label.clone();
        }
        let mut jump = String::new();
        let mut relative_jump = 0usize;
        if target_name.is_empty() {
            let verdict = i32_at(&entry, target + 32)?;
            if verdict >= 0 {
                let destination = verdict as usize;
                if let Some(chain) = labels.get(&destination) {
                    jump = chain.clone();
                } else if let Some((start, chain)) = labels.range(..=destination).next_back() {
                    jump = chain.clone();
                    relative_jump = destination - start;
                } else if OWNED.contains(&current.as_str()) {
                    return Err("unresolved owned netfilter jump".into());
                }
                entry[target + 32..target + 36].fill(0);
            }
        }
        if !OWNED.contains(&current.as_str()) && !OWNED.contains(&jump.as_str()) {
            continue;
        }
        entry[counters..counters + 16].fill(0);
        let comefrom = if ipv6 { 144 } else { 92 };
        entry[comefrom..counters].fill(0);
        let mut key = current.as_bytes().to_vec();
        key.push(0);
        key.extend_from_slice(jump.as_bytes());
        key.push(0);
        key.extend_from_slice(&(relative_jump as u64).to_ne_bytes());
        key.extend(entry);
        result.push(key);
    }
    Ok(result)
}

#[cfg(target_os = "linux")]
pub fn read_table(table: &str, ipv6: bool) -> Result<Vec<Vec<u8>>, String> {
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
    let family = if ipv6 { libc::AF_INET6 } else { libc::AF_INET };
    let level = if ipv6 {
        libc::IPPROTO_IPV6
    } else {
        libc::IPPROTO_IP
    };
    let fd = unsafe {
        libc::socket(
            family,
            libc::SOCK_RAW | libc::SOCK_CLOEXEC,
            libc::IPPROTO_RAW,
        )
    };
    if fd < 0 {
        return Err(format!(
            "netfilter socket: {}",
            std::io::Error::last_os_error()
        ));
    }
    let fd = unsafe { OwnedFd::from_raw_fd(fd) };
    let mut info = [0u8; 84];
    info[..table.len()].copy_from_slice(table.as_bytes());
    let mut len = info.len() as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            fd.as_raw_fd(),
            level,
            64,
            info.as_mut_ptr().cast(),
            &mut len,
        )
    } != 0
    {
        return Err(format!(
            "netfilter GET_INFO: {}",
            std::io::Error::last_os_error()
        ));
    }
    if len != 84 {
        return Err("unexpected netfilter info size".into());
    }
    let size = u32::from_ne_bytes(info[80..84].try_into().unwrap()) as usize;
    if size > 8 * 1024 * 1024 {
        return Err("netfilter table exceeds budget".into());
    }
    let valid = u32::from_ne_bytes(info[32..36].try_into().unwrap());
    let hooks: Vec<_> = (0..5)
        .map(|i| {
            if valid & (1 << i) != 0 {
                u32::from_ne_bytes(info[36 + i * 4..40 + i * 4].try_into().unwrap())
            } else {
                u32::MAX
            }
        })
        .collect();
    let mut bytes = vec![0u8; 40 + size];
    bytes[..table.len()].copy_from_slice(table.as_bytes());
    bytes[32..36].copy_from_slice(&(size as u32).to_ne_bytes());
    let mut len = bytes.len() as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            fd.as_raw_fd(),
            level,
            65,
            bytes.as_mut_ptr().cast(),
            &mut len,
        )
    } != 0
    {
        return Err(format!(
            "netfilter GET_ENTRIES: {}",
            std::io::Error::last_os_error()
        ));
    }
    if len as usize != bytes.len() {
        return Err("netfilter table changed during read".into());
    }
    canonical_table(&bytes[40..], ipv6, &hooks)
        .map_err(|e| format!("netfilter {table} IPv6={ipv6}: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn entry(chain: Option<&str>, counter: u64, verdict: i32) -> Vec<u8> {
        let size: u16 = if chain.is_some() { 176 } else { 152 };
        let mut b = vec![0; size as usize];
        b[88..90].copy_from_slice(&112u16.to_ne_bytes());
        b[90..92].copy_from_slice(&size.to_ne_bytes());
        b[96..104].copy_from_slice(&counter.to_ne_bytes());
        b[112..114].copy_from_slice(&(size - 112).to_ne_bytes());
        if let Some(name) = chain {
            b[114..119].copy_from_slice(b"ERROR");
            b[144..144 + name.len()].copy_from_slice(name.as_bytes());
        } else {
            b[144..148].copy_from_slice(&verdict.to_ne_bytes());
        }
        b
    }
    #[test]
    fn counters_and_security_chain_are_not_monitor_state() {
        let mut a = entry(Some("OP7_INPUT"), 0, 0);
        a.extend(entry(None, 1, -2));
        a.extend(entry(Some("OP7_SECURITY"), 0, 0));
        a.extend(entry(None, 1, -1));
        let mut b = entry(Some("OP7_INPUT"), 99, 0);
        b.extend(entry(None, 88, -2));
        b.extend(entry(Some("OP7_SECURITY"), 12, 0));
        b.extend(entry(None, 456, -5));
        assert_eq!(
            canonical_table(&a, false, &[]).unwrap(),
            canonical_table(&b, false, &[]).unwrap()
        );
        b[176 + 144..176 + 148].copy_from_slice(&(-1i32).to_ne_bytes());
        assert_ne!(
            canonical_table(&a, false, &[]).unwrap(),
            canonical_table(&b, false, &[]).unwrap()
        );
    }
    #[test]
    fn moving_unrelated_chains_does_not_change_managed_jump_semantics() {
        let mut a = entry(None, 0, 328);
        a.extend(entry(Some("OP7_INPUT"), 0, 0));
        a.extend(entry(None, 0, -5));
        let mut b = entry(None, 0, 656);
        b.extend(entry(Some("UNRELATED"), 0, 0));
        b.extend(entry(None, 0, -5));
        b.extend(entry(Some("OP7_INPUT"), 0, 0));
        b.extend(entry(None, 0, -5));
        assert_eq!(
            canonical_table(&a, false, &[0]).unwrap(),
            canonical_table(&b, false, &[0]).unwrap()
        );
    }
    #[test]
    fn malformed_table_is_an_error_and_not_a_healthy_empty_table() {
        assert!(canonical_table(&[0; 16], false, &[]).is_err());
        let mut e = entry(None, 0, -2);
        e[90..92].copy_from_slice(&0u16.to_ne_bytes());
        assert!(canonical_table(&e, false, &[]).is_err());
    }
}
