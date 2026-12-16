mod supervisor;

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use serde::{Deserialize, Serialize};
use supervisor::{ConnInfo, Status, Supervisor};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, WindowEvent};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

const SHELL_PREFS_FILE: &str = "shell-prefs.json";
const SHELL_PREFS_TMP: &str = "shell-prefs.json.tmp";

#[derive(Clone, Copy, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct ShellPrefs {
    pub close_to_tray: bool,
    pub minimize_to_tray: bool,
    pub start_minimized: bool,
}

pub struct ShellState {
    close_to_tray: AtomicBool,
    minimize_to_tray: AtomicBool,
    start_minimized: AtomicBool,
    quitting: AtomicBool,
    prefs_dir: PathBuf,
}

impl ShellState {
    fn new(prefs_dir: PathBuf, prefs: ShellPrefs) -> Self {
        Self {
            close_to_tray: AtomicBool::new(prefs.close_to_tray),
            minimize_to_tray: AtomicBool::new(prefs.minimize_to_tray),
            start_minimized: AtomicBool::new(prefs.start_minimized),
            quitting: AtomicBool::new(false),
            prefs_dir,
        }
    }

    fn update(&self, prefs: ShellPrefs) {
        self.close_to_tray.store(prefs.close_to_tray, Ordering::SeqCst);
        self.minimize_to_tray.store(prefs.minimize_to_tray, Ordering::SeqCst);
        self.start_minimized.store(prefs.start_minimized, Ordering::SeqCst);
    }

    fn close_to_tray(&self) -> bool {
        self.close_to_tray.load(Ordering::SeqCst)
    }

    fn minimize_to_tray(&self) -> bool {
        self.minimize_to_tray.load(Ordering::SeqCst)
    }

    fn is_quitting(&self) -> bool {
        self.quitting.load(Ordering::SeqCst)
    }

    fn mark_quitting(&self) {
        self.quitting.store(true, Ordering::SeqCst);
    }
}

pub fn load_shell_prefs(data_dir: &Path) -> ShellPrefs {
    let path = data_dir.join(SHELL_PREFS_FILE);
    match fs::read_to_string(&path) {
        Ok(raw) => serde_json::from_str::<ShellPrefs>(&raw).unwrap_or_default(),
        Err(_) => ShellPrefs::default(),
    }
}

pub fn save_shell_prefs(data_dir: &Path, prefs: ShellPrefs) -> Result<(), String> {
    fs::create_dir_all(data_dir).map_err(|e| format!("create data dir failed: {e}"))?;
    let json = serde_json::to_string_pretty(&prefs).map_err(|e| format!("serialize shell prefs failed: {e}"))?;
    let tmp = data_dir.join(SHELL_PREFS_TMP);
    let dest = data_dir.join(SHELL_PREFS_FILE);
    fs::write(&tmp, json).map_err(|e| format!("write shell prefs temp failed: {e}"))?;
    fs::rename(&tmp, &dest).map_err(|e| format!("replace shell prefs failed: {e}"))
}

pub fn has_minimized_arg<I, S>(args: I) -> bool
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    args.into_iter().any(|a| a.as_ref() == "--minimized")
}

pub fn should_hide_on_close(close_to_tray: bool, quitting: bool) -> bool {
    close_to_tray && !quitting
}

const WEBVIEW2_REQUIRED_ARGS: &[&str] = &[
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--autoplay-policy=no-user-gesture-required",
];

/// Append anti-throttling Chromium flags for WebView2 without dropping or duplicating existing flags.
pub fn merge_webview2_browser_args(existing: &str) -> String {
    let mut tokens: Vec<String> = existing.split_whitespace().map(|s| s.to_string()).collect();
    for flag in WEBVIEW2_REQUIRED_ARGS {
        if !tokens.iter().any(|t| t == flag) {
            tokens.push((*flag).to_string());
        }
    }
    tokens.join(" ")
}

fn apply_webview2_browser_args() {
    let existing = std::env::var("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS").unwrap_or_default();
    let merged = merge_webview2_browser_args(&existing);
    if !merged.is_empty() {
        std::env::set_var("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", merged);
    }
}

#[tauri::command]
fn get_status(sup: tauri::State<Arc<Supervisor>>) -> Status {
    sup.status()
}

#[tauri::command]
fn get_connection(sup: tauri::State<Arc<Supervisor>>) -> Option<ConnInfo> {
    sup.connection()
}

#[tauri::command]
fn restart_services(sup: tauri::State<Arc<Supervisor>>) {
    sup.request_restart();
}

#[tauri::command]
fn prepare_for_update(sup: tauri::State<Arc<Supervisor>>) {
    sup.prepare_for_update();
}

#[tauri::command(rename_all = "snake_case")]
fn set_shell_prefs(
    state: tauri::State<Arc<ShellState>>,
    close_to_tray: bool,
    minimize_to_tray: bool,
    start_minimized: bool,
) -> Result<(), String> {
    let prefs = ShellPrefs {
        close_to_tray,
        minimize_to_tray,
        start_minimized,
    };
    state.update(prefs);
    save_shell_prefs(&state.prefs_dir, prefs)
}

pub fn parse_window_theme(theme: &str) -> tauri::Theme {
    if theme.trim().eq_ignore_ascii_case("light") {
        tauri::Theme::Light
    } else {
        tauri::Theme::Dark
    }
}

#[tauri::command]
fn set_window_theme(app: AppHandle, theme: String) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.set_theme(Some(parse_window_theme(&theme)));
    }
}

fn show_main(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
    }
}

fn toggle_main(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let visible = w.is_visible().unwrap_or(false);
        let minimized = w.is_minimized().unwrap_or(false);
        let focused = w.is_focused().unwrap_or(false);
        if !visible || minimized || !focused {
            show_main(app);
        } else {
            let _ = w.hide();
        }
    }
}

/// Display a visible error for a packaging/GUI build and exit.
///
/// - On Windows: `MessageBoxW` is always visible, even when the binary was
///   built with `#![windows_subsystem = "windows"]` (no console window).
/// - On other platforms: stderr is sufficient.
fn show_lock_error_and_exit(msg: &str) -> ! {
    eprintln!("JARVIS: {}", msg);

    #[cfg(windows)]
    {
        use std::ffi::OsStr;
        use std::os::windows::ffi::OsStrExt;
        use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};
        unsafe {
            let title: Vec<u16> = OsStr::new("JARVIS – Already Running")
                .encode_wide()
                .chain(Some(0))
                .collect();
            let body = format!(
                "{}\n\nOnly one JARVIS instance can run per data directory.\n\
                 If this appears in error, delete:\n  %LOCALAPPDATA%\\JARVIS\\instance.lock",
                msg
            );
            let body_wide: Vec<u16> = OsStr::new(&body)
                .encode_wide()
                .chain(Some(0))
                .collect();
            MessageBoxW(
                std::ptr::null_mut(),
                body_wide.as_ptr(),
                title.as_ptr(),
                MB_OK | MB_ICONERROR,
            );
        }
    }

    std::process::exit(1);
}

pub fn run() {
    // Configure Chromium/WebView2 process flags BEFORE initializing Tauri/WebView2 so Windows 11
    // occlusion & background timer throttling never suspend AudioWorklet or RTCPeerConnection
    // when Chrome/Explorer covers the JARVIS window.
    apply_webview2_browser_args();

    // ORDER MATTERS: build the Tauri runtime first so that
    // tauri_plugin_single_instance can intercept a duplicate launch (the
    // common double-click case) and focus the existing window without ever
    // touching the lock or the backend.  The instance lock is acquired inside
    // .setup() which runs after plugin initialisation but before the supervisor
    // thread starts.  Any case the plugin does not handle (bypassed, crashed
    // primary, different data dir, etc.) hits the lock in setup() and shows
    // the MessageBox before the tray or backend exist.
    tauri::Builder::default()
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            // A second launch of the same exe: focus the existing window unless launched --minimized.
            if !has_minimized_arg(args) {
                show_main(app);
            }
        }))
        .invoke_handler(tauri::generate_handler![get_status, get_connection, restart_services, prepare_for_update, set_shell_prefs, set_window_theme])
        .setup(|app| {
            // Acquire the data-dir instance lock BEFORE the supervisor thread,
            // before runtime.json deletion, and before any backend spawn.
            let sup = match Supervisor::new() {
                Ok(s) => Arc::new(s),
                Err(msg) => show_lock_error_and_exit(&msg),
            };
            // Store in managed state so RunEvent::Exit can retrieve it.
            app.manage(sup.clone());

            let prefs = load_shell_prefs(sup.data_dir());
            let shell_state = Arc::new(ShellState::new(sup.data_dir().to_path_buf(), prefs));
            app.manage(shell_state.clone());

            let show = MenuItem::with_id(app, "show", "Show JARVIS", true, None::<&str>)?;
            let voice = MenuItem::with_id(app, "voice", "Start Voice Call", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit JARVIS", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show, &voice, &quit])?;
            let quit_state = shell_state.clone();
            let mut tray = TrayIconBuilder::new()
                .tooltip("JARVIS")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(move |app, event| match event.id.as_ref() {
                    "show" => show_main(app),
                    "voice" => {
                        show_main(app);
                        let _ = app.emit("tray-voice-listen", ());
                    }
                    "quit" => {
                        quit_state.mark_quitting();
                        app.exit(0);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_main(tray.app_handle());
                    }
                });
            if let Some(icon) = app.default_window_icon() {
                tray = tray.icon(icon.clone());
            }
            tray.build(app)?;

            // Respect start_minimized / --minimized before ever flashing the main window.
            if !prefs.start_minimized && !has_minimized_arg(std::env::args()) {
                show_main(app.handle());
            }

            // Register Ctrl+Alt+J off setup()'s main-thread blocking call so run_on_main_thread()
            // dispatches once the event loop is pumping; failures warn and never crash boot.
            let sc_app = app.handle().clone();
            let sc_sup = sup.clone();
            std::thread::spawn(move || {
                let toggle = Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT), Code::KeyJ);
                if let Err(e) = sc_app.global_shortcut().on_shortcut(toggle, |app, _shortcut, event| {
                    if event.state == ShortcutState::Pressed {
                        toggle_main(app);
                    }
                }) {
                    let msg = format!("Could not register global shortcut Ctrl+Alt+J: {e}");
                    eprintln!("JARVIS: {msg}");
                    sc_sup.log_startup(&msg);
                }
            });

            // Supervisor::start() spawns the background thread.  The supervisor
            // (and therefore the InstanceLock) lives in managed state for the
            // full application lifetime.
            sup.start(app.handle().clone());

            #[cfg(windows)]
            if let Some(w) = app.get_webview_window("main") {
                let _ = w.with_webview(|wv| unsafe {
                    use webview2_com::Microsoft::Web::WebView2::Win32::{
                        COREWEBVIEW2_PERMISSION_KIND, COREWEBVIEW2_PERMISSION_KIND_MICROPHONE,
                        COREWEBVIEW2_PERMISSION_STATE_ALLOW,
                    };
                    use webview2_com::{take_pwstr, PermissionRequestedEventHandler};
                    use windows_core::PWSTR;

                    if let Ok(core) = wv.controller().CoreWebView2() {
                        let mut token: i64 = 0;
                        let _ = core.add_PermissionRequested(
                            &PermissionRequestedEventHandler::create(Box::new(|_, args| {
                                let Some(args) = args else { return Ok(()) };
                                let mut kind = COREWEBVIEW2_PERMISSION_KIND::default();
                                args.PermissionKind(&mut kind)?;
                                if kind == COREWEBVIEW2_PERMISSION_KIND_MICROPHONE {
                                    let mut uri = PWSTR::null();
                                    let allowed = if args.Uri(&mut uri).is_ok() {
                                        let u = take_pwstr(uri);
                                        u.starts_with("http://localhost:1420/")
                                            || u.starts_with("http://tauri.localhost/")
                                            || u.starts_with("https://tauri.localhost/")
                                            || u.starts_with("tauri://localhost/")
                                    } else {
                                        false
                                    };
                                    if allowed {
                                        args.SetState(COREWEBVIEW2_PERMISSION_STATE_ALLOW)?;
                                    }
                                }
                                Ok(())
                            })),
                            &mut token,
                        );
                    }
                });
            }

            Ok(())
        })
        .on_window_event(|window, event| {
            let Some(st) = window.try_state::<Arc<ShellState>>() else {
                return;
            };
            match event {
                WindowEvent::CloseRequested { api, .. } => {
                    if should_hide_on_close(st.close_to_tray(), st.is_quitting()) {
                        api.prevent_close();
                        let _ = window.hide();
                    }
                }
                WindowEvent::Resized(_) => {
                    if st.minimize_to_tray()
                        && window.is_minimized().unwrap_or(false)
                        && window.is_visible().unwrap_or(false)
                    {
                        let _ = window.hide();
                    }
                }
                _ => {}
            }
        })
        .build(tauri::generate_context!())
        .expect("failed to build the JARVIS application")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                // Retrieve the supervisor from managed state and shut it down.
                // This kills the backend/agent cleanly before the OS drops the lock.
                if let Some(sup) = app.try_state::<Arc<Supervisor>>() {
                    sup.shutdown();
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::{
        has_minimized_arg, load_shell_prefs, merge_webview2_browser_args, save_shell_prefs,
        should_hide_on_close, ShellPrefs, WEBVIEW2_REQUIRED_ARGS,
    };
    use std::path::PathBuf;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn unique_tmp_dir(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        std::env::temp_dir().join(format!("jarvis_{tag}_{}_{}", std::process::id(), nanos))
    }

    #[test]
    fn shell_prefs_defaults_when_missing_or_corrupt() {
        let dir = unique_tmp_dir("prefs_default");
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(load_shell_prefs(&dir), ShellPrefs::default());

        std::fs::write(dir.join("shell-prefs.json"), "{not-valid-json").unwrap();
        assert_eq!(load_shell_prefs(&dir), ShellPrefs::default());

        // Partial JSON keeps missing fields at false default.
        std::fs::write(dir.join("shell-prefs.json"), r#"{"close_to_tray": true}"#).unwrap();
        assert_eq!(
            load_shell_prefs(&dir),
            ShellPrefs {
                close_to_tray: true,
                minimize_to_tray: false,
                start_minimized: false,
            }
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn shell_prefs_save_and_load_roundtrip_and_overwrite() {
        let dir = unique_tmp_dir("prefs_roundtrip");
        let first = ShellPrefs {
            close_to_tray: true,
            minimize_to_tray: false,
            start_minimized: true,
        };
        save_shell_prefs(&dir, first).unwrap();
        assert_eq!(load_shell_prefs(&dir), first);
        assert!(!dir.join("shell-prefs.json.tmp").exists());

        let second = ShellPrefs {
            close_to_tray: false,
            minimize_to_tray: true,
            start_minimized: false,
        };
        save_shell_prefs(&dir, second).unwrap();
        assert_eq!(load_shell_prefs(&dir), second);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn shell_prefs_helpers_handle_minimized_arg_and_quit_override() {
        assert!(has_minimized_arg(["jarvis.exe", "--minimized"]));
        assert!(!has_minimized_arg(["jarvis.exe", "--other"]));
        assert!(should_hide_on_close(true, false));
        assert!(!should_hide_on_close(true, true));
        assert!(!should_hide_on_close(false, false));
    }

    #[test]
    fn appends_all_required_webview2_flags_to_empty_env() {
        let out = merge_webview2_browser_args("");
        let tokens: Vec<&str> = out.split_whitespace().collect();
        for flag in WEBVIEW2_REQUIRED_ARGS {
            assert!(tokens.contains(flag), "missing required flag: {flag}");
        }
        assert_eq!(tokens.len(), WEBVIEW2_REQUIRED_ARGS.len());
    }

    #[test]
    fn preserves_existing_flags_without_duplication() {
        let existing = "--custom-flag=1 --disable-renderer-backgrounding  --another-opt";
        let out = merge_webview2_browser_args(existing);
        let tokens: Vec<&str> = out.split_whitespace().collect();
        assert!(tokens.contains(&"--custom-flag=1"));
        assert!(tokens.contains(&"--another-opt"));
        for flag in WEBVIEW2_REQUIRED_ARGS {
            let count = tokens.iter().filter(|t| *t == flag).count();
            assert_eq!(count, 1, "expected flag once: {flag} in {out}");
        }
        // Idempotent across repeated calls
        assert_eq!(merge_webview2_browser_args(&out), out);
    }

    #[test]
    fn updater_configs_declare_pubkey_endpoint_and_release_artifacts() {
        let base: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json")).expect("tauri.conf.json");
        let updater = &base["plugins"]["updater"];
        let pubkey = updater["pubkey"].as_str().unwrap_or("");
        assert!(pubkey.starts_with("dW50cnVzdGVkIGNvbW1lbnQ6"), "missing valid minisign pubkey");
        let endpoints = updater["endpoints"].as_array().expect("updater endpoints array");
        assert!(
            endpoints.iter().any(|e| e.as_str() == Some("https://github.com/Ragulvl/jarvis/releases/latest/download/latest.json")),
            "missing Ragulvl/jarvis latest.json endpoint"
        );
        assert_eq!(updater["windows"]["installMode"].as_str(), Some("passive"));

        let rel: serde_json::Value = serde_json::from_str(include_str!("../tauri.release.conf.json")).expect("tauri.release.conf.json");
        assert_eq!(rel["bundle"]["createUpdaterArtifacts"].as_bool(), Some(true));
    }

    #[test]
    fn parses_window_theme_and_defaults_main_window_dark() {
        assert_eq!(super::parse_window_theme("light"), tauri::Theme::Light);
        assert_eq!(super::parse_window_theme("Light"), tauri::Theme::Light);
        assert_eq!(super::parse_window_theme("dark"), tauri::Theme::Dark);
        assert_eq!(super::parse_window_theme("scifi"), tauri::Theme::Dark);
        assert_eq!(super::parse_window_theme(""), tauri::Theme::Dark);

        let base: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json")).expect("tauri.conf.json");
        assert_eq!(base["app"]["windows"][0]["theme"].as_str(), Some("Dark"));
    }
}