mod supervisor;

use std::sync::Arc;
use supervisor::{ConnInfo, Status, Supervisor};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, WindowEvent};

const CLOSE_TO_TRAY: bool = false;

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
    // ORDER MATTERS: build the Tauri runtime first so that
    // tauri_plugin_single_instance can intercept a duplicate launch (the
    // common double-click case) and focus the existing window without ever
    // touching the lock or the backend.  The instance lock is acquired inside
    // .setup() which runs after plugin initialisation but before the supervisor
    // thread starts.  Any case the plugin does not handle (bypassed, crashed
    // primary, different data dir, etc.) hits the lock in setup() and shows
    // the MessageBox before the tray or backend exist.
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            // A second launch of the same exe: just focus the existing window.
            show_main(app);
        }))
        .invoke_handler(tauri::generate_handler![get_status, get_connection, restart_services])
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