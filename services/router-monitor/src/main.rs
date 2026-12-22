#[cfg(not(target_os = "linux"))]
fn main() {
    eprintln!("Runtime requires Linux/Android; pure state tests run on any host.");
    std::process::exit(2);
}

#[cfg(target_os = "linux")]
fn main() {
    if let Err(error) = runtime::run() {
        eprintln!("router-monitor: {error}");
        std::process::exit(1);
    }
}

#[cfg(target_os = "linux")]
mod runtime {
    use router_monitor::{
        linux,
        model::{self, Snapshot},
    };
    use std::{
        fs,
        io::{self, Write},
        os::fd::AsRawFd,
        path::PathBuf,
        time::{Duration, Instant},
    };

    fn emit(value: &str) -> Result<(), String> {
        let mut out = io::stdout().lock();
        writeln!(out, "{value}").map_err(|_| "parent output closed")?;
        out.flush().map_err(|_| "parent output closed".into())
    }
    fn option(args: &[String], name: &str) -> Option<String> {
        args.windows(2).find(|v| v[0] == name).map(|v| v[1].clone())
    }
    fn report(
        base: &PathBuf,
        probes: u64,
        events: u64,
        notifications: u64,
        armed: bool,
        reason: &str,
    ) {
        let value = serde_json::json!({"version":env!("CARGO_PKG_VERSION"),"pid":std::process::id(),"probes":probes,"events":events,"notifications":notifications,"armed":armed,"lastReason":reason,"forks":0});
        let target = base.join("runtime/native-monitor.json");
        let tmp = base.join("runtime/native-monitor.json.new");
        if let Ok(bytes) = serde_json::to_vec(&value) {
            if fs::write(&tmp, bytes).is_ok() {
                let _ = fs::rename(tmp, target);
            }
        }
    }
    pub fn run() -> Result<(), String> {
        let args: Vec<String> = std::env::args().collect();
        let action = args.get(1).map(String::as_str).unwrap_or("probe");
        if action == "--version" {
            println!("router-monitor {}", env!("CARGO_PKG_VERSION"));
            return Ok(());
        }
        linux::deny_process_creation()?;
        if action == "self-test-fork-denial" {
            let result = unsafe { libc::syscall(libc::SYS_clone, libc::SIGCHLD, 0, 0, 0, 0) };
            if result == 0 {
                unsafe { libc::_exit(0) }
            }
            if result > 0 {
                unsafe { libc::waitpid(result as i32, std::ptr::null_mut(), 0) };
                return Err("clone was not blocked".into());
            }
            if io::Error::last_os_error().raw_os_error() != Some(libc::EPERM) {
                return Err("clone denial not verified".into());
            }
            let path =
                std::ffi::CString::new("/nonexistent/router-monitor-exec-denial-test").unwrap();
            unsafe { libc::execve(path.as_ptr(), std::ptr::null(), std::ptr::null()) };
            if io::Error::last_os_error().raw_os_error() != Some(libc::EPERM) {
                return Err("exec denial not verified".into());
            }
            println!("KERNEL_FORK_EXEC_DENIAL_OK");
            return Ok(());
        }
        let base =
            PathBuf::from(option(&args, "--base").unwrap_or("/data/adb/router-network".into()));
        let net = PathBuf::from(option(&args, "--net-class").unwrap_or("/sys/class/net".into()));
        if action == "probe" {
            let snapshot = linux::snapshot(&base, &net)?;
            println!(
                "{}",
                serde_json::json!({"ready":snapshot.healthy_to_wait(),"problems":snapshot.ready_problems,"mode":snapshot.mode,"links":snapshot.links.len(),"routesAndRules":snapshot.network.len(),"firewallEntries":snapshot.firewall.len(),"processes":snapshot.processes})
            );
            return if snapshot.healthy_to_wait() {
                Ok(())
            } else {
                Err("router not ready for native waiting".into())
            };
        }
        if action != "watch" && action != "observe" {
            return Err("expected probe, observe, or watch".into());
        }
        let parent: u32 = option(&args, "--parent")
            .unwrap_or_else(|| unsafe { libc::getppid() }.to_string())
            .parse()
            .map_err(|_| "invalid parent")?;
        let parent_identity = linux::process(parent).ok_or("parent unavailable")?;
        let limit: u64 = option(&args, "--seconds")
            .unwrap_or("60".into())
            .parse()
            .map_err(|_| "invalid duration")?;
        let socket = linux::netlink(linux::GROUPS)?;
        let inotify = linux::inotify(&base)?;
        let mut baseline: Option<Snapshot> = if action == "observe" {
            Some(linux::snapshot(&base, &net)?)
        } else {
            None
        };
        let start = Instant::now();
        let mut audit = Instant::now() + Duration::from_secs(300);
        let mut next_probe = Instant::now() + Duration::from_secs(5);
        let mut next_report = Instant::now();
        let mut next_heartbeat = Instant::now() + Duration::from_secs(2);
        let mut probes = 0;
        let mut events = 0;
        let mut notifications = 0;
        let mut reason = "startup";
        let mut input = Vec::new();
        if action == "watch" {
            emit("READY 1")?;
        }
        loop {
            if !linux::process(parent).is_some_and(|p| model::process_same(&parent_identity, &p)) {
                return Ok(());
            }
            if action == "observe" && start.elapsed() >= Duration::from_secs(limit) {
                println!(
                    "{}",
                    serde_json::json!({"probes":probes,"events":events,"notifications":notifications,"lastReason":reason,"forks":0,"seconds":start.elapsed().as_secs_f64()})
                );
                return Ok(());
            }
            let mut fds = [
                libc::pollfd {
                    fd: 0,
                    events: if action == "watch" { libc::POLLIN } else { 0 },
                    revents: 0,
                },
                libc::pollfd {
                    fd: socket.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                },
                libc::pollfd {
                    fd: inotify.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                },
            ];
            let rc = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, 500) };
            if rc < 0 {
                if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err("event poll failed".into());
            }
            if action == "watch"
                && fds[0].revents & (libc::POLLHUP | libc::POLLERR) != 0
                && fds[0].revents & libc::POLLIN == 0
            {
                return Ok(());
            }
            if action == "watch" && fds[0].revents & libc::POLLIN != 0 {
                let mut bytes = [0u8; 128];
                let n = unsafe { libc::read(0, bytes.as_mut_ptr().cast(), bytes.len()) };
                if n <= 0 {
                    return Ok(());
                }
                input.extend_from_slice(&bytes[..n as usize]);
                if input.len() > 256 {
                    return Err("protocol input exceeds budget".into());
                }
                while let Some(end) = input.iter().position(|b| *b == b'\n') {
                    let line = String::from_utf8(input.drain(..=end).collect())
                        .map_err(|_| "invalid protocol")?;
                    if line.trim() != "ARM" {
                        return Err("invalid protocol command".into());
                    }
                    linux::drain(socket.as_raw_fd())?;
                    linux::drain_inotify(inotify.as_raw_fd())?;
                    let snapshot = linux::snapshot(&base, &net)?;
                    probes += 1;
                    let seconds = if snapshot.kernel_trial { 5 } else { 300 };
                    audit = Instant::now() + Duration::from_secs(seconds);
                    baseline = Some(snapshot);
                    next_probe = Instant::now() + Duration::from_secs(5);
                    reason = "armed";
                    emit("ARMED 1")?;
                    next_heartbeat = Instant::now() + Duration::from_secs(2);
                }
            }
            let mut dirty = false;
            for (i, fd) in fds[1..].iter().enumerate() {
                if fd.revents & libc::POLLIN != 0 {
                    let n = if i == 0 {
                        linux::drain(fd.fd)?
                    } else {
                        linux::drain_inotify(fd.fd)?
                    };
                    events += n;
                    dirty |= n > 0;
                }
                if fd.revents & (libc::POLLHUP | libc::POLLERR) != 0 {
                    return Err("event listener failed".into());
                }
            }
            let now = Instant::now();
            // Debounce bursts and bound probes to 1 Hz. State equality, not raw
            // event count, is the gate for waking the parent shell.
            if dirty && next_probe > now + Duration::from_secs(1) {
                next_probe = now + Duration::from_secs(1);
            }
            if baseline.is_some() && now >= next_probe {
                let current = linux::snapshot(&base, &net)?;
                probes += 1;
                if let Some(why) =
                    model::reconcile_reason(baseline.as_ref().unwrap(), &current, now >= audit)
                {
                    reason = why;
                    notifications += 1;
                    if action == "watch" {
                        emit(&format!("EVENT {why}"))?;
                        baseline = None;
                    } else {
                        baseline = Some(current);
                        audit = now + Duration::from_secs(300);
                    }
                }
                next_probe = now + Duration::from_secs(5);
            }
            if now >= next_report {
                if action == "watch" {
                    report(
                        &base,
                        probes,
                        events,
                        notifications,
                        baseline.is_some(),
                        reason,
                    );
                }
                next_report = now + Duration::from_secs(30);
            }
            if action == "watch" && baseline.is_some() && now >= next_heartbeat {
                emit("HEARTBEAT 1")?;
                next_heartbeat = now + Duration::from_secs(2);
            }
        }
    }
}
