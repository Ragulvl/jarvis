//! Starts, watches and restarts the Python backend and the desktop agent.
//!
//! Both run as hidden child processes. The shell never trusts a process
//! just because it spawned it: "online" is only reported after the backend's
//! /health endpoint answers, and the agent only counts as connected when the
//! backend itself says it is receiving the agent's heartbeats.

use fs2::FileExt;
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Emitter, Manager};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

const PORT_FIRST: u16 = 8765;
const PORT_LAST: u16 = 8775;
const MAX_RESTARTS: usize = 5;
const RESTART_WINDOW: Duration = Duration::from_secs(120);
const BACKEND_READY_TIMEOUT: Duration = Duration::from_secs(45);
const AGENT_CONNECT_TIMEOUT: Duration = Duration::from_secs(30);
/// A backend whose process is still alive but slow to answer (e.g. the PC is under heavy load)
/// is busy, not dead: only restart it after this many consecutive unanswered checks (~1 minute).
const HEALTH_FAILURES_BEFORE_RESTART: u32 = 15;
const HEALTH_TIMEOUT: Duration = Duration::from_secs(3);
/// A visible window that hasn't checked in with the backend for this long is frozen or blank: reload it.
const UI_SILENT_RELOAD_S: f64 = 45.0;
const UI_RELOADS_PER_MIN: usize = 3;

#[derive(Clone, Serialize, Deserialize)]
pub struct ConnInfo {
    pub port: u16,
    pub token: String,
    pub pid: u32,
}

#[derive(Clone, Serialize, PartialEq)]
pub struct Status {
    /// starting | online | degraded | reconnecting | failed
    pub overall: String,
    /// starting | online | offline
    pub backend: String,
    /// waiting | starting | online | failed
    pub agent: String,
    pub port: u16,
    pub detail: String,
    pub backend_restarts: u32,
    pub agent_restarts: u32,
    pub attached_to_existing: bool,
    pub failed: bool,
    pub ever_online: bool,
}

struct Health {
    pid: u32,
    agent_connected: bool,
    ui_age_s: Option<f64>,
}

/// Single-instance lock tied to a data directory.
///
/// Uses platform-specific advisory file locking:
/// - Windows: LockFileEx (exclusive, non-blocking)
/// - POSIX: flock(LOCK_EX | LOCK_NB)
///
/// The OS automatically releases the lock when the process exits or crashes.
/// Two JARVIS shells using the same data dir cannot both hold this lock.
#[derive(Debug)]
struct InstanceLock {
    // The ONLY field: the locked file handle. There is deliberately no Drop
    // impl and no lock-file deletion:
    //
    //  - Deleting the file and re-creating it on the next launch invites an
    //    inode-replacement race on POSIX: while the old owner still holds its
    //    flock on the deleted inode, another process can create a NEW file at
    //    the same path and lock THAT, and both believe they are the sole
    //    instance. Keeping one persistent file means everyone competes for the
    //    same inode forever.
    //  - The file's EXISTENCE says nothing about whether JARVIS runs (a stale
    //    file always exists after the first ever launch). Ownership is the
    //    kernel-level lock state, nothing else.
    //  - The OS releases the lock when this handle closes: normal Drop,
    //    process exit, or hard termination all close it.
    _file: File,
}

impl InstanceLock {
    /// Acquire an exclusive lock on {data_dir}/instance.lock.
    ///
    /// Returns Ok(lock) if acquired, Err(msg) if another instance holds it or I/O fails.
    fn acquire(data_dir: &Path) -> Result<Self, String> {
        let path = data_dir.join("instance.lock");
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(false)  // Preserve existing content (our PID for diagnostics)
            .open(&path)
            .map_err(|e| format!("Could not open instance lock file {}: {}", path.display(), e))?;

        // Try to acquire an exclusive, non-blocking lock.
        // On Windows: LockFileEx with LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY
        // On POSIX: flock(LOCK_EX | LOCK_NB)
        file.try_lock_exclusive()
            .map_err(|e| {
                // Lock is held by another process.
                format!(
                    "Another JARVIS instance is already running with this data directory.\n\
                     Lock file: {}\n\
                     Error: {}",
                    path.display(),
                    e
                )
            })?;

        Ok(InstanceLock { _file: file })
    }
}

pub struct Supervisor {
    status: Mutex<Status>,
    info: Mutex<Option<ConnInfo>>,
    backend_child: Mutex<Option<Child>>,
    agent_child: Mutex<Option<Child>>,
    owns_backend: AtomicBool,
    shutdown_flag: AtomicBool,
    restart_requested: AtomicBool,
    data_dir: PathBuf,
    // LAST field on purpose. Rust drops struct fields in DECLARATION order:
    // every field above (children, mutexes, flags) is dropped first, and only
    // then does the InstanceLock handle close. The instance lock is therefore
    // held throughout the teardown of everything the supervisor owns.
    _instance_lock: InstanceLock,
}

impl Supervisor {
    /// Create a new supervisor bound to the canonical data directory
    /// (%LOCALAPPDATA%\JARVIS, or $TMPDIR/JARVIS outside Windows).
    ///
    /// Returns Err if another instance is already running with the same data directory.
    pub fn new() -> Result<Self, String> {
        let base = std::env::var("LOCALAPPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(|_| std::env::temp_dir());
        Self::new_with_dir(base.join("JARVIS"))
    }

    /// Create a supervisor bound to an explicit data directory.
    ///
    /// Used by `new()` and by tests that need isolated (or contended) data dirs.
    /// The instance lock is acquired HERE, before runtime.json deletion, port
    /// selection, or backend spawning could ever run: a supervisor that cannot
    /// take the lock is never constructed, so it can never touch the backend.
    pub fn new_with_dir(data_dir: PathBuf) -> Result<Self, String> {
        let _ = fs::create_dir_all(&data_dir);
        let _ = fs::create_dir_all(data_dir.join("logs"));

        // Acquire the instance lock BEFORE any backend operations.
        let instance_lock = InstanceLock::acquire(&data_dir)?;

        // Publish the shell's own pid so tools can identify us.
        let _ = fs::write(data_dir.join("shell.pid"), std::process::id().to_string());

        Ok(Supervisor {
            status: Mutex::new(Status {
                overall: "starting".into(),
                backend: "starting".into(),
                agent: "waiting".into(),
                port: 0,
                detail: String::new(),
                backend_restarts: 0,
                agent_restarts: 0,
                attached_to_existing: false,
                failed: false,
                ever_online: false,
            }),
            info: Mutex::new(None),
            backend_child: Mutex::new(None),
            agent_child: Mutex::new(None),
            owns_backend: AtomicBool::new(false),
            shutdown_flag: AtomicBool::new(false),
            restart_requested: AtomicBool::new(false),
            data_dir,
            _instance_lock: instance_lock,
        })
    }

    pub fn status(&self) -> Status {
        self.status.lock().unwrap().clone()
    }

    pub fn connection(&self) -> Option<ConnInfo> {
        self.info.lock().unwrap().clone()
    }

    pub fn data_dir(&self) -> &Path {
        &self.data_dir
    }

    pub fn log_startup(&self, msg: &str) {
        self.log("startup", msg);
    }

    pub fn request_restart(&self) {
        self.restart_requested.store(true, Ordering::SeqCst);
    }

    pub fn prepare_for_update(&self) {
        self.log("startup", "preparing for update: stopping supervised sidecars");
        self.shutdown_flag.store(true, Ordering::SeqCst);
        self.kill_agent();
        self.kill_backend();
    }

    // ---------- logging ----------

    fn log(&self, file: &str, msg: &str) {
        let line = format!("{} {}\n", timestamp(), msg);
        let dir = self.data_dir.join("logs");
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(dir.join(format!("{file}.log"))) {
            let _ = f.write_all(line.as_bytes());
        }
    }

    fn log_error(&self, file: &str, msg: &str) {
        self.log(file, msg);
        self.log("error", &format!("[{file}] {msg}"));
    }

    fn stdio_log(&self, name: &str) -> Option<File> {
        OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.data_dir.join("logs").join(format!("{name}-stdio.log")))
            .ok()
    }

    fn tail_of(&self, name: &str) -> String {
        let path = self.data_dir.join("logs").join(format!("{name}-stdio.log"));
        match fs::read_to_string(path) {
            Ok(s) => {
                let t = s.trim_end();
                let start = t.len().saturating_sub(600);
                let start = (start..t.len()).find(|i| t.is_char_boundary(*i)).unwrap_or(0);
                t[start..].to_string()
            }
            Err(_) => String::new(),
        }
    }

    // ---------- status ----------

    fn set<F: FnOnce(&mut Status)>(&self, app: &AppHandle, f: F) {
        let mut s = self.status.lock().unwrap();
        let before = s.clone();
        f(&mut s);
        s.overall = overall_of(&s);
        if *s != before {
            let _ = app.emit("status", s.clone());
        }
    }

    // ---------- lifecycle ----------

    pub fn start(self: &Arc<Self>, app: AppHandle) {
        let me = self.clone();
        thread::spawn(move || me.run(app));
    }

    fn run(self: Arc<Self>, app: AppHandle) {
        self.log("startup", &format!("supervisor started (shell pid {})", std::process::id()));
        let mut backend_restarts: Vec<Instant> = Vec::new();
        let mut agent_restarts: Vec<Instant> = Vec::new();
        let mut bad_health: u32 = 0;
        let mut agent_wait_since: Option<Instant> = None;
        let mut ui_reloads: Vec<Instant> = Vec::new();

        while !self.shutdown_flag.load(Ordering::SeqCst) {
            if self.restart_requested.swap(false, Ordering::SeqCst) {
                self.log("startup", "manual restart requested; retry counters reset");
                backend_restarts.clear();
                agent_restarts.clear();
                self.kill_agent();
                self.kill_backend();
                *self.info.lock().unwrap() = None;
                self.set(&app, |s| {
                    s.failed = false;
                    s.detail.clear();
                    s.backend = "starting".into();
                    s.agent = "waiting".into();
                });
            }

            if self.status.lock().unwrap().failed {
                thread::sleep(Duration::from_millis(500));
                continue;
            }

            let info = self.info.lock().unwrap().clone();
            match info {
                None => {
                    self.set(&app, |s| {
                        s.backend = "starting".into();
                        s.port = 0;
                    });
                    if let Some(found) = self.attach_existing() {
                        self.log("startup", &format!("attached to running backend on port {}", found.port));
                        self.owns_backend.store(false, Ordering::SeqCst);
                        let port = found.port;
                        *self.info.lock().unwrap() = Some(found.clone());
                        self.set(&app, |s| {
                            s.backend = "online".into();
                            s.ever_online = true;
                            s.port = port;
                            s.attached_to_existing = true;
                        });
                        let agent_up = self.health(found.port).map(|h| h.agent_connected).unwrap_or(false);
                        self.supervise_agent(&app, &found, agent_up, &mut agent_restarts, &mut agent_wait_since);
                    } else if !within_budget(&mut backend_restarts) {
                        let msg = format!(
                            "Backend failed to stay up after {MAX_RESTARTS} attempts in {}s.\n{}",
                            RESTART_WINDOW.as_secs(),
                            self.tail_of("backend")
                        );
                        self.log_error("startup", &msg);
                        self.set(&app, |s| {
                            s.failed = true;
                            s.backend = "offline".into();
                            s.detail = msg.clone();
                        });
                    } else {
                        let attempts = backend_restarts.len() as u32;
                        self.set(&app, |s| s.backend_restarts = attempts.saturating_sub(1));
                        match self.start_backend() {
                            Ok(found) => {
                                self.log("startup", &format!("backend ready on port {}", found.port));
                                let port = found.port;
                                *self.info.lock().unwrap() = Some(found.clone());
                                self.set(&app, |s| {
                                    s.backend = "online".into();
                                    s.ever_online = true;
                                    s.port = port;
                                    s.attached_to_existing = false;
                                    s.detail.clear();
                                });
                                self.supervise_agent(&app, &found, false, &mut agent_restarts, &mut agent_wait_since);
                            }
                            Err(e) => {
                                self.log_error("startup", &format!("backend start failed: {e}"));
                                self.set(&app, |s| {
                                    s.backend = "offline".into();
                                    s.detail = e.clone();
                                });
                                thread::sleep(Duration::from_secs(2));
                            }
                        }
                    }
                    bad_health = 0;
                }
                Some(info) => {
                    match self.health(info.port) {
                        Some(h) if h.pid == info.pid => {
                            bad_health = 0;
                            self.watch_window(&app, h.ui_age_s, &mut ui_reloads);
                            self.set(&app, |s| {
                                s.backend = "online".into();
                                s.ever_online = true;
                                if s.agent == "online" && !h.agent_connected {
                                    s.agent = "starting".into();
                                }
                            });
                            self.supervise_agent(&app, &info, h.agent_connected, &mut agent_restarts, &mut agent_wait_since);
                        }
                        other => {
                            bad_health += 1;
                            let exited = self.backend_child_exited();
                            if other.is_some() {
                                self.log_error("startup", "backend pid changed; treating as restart");
                            }
                            if bad_health == 5 {
                                self.log("startup", "backend is slow to respond (PC under load?); waiting before restarting it");
                            }
                            if bad_health >= HEALTH_FAILURES_BEFORE_RESTART || exited || other.is_some() {
                                self.log_error(
                                    "startup",
                                    &format!("backend lost (failed checks: {bad_health}, process exited: {exited}); restarting"),
                                );
                                self.set(&app, |s| {
                                    s.backend = "offline".into();
                                    s.agent = "waiting".into();
                                });
                                self.kill_agent();
                                self.kill_backend();
                                *self.info.lock().unwrap() = None;
                                agent_wait_since = None;
                                bad_health = 0;
                            }
                        }
                    }
                }
            }
            let fast_agent_boot = {
                let st = self.status.lock().unwrap();
                st.backend == "online" && matches!(st.agent.as_str(), "waiting" | "starting")
            };
            thread::sleep(Duration::from_millis(if fast_agent_boot { 150 } else { 1000 }));
        }
    }

    fn supervise_agent(
        &self,
        app: &AppHandle,
        info: &ConnInfo,
        agent_connected: bool,
        restarts: &mut Vec<Instant>,
        wait_since: &mut Option<Instant>,
    ) {
        if agent_connected {
            *wait_since = None;
            self.set(app, |s| {
                s.agent = "online".into();
            });
            return;
        }

        let alive = {
            let mut guard = self.agent_child.lock().unwrap();
            match guard.as_mut() {
                Some(c) => matches!(c.try_wait(), Ok(None)),
                None => false,
            }
        };

        if alive {
            let since = wait_since.get_or_insert_with(Instant::now);
            if since.elapsed() > AGENT_CONNECT_TIMEOUT {
                self.log_error("agent", "agent is running but never connected; restarting it");
                self.kill_agent();
                *wait_since = None;
            }
            self.set(app, |s| s.agent = "starting".into());
            return;
        }

        if self.agent_child.lock().unwrap().take().is_some() {
            self.log_error("agent", &format!("agent process exited. Output tail:\n{}", self.tail_of("agent")));
        }

        if !within_budget(restarts) {
            let msg = format!(
                "Agent failed to stay up after {MAX_RESTARTS} attempts in {}s.\n{}",
                RESTART_WINDOW.as_secs(),
                self.tail_of("agent")
            );
            self.log_error("agent", &msg);
            self.set(app, |s| {
                s.agent = "failed".into();
                s.detail = msg.clone();
            });
            return;
        }

        let count = restarts.len() as u32;
        match self.spawn_agent(info) {
            Ok(child) => {
                self.log("agent", &format!("agent started (pid {})", child.id()));
                *self.agent_child.lock().unwrap() = Some(child);
                *wait_since = Some(Instant::now());
                self.set(app, |s| {
                    s.agent = "starting".into();
                    s.agent_restarts = count.saturating_sub(1);
                });
            }
            Err(e) => {
                self.log_error("agent", &format!("agent start failed: {e}"));
                self.set(app, |s| {
                    s.agent = "failed".into();
                    s.detail = e.clone();
                });
            }
        }
    }

    // ---------- backend ----------

    fn attach_existing(&self) -> Option<ConnInfo> {
        for port in PORT_FIRST..=PORT_LAST {
            // If we can bind it, nothing is listening there. This check is instant, whereas
            // connecting to a closed port on Windows waits out the connect timeout.
            if TcpListener::bind(("127.0.0.1", port)).is_ok() {
                continue;
            }
            let Some(h) = self.health(port) else { continue };
            let Some(info) = self.read_runtime() else { continue };
            if info.port == port && info.pid == h.pid {
                return Some(info);
            }
        }
        None
    }

    fn read_runtime(&self) -> Option<ConnInfo> {
        let text = fs::read_to_string(self.data_dir.join("runtime.json")).ok()?;
        serde_json::from_str(&text).ok()
    }

    fn pick_port(&self) -> Result<u16, String> {
        first_free_port(PORT_FIRST, PORT_LAST)
    }

    fn start_backend(&self) -> Result<ConnInfo, String> {
        let port = self.pick_port()?;
        let _ = fs::remove_file(self.data_dir.join("runtime.json"));
        let launch = launch_for("backend")?;
        let mut cmd = Command::new(&launch.program);
        cmd.args(&launch.args)
            .current_dir(&launch.cwd)
            .env("JARVIS_PORT", port.to_string())
            .env("JARVIS_DATA_DIR", &self.data_dir)
            .env("JARVIS_PARENT_PID", std::process::id().to_string())
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONUTF8", "1");
        if let Some(p) = &launch.python_path {
            cmd.env("PYTHONPATH", p);
        }
        hide_window(&mut cmd);
        redirect(&mut cmd, self.stdio_log("backend"));
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Could not launch backend ({}): {e}", launch.program.display()))?;
        self.log("startup", &format!("backend launched (pid {}, port {port})", child.id()));

        let started = Instant::now();
        let deadline = started + BACKEND_READY_TIMEOUT;
        loop {
            if let Ok(Some(code)) = child.try_wait() {
                return Err(format!("Backend exited during startup ({code}). Output:\n{}", self.tail_of("backend")));
            }
            if let Some(h) = self.health(port) {
                if let Some(info) = self.read_runtime() {
                    if info.port == port && info.pid == h.pid {
                        *self.backend_child.lock().unwrap() = Some(child);
                        self.owns_backend.store(true, Ordering::SeqCst);
                        return Ok(info);
                    }
                }
            }
            if Instant::now() > deadline {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!(
                    "Backend did not become healthy within {}s. Output:\n{}",
                    BACKEND_READY_TIMEOUT.as_secs(),
                    self.tail_of("backend")
                ));
            }
            let elapsed = started.elapsed();
            let step = if elapsed < Duration::from_secs(3) {
                Duration::from_millis(50)
            } else if elapsed < Duration::from_secs(8) {
                Duration::from_millis(100)
            } else {
                Duration::from_millis(250)
            };
            thread::sleep(step);
        }
    }

    fn backend_child_exited(&self) -> bool {
        let mut guard = self.backend_child.lock().unwrap();
        match guard.as_mut() {
            Some(c) => !matches!(c.try_wait(), Ok(None)),
            None => false,
        }
    }

    fn kill_backend(&self) {
        if let Some(info) = self.info.lock().unwrap().clone() {
            if self.owns_backend.load(Ordering::SeqCst) {
                // Ask nicely first so it can flush logs and close the agent socket.
                http_request("POST", info.port, "/shutdown", Some(&info.token), Duration::from_millis(800));
            }
        }
        if let Some(mut child) = self.backend_child.lock().unwrap().take() {
            let deadline = Instant::now() + Duration::from_secs(3);
            loop {
                match child.try_wait() {
                    Ok(Some(_)) => break,
                    _ if Instant::now() > deadline => {
                        let _ = child.kill();
                        let _ = child.wait();
                        break;
                    }
                    _ => thread::sleep(Duration::from_millis(100)),
                }
            }
        }
    }

    // ---------- agent ----------

    fn spawn_agent(&self, info: &ConnInfo) -> Result<Child, String> {
        let launch = launch_for("agent")?;
        let mut cmd = Command::new(&launch.program);
        cmd.args(&launch.args)
            .current_dir(&launch.cwd)
            .env("JARVIS_PORT", info.port.to_string())
            .env("JARVIS_TOKEN", &info.token)
            .env("JARVIS_DATA_DIR", &self.data_dir)
            .env("JARVIS_PARENT_PID", std::process::id().to_string())
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONUTF8", "1");
        if let Some(p) = &launch.python_path {
            cmd.env("PYTHONPATH", p);
        }
        hide_window(&mut cmd);
        redirect(&mut cmd, self.stdio_log("agent"));
        cmd.spawn()
            .map_err(|e| format!("Could not launch agent ({}): {e}", launch.program.display()))
    }

    fn kill_agent(&self) {
        if let Some(mut child) = self.agent_child.lock().unwrap().take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    /// Reload the window if it is on screen but has stopped checking in (frozen, blank or never loaded).
    /// Hidden or minimized windows are left alone: Windows slows their timers on purpose.
    fn watch_window(&self, app: &AppHandle, ui_age_s: Option<f64>, reloads: &mut Vec<Instant>) {
        let Some(age) = ui_age_s else { return };
        if age < UI_SILENT_RELOAD_S {
            return;
        }
        let Some(w) = app.get_webview_window("main") else { return };
        if !w.is_visible().unwrap_or(false) || w.is_minimized().unwrap_or(true) {
            return;
        }
        reloads.retain(|t| t.elapsed() < Duration::from_secs(60));
        if reloads.len() >= UI_RELOADS_PER_MIN {
            return;
        }
        reloads.push(Instant::now());
        self.log_error("crash", &format!("window silent for {age:.0}s while visible; reloading it"));
        if w.reload().is_err() {
            let _ = w.eval("window.location.reload()");
        }
    }

    // ---------- health ----------

    fn health(&self, port: u16) -> Option<Health> {
        let body = http_request("GET", port, "/health", None, HEALTH_TIMEOUT)?;
        let v: serde_json::Value = serde_json::from_str(&body).ok()?;
        if v.get("service")?.as_str()? != "jarvis-backend" {
            return None;
        }
        Some(Health {
            pid: v.get("pid")?.as_u64()? as u32,
            agent_connected: v.get("agent_connected").and_then(|x| x.as_bool()).unwrap_or(false),
            ui_age_s: v.get("ui_age_s").and_then(|x| x.as_f64()),
        })
    }

    // ---------- shutdown ----------

    pub fn shutdown(&self) {
        if self.shutdown_flag.swap(true, Ordering::SeqCst) {
            return;
        }
        self.log("startup", "shutdown requested");
        // Drop the pid file if it is still ours (a newer shell may have taken it over).
        let pid_path = self.data_dir.join("shell.pid");
        if fs::read_to_string(&pid_path).map(|p| p.trim() == std::process::id().to_string()).unwrap_or(false) {
            let _ = fs::remove_file(&pid_path);
        }
        self.kill_agent();
        self.kill_backend();
        self.log("startup", "shutdown complete");
    }
}

// ---------- helpers ----------

/// The first port in [first, last] that can be bound on loopback, or an error when all are taken.
/// Binding is the check: a port nothing is listening on binds instantly, whereas connecting to a
/// closed port on Windows waits out the connect timeout.
fn first_free_port(first: u16, last: u16) -> Result<u16, String> {
    for port in first..=last {
        if TcpListener::bind(("127.0.0.1", port)).is_ok() {
            return Ok(port);
        }
    }
    Err(format!("No free port between {first} and {last}."))
}

fn overall_of(s: &Status) -> String {
    if s.failed {
        return "failed".into();
    }
    if s.backend == "online" {
        if s.agent == "online" {
            "online".into()
        } else if s.agent == "failed" {
            "degraded".into()
        } else if s.ever_online && s.agent != "starting" && s.agent != "waiting" {
            "degraded".into()
        } else {
            "starting".into()
        }
    } else if s.ever_online {
        "reconnecting".into()
    } else {
        "starting".into()
    }
}

fn within_budget(v: &mut Vec<Instant>) -> bool {
    v.retain(|t| t.elapsed() < RESTART_WINDOW);
    if v.len() >= MAX_RESTARTS {
        return false;
    }
    v.push(Instant::now());
    true
}

#[derive(Debug, PartialEq, Eq)]
struct Launch {
    program: PathBuf,
    args: Vec<String>,
    cwd: PathBuf,
    /// Extra PYTHONPATH entry (development only; packaged builds bundle it).
    python_path: Option<PathBuf>,
}

fn sidecar_exe_name(name: &str) -> String {
    if cfg!(windows) {
        format!("jarvis-{name}.exe")
    } else {
        format!("jarvis-{name}")
    }
}

fn resolve_launch(
    name: &str,
    is_debug: bool,
    exe_dir: Option<&Path>,
    env_dev_mode: Option<&str>,
    compile_time_root: Option<&Path>,
) -> Result<Launch, String> {
    if !matches!(name, "backend" | "agent") {
        return Err(format!("unknown service {name}"));
    }

    // Release builds always launch packaged sidecars unless JARVIS_DEV_MODE=1 is explicitly set
    // in the environment. Ignore any stale dev-mode.flag file beside an installed executable
    // (especially since NSIS installs into %LOCALAPPDATA%\JARVIS alongside user runtime state).
    let explicit_env_dev = env_dev_mode
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false);
    let is_dev = is_debug || explicit_env_dev;

    if is_dev {
        let runtime_root = exe_dir.and_then(|dir| {
            let flag = dir.join("dev-mode.flag");
            if flag.exists() {
                let content = fs::read_to_string(&flag).unwrap_or_default().trim().to_string();
                if !content.is_empty() {
                    let p = PathBuf::from(content);
                    if p.join("backend").exists() {
                        return Some(p);
                    }
                }
                if dir.join("backend").exists() {
                    return Some(dir.to_path_buf());
                }
            }
            dir.parent()?.parent()?.parent().map(|p| p.to_path_buf())
        });
        let root = runtime_root
            .filter(|r| r.join("backend").exists())
            .or_else(|| compile_time_root.filter(|r| r.join("backend").exists()).map(|p| p.to_path_buf()))
            .ok_or("cannot locate repository root (backend/ directory not found)")?;

        let venv_python = root.join(".venv").join("Scripts").join("python.exe");
        let program = if venv_python.exists() { venv_python } else { PathBuf::from("python") };
        let (module, dir) = match name {
            "backend" => ("jarvis_backend", "backend"),
            "agent" => ("jarvis_agent", "agent"),
            other => return Err(format!("unknown service {other}")),
        };
        let cwd = root.join(dir);
        if !cwd.exists() {
            return Err(format!("{} does not exist", cwd.display()));
        }
        Ok(Launch { program, args: vec!["-m".into(), module.into()], cwd, python_path: Some(root.join("common")) })
    } else {
        // Release: resolve packaged sidecars exclusively relative to the application directory.
        let dir = exe_dir.ok_or("cannot resolve app directory")?;
        let exe_file = sidecar_exe_name(name);
        let onedir = dir.join(format!("jarvis-{name}")).join(&exe_file);
        if onedir.exists() {
            let cwd = onedir.parent().unwrap_or(dir).to_path_buf();
            return Ok(Launch { program: onedir, args: vec![], cwd, python_path: None });
        }
        let onefile = dir.join(&exe_file);
        if onefile.exists() {
            return Ok(Launch { program: onefile, args: vec![], cwd: dir.to_path_buf(), python_path: None });
        }
        Err(format!("Missing packaged component: {}", onedir.display()))
    }
}

fn launch_for(name: &str) -> Result<Launch, String> {
    let exe = std::env::current_exe().ok();
    let exe_dir = exe.as_deref().and_then(|e| e.parent()).map(|p| p.to_path_buf());
    let env_dev = std::env::var("JARVIS_DEV_MODE").ok();
    let compile_root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .map(|p| p.to_path_buf());
    resolve_launch(
        name,
        cfg!(debug_assertions),
        exe_dir.as_deref(),
        env_dev.as_deref(),
        compile_root.as_deref(),
    )
}

#[cfg(windows)]
fn hide_window(cmd: &mut Command) {
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    cmd.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(windows))]
fn hide_window(_cmd: &mut Command) {}

fn redirect(cmd: &mut Command, file: Option<File>) {
    cmd.stdin(Stdio::null());
    match file {
        Some(f) => {
            let err = f.try_clone();
            cmd.stdout(Stdio::from(f));
            match err {
                Ok(e) => cmd.stderr(Stdio::from(e)),
                Err(_) => cmd.stderr(Stdio::null()),
            };
        }
        None => {
            cmd.stdout(Stdio::null());
            cmd.stderr(Stdio::null());
        }
    }
}

/// Minimal blocking HTTP/1.1 client for localhost. Returns the body on a 200.
fn http_request(method: &str, port: u16, path: &str, token: Option<&str>, timeout: Duration) -> Option<String> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&addr, timeout).ok()?;
    stream.set_read_timeout(Some(timeout)).ok()?;
    stream.set_write_timeout(Some(timeout)).ok()?;
    let auth = token.map(|t| format!("Authorization: Bearer {t}\r\n")).unwrap_or_default();
    let req = format!(
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{auth}Content-Length: 0\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(req.as_bytes()).ok()?;
    let mut raw = Vec::new();
    let _ = stream.read_to_end(&mut raw);
    let text = String::from_utf8_lossy(&raw).to_string();
    if !text.starts_with("HTTP/1.1 200") && !text.starts_with("HTTP/1.0 200") {
        return None;
    }
    text.split_once("\r\n\r\n").map(|(_, body)| body.to_string())
}

fn timestamp() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let (h, m, s) = ((secs / 3600) % 24, (secs / 60) % 60, secs % 60);
    // Civil date from days since 1970-01-01 (Howard Hinnant's algorithm).
    let z = (secs / 86400) as i64 + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let mo = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + if mo <= 2 { 1 } else { 0 };
    format!("{y:04}-{mo:02}-{d:02} {h:02}:{m:02}:{s:02}Z")
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn budget_allows_five_then_denies() {
        let mut v: Vec<Instant> = Vec::new();
        for _ in 0..MAX_RESTARTS {
            assert!(within_budget(&mut v), "restart within budget must be allowed");
        }
        assert!(!within_budget(&mut v), "sixth restart inside the window must be denied");
        assert_eq!(v.len(), MAX_RESTARTS, "denied attempt must not grow the budget");
    }

    #[test]
    fn budget_recovers_after_window_passes() {
        // Simulate entries older than the window: they must be pruned, freeing budget.
        let old = Instant::now() - RESTART_WINDOW - Duration::from_secs(1);
        let mut v: Vec<Instant> = vec![old; MAX_RESTARTS];
        assert!(within_budget(&mut v), "expired entries must not count against the budget");
    }

    #[test]
    fn overall_reflects_failure_states() {
        let base = Status {
            overall: String::new(),
            backend: "offline".into(),
            agent: "waiting".into(),
            port: 0,
            detail: String::new(),
            backend_restarts: 0,
            agent_restarts: 0,
            attached_to_existing: false,
            failed: false,
            ever_online: false,
        };
        let mut s = base.clone();
        s.failed = true;
        assert_eq!(overall_of(&s), "failed");
        let mut s = base.clone();
        s.backend = "online".into();
        s.agent = "online".into();
        assert_eq!(overall_of(&s), "online");
        let mut s = base.clone();
        s.backend = "online".into();
        s.agent = "failed".into();
        assert_eq!(overall_of(&s), "degraded");
        let mut s = base;
        s.ever_online = true;
        assert_eq!(overall_of(&s), "reconnecting");
    }

    #[test]
    fn first_free_port_skips_a_held_port() {
        // Hold an ephemeral port, then ask for a window starting at it: the next port must come back.
        let held = TcpListener::bind(("127.0.0.1", 0)).expect("ephemeral bind");
        let held_port = held.local_addr().expect("local addr").port();
        let picked = first_free_port(held_port, held_port + 5).expect("a free port must be found");
        assert!(picked > held_port && picked <= held_port + 5, "picked {picked} while {held_port} is held");
    }

    #[test]
    fn first_free_port_reports_an_exhausted_window() {
        let held = TcpListener::bind(("127.0.0.1", 0)).expect("ephemeral bind");
        let held_port = held.local_addr().expect("local addr").port();
        assert!(first_free_port(held_port, held_port).is_err(), "a fully held window must be an error");
    }

    #[test]
    fn instance_lock_prevents_simultaneous_acquisition() {
        // Two attempts to acquire the same lock: second must fail.
        let dir = std::env::temp_dir().join(format!("jarvis-lock-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);

        let lock_a = InstanceLock::acquire(&dir);
        assert!(lock_a.is_ok(), "first lock acquisition must succeed");

        let lock_b = InstanceLock::acquire(&dir);
        assert!(lock_b.is_err(), "second lock acquisition must fail while first is held");
        assert!(lock_b.unwrap_err().contains("already running"), "error message must indicate another instance");

        drop(lock_a);  // Release first lock
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn instance_lock_released_on_drop() {
        // After the first lock is dropped, a second acquisition must succeed
        // ON THE SAME PERSISTENT FILE (no deletion/recreation involved).
        let dir = std::env::temp_dir().join(format!("jarvis-lock-reacquire-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);

        {
            let lock_a = InstanceLock::acquire(&dir).expect("first lock");
            drop(lock_a);  // Explicitly drop: OS releases the flock/lock
        }

        let lock_b = InstanceLock::acquire(&dir);
        assert!(lock_b.is_ok(), "second lock after first was dropped must succeed");

        drop(lock_b);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn lock_file_persists_after_release() {
        // The lock file must NEVER be deleted: after dropping a held lock the
        // file stays on disk (persistent inode), while the lock itself is free.
        let dir = std::env::temp_dir().join(format!("jarvis-lock-persist-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let lock_path = dir.join("instance.lock");

        {
            let lock = InstanceLock::acquire(&dir).expect("acquire");
            assert!(lock_path.exists(), "lock file must exist while held");
            drop(lock);
        }

        assert!(lock_path.exists(),
                "lock file must REMAIN after the lock is released (persistent file, no deletion)");

        // A new acquire on the same persistent file must succeed.
        let lock2 = InstanceLock::acquire(&dir).expect("reacquire on persistent file");
        drop(lock2);
        assert!(lock_path.exists(), "lock file must still exist after second release");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn two_distinct_file_objects_same_lock_path_cannot_both_lock() {
        // Same data dir, two SEPARATE opens of instance.lock (two distinct
        // file objects / kernel handles). The OS must reject the second
        // exclusive lock: this is exactly what stops a second process (or a
        // second handle in the same process) from locking a fresh file while
        // the original inode is still locked.
        let dir = std::env::temp_dir().join(format!("jarvis-lock-dual-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let lock_path = dir.join("instance.lock");

        // First handle: lock via the normal acquire path.
        let lock_a = InstanceLock::acquire(&dir).expect("first handle locks");

        // Second, INDEPENDENT file object on the same path.
        let second = OpenOptions::new().write(true).open(&lock_path).expect("open second handle");
        use fs2::FileExt;
        assert!(second.try_lock_exclusive().is_err(),
                "a second, distinct file object on the same lock path must NOT get an exclusive lock");
        drop(second);
        drop(lock_a);

        // After the first lock is gone, a fresh object CAN lock the same path.
        let third = OpenOptions::new().write(true).open(&lock_path).expect("open third handle");
        assert!(third.try_lock_exclusive().is_ok(),
                "once the owner releases, a new handle on the persistent file must lock");
        drop(third);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn instance_lock_scoped_to_data_dir() {
        // Locks on different directories must not conflict.
        let dir_a = std::env::temp_dir().join(format!("jarvis-lock-a-{}", std::process::id()));
        let dir_b = std::env::temp_dir().join(format!("jarvis-lock-b-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir_a);
        let _ = fs::create_dir_all(&dir_b);

        let lock_a = InstanceLock::acquire(&dir_a).expect("lock on dir A");
        let lock_b = InstanceLock::acquire(&dir_b).expect("lock on dir B");

        // Both must coexist without conflict.
        assert!(lock_a._file.metadata().is_ok(), "lock A file must exist");
        assert!(lock_b._file.metadata().is_ok(), "lock B file must exist");

        drop(lock_a);
        drop(lock_b);
        let _ = fs::remove_dir_all(&dir_a);
        let _ = fs::remove_dir_all(&dir_b);
    }

    // ------------------------------------------------------------------
    // Two-Supervisor integration tests (same data directory)
    // ------------------------------------------------------------------
    // These construct REAL Supervisor values. Supervisor::new_with_dir
    // acquires the instance lock during construction, so a supervisor that
    // would contend for the same data dir can never be built — which means
    // it can never reach start_backend(), never delete runtime.json, and
    // never spawn a backend. The first supervisor stays fully functional
    // (its lock is a held field, not a transient check).

    fn test_dir(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("jarvis-sup-{name}-{}-{}", std::process::id(), name));
        let _ = fs::create_dir_all(&d);
        d
    }

    #[test]
    fn second_supervisor_same_dir_fails_before_touching_runtime_json() {
        let dir = test_dir("same-a");

        // The first supervisor acquires the lock.
        let sup_a = Supervisor::new_with_dir(dir.clone()).expect("first supervisor must acquire the lock");

        // Plant a runtime.json that a competing supervisor would delete in
        // start_backend() (fs::remove_file). If the second supervisor were
        // ever constructed, this file would be gone.
        let runtime_marker = dir.join("runtime.json");
        fs::write(&runtime_marker, r#"{"port": 8765, "token": "marker", "pid": 111}"#).unwrap();

        // The second supervisor on the SAME data dir must fail construction.
        let sup_b_result = Supervisor::new_with_dir(dir.clone());
        let err = match sup_b_result {
            Err(msg) => msg,
            Ok(_) => panic!("second supervisor on the same data dir must fail"),
        };
        assert!(err.contains("already running"), "error must say another instance is running: {err}");

        // It must NOT have modified or deleted runtime.json: it never ran.
        let content = fs::read_to_string(&runtime_marker).expect("runtime.json must survive a failed second launch");
        assert!(content.contains("marker"), "runtime.json must be untouched: {content}");

        // No backend was spawned by the failed construction.
        assert!(sup_a.backend_child.lock().unwrap().is_none(), "no backend may be spawned during construction");

        // The first supervisor is still healthy: its lock is held and usable.
        let st = sup_a.status();
        assert_eq!(st.backend, "starting", "first supervisor must remain in normal starting state");

        drop(sup_a);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn lock_released_when_first_supervisor_dropped() {
        let dir = test_dir("reacquire");

        let sup_a = Supervisor::new_with_dir(dir.clone()).expect("first supervisor");
        assert!(Supervisor::new_with_dir(dir.clone()).is_err(), "lock must be held while first supervisor lives");

        drop(sup_a); // releases the OS lock via Drop on InstanceLock

        let sup_b = Supervisor::new_with_dir(dir.clone()).expect("lock must be acquirable after the first supervisor is dropped");
        drop(sup_b);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn supervisors_in_different_data_dirs_coexist() {
        let dir_a = test_dir("coexist-a");
        let dir_b = test_dir("coexist-b");

        let sup_a = Supervisor::new_with_dir(dir_a.clone()).expect("supervisor A");
        // A different data directory must acquire its OWN lock independently.
        let sup_b = Supervisor::new_with_dir(dir_b.clone()).expect("supervisor B must not be blocked by a different data dir's lock");

        // Both hold their own data dirs and report normal starting state.
        assert_eq!(sup_a.status().backend, "starting");
        assert_eq!(sup_b.status().backend, "starting");

        // And each data dir has its own lockfile.
        assert!(dir_a.join("instance.lock").exists(), "dir A lockfile");
        assert!(dir_b.join("instance.lock").exists(), "dir B lockfile");

        drop(sup_a);
        drop(sup_b);
        let _ = fs::remove_dir_all(&dir_a);
        let _ = fs::remove_dir_all(&dir_b);
    }

    #[test]
    fn release_mode_resolves_packaged_sidecars_and_never_uses_repo() {
        let exe_dir = test_dir("rel-sidecar");
        let repo_root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).parent().unwrap().to_path_buf();

        // Missing packaged sidecars in release mode must fail honestly rather than falling back to repo.
        let err = resolve_launch("backend", false, Some(&exe_dir), None, Some(&repo_root)).unwrap_err();
        assert!(err.contains("Missing packaged component"), "unexpected error: {err}");

        // One-dir sidecar resolution: <exe_dir>/jarvis-backend/jarvis-backend.exe
        let onedir = exe_dir.join("jarvis-backend");
        fs::create_dir_all(&onedir).unwrap();
        let backend_exe = onedir.join(sidecar_exe_name("backend"));
        fs::write(&backend_exe, b"").unwrap();
        let l = resolve_launch("backend", false, Some(&exe_dir), None, Some(&repo_root)).unwrap();
        assert_eq!(l.program, backend_exe);
        assert!(l.args.is_empty());
        assert_eq!(l.python_path, None);

        // Single-file sibling fallback: <exe_dir>/jarvis-agent.exe
        let agent_exe = exe_dir.join(sidecar_exe_name("agent"));
        fs::write(&agent_exe, b"").unwrap();
        let la = resolve_launch("agent", false, Some(&exe_dir), None, Some(&repo_root)).unwrap();
        assert_eq!(la.program, agent_exe);
        assert_eq!(la.cwd, exe_dir);

        let _ = fs::remove_dir_all(&exe_dir);
    }

    #[test]
    fn debug_mode_and_explicit_dev_override_resolve_repo_modules() {
        let exe_dir = test_dir("dev-override");
        let repo_root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).parent().unwrap().to_path_buf();

        let dbg = resolve_launch("backend", true, Some(&exe_dir), None, Some(&repo_root)).unwrap();
        assert_eq!(dbg.args, vec!["-m", "jarvis_backend"]);
        assert_eq!(dbg.cwd, repo_root.join("backend"));
        assert_eq!(dbg.python_path, Some(repo_root.join("common")));

        let env_dev = resolve_launch("agent", false, Some(&exe_dir), Some("1"), Some(&repo_root)).unwrap();
        assert_eq!(env_dev.args, vec!["-m", "jarvis_agent"]);
        assert_eq!(env_dev.cwd, repo_root.join("agent"));

        let _ = fs::remove_dir_all(&exe_dir);
    }

    #[test]
    fn stale_dev_mode_flag_beside_release_exe_cannot_hijack_packaged_sidecars() {
        let exe_dir = test_dir("stale-flag");
        let repo_root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).parent().unwrap().to_path_buf();

        // Simulate a leftover dev-mode.flag inside %LOCALAPPDATA%\JARVIS pointing at the source repo.
        fs::write(exe_dir.join("dev-mode.flag"), repo_root.to_string_lossy().as_bytes()).unwrap();
        let onedir = exe_dir.join("jarvis-backend");
        fs::create_dir_all(&onedir).unwrap();
        let backend_exe = onedir.join(sidecar_exe_name("backend"));
        fs::write(&backend_exe, b"").unwrap();

        let launched = resolve_launch("backend", false, Some(&exe_dir), None, Some(&repo_root)).unwrap();
        assert_eq!(launched.program, backend_exe);
        assert!(launched.args.is_empty());
        assert_eq!(launched.python_path, None);

        let _ = fs::remove_dir_all(&exe_dir);
    }

    #[test]
    fn prepare_for_update_sets_shutdown_flag_and_clears_children() {
        let dir = test_dir("prepare-update");
        let sup = Supervisor::new_with_dir(dir.clone()).expect("supervisor");
        assert!(!sup.shutdown_flag.load(Ordering::SeqCst));
        sup.prepare_for_update();
        assert!(sup.shutdown_flag.load(Ordering::SeqCst));
        assert!(sup.agent_child.lock().unwrap().is_none());
        assert!(sup.backend_child.lock().unwrap().is_none());
        drop(sup);
        let _ = fs::remove_dir_all(&dir);
    }
}