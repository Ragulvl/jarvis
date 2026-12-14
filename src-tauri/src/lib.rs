mod supervisor;

use std::sync::Arc;
use supervisor::{ConnInfo, Status, Supervisor};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, WindowEvent};

const CLOSE_TO_TRAY: bool = false;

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

fn show_main(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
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
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            // A second launch of the same exe: just focus the existing window.
            show_main(app);
        }))
        .invoke_handler(tauri::generate_handler![get_status, get_connection, restart_services, prepare_for_update])
        .setup(|app| {
            // Acquire the data-dir instance lock BEFORE the supervisor thread,
            // before runtime.json deletion, and before any backend spawn.
            let sup = match Supervisor::new() {
                Ok(s) => Arc::new(s),
                Err(msg) => show_lock_error_and_exit(&msg),
            };
            // Store in managed state so RunEvent::Exit can retrieve it.
            app.manage(sup.clone());

            let show = MenuItem::with_id(app, "show", "Show JARVIS", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit JARVIS", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show, &quit])?;
            let mut tray = TrayIconBuilder::new()
                .tooltip("JARVIS")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "show" => show_main(app),
                    "quit" => app.exit(0),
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
            if CLOSE_TO_TRAY {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    let _ = window.hide();
                }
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
    use super::{merge_webview2_browser_args, WEBVIEW2_REQUIRED_ARGS};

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
}