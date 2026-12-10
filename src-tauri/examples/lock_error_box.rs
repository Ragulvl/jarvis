//! Verifies the lock-error MessageBox path in a real binary: shows the exact
//! same MessageBoxW call that lib.rs uses when the instance lock is held,
//! so we can confirm a visible window appears (and close it programmatically).
use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};

fn main() {
    let title: Vec<u16> = OsStr::new("JARVIS \u{2013} Already Running")
        .encode_wide()
        .chain(Some(0))
        .collect();
    let body = "Another JARVIS instance is already running with this data directory.\n\nOnly one JARVIS instance can run per data directory.\nIf this appears in error, delete:\n  %LOCALAPPDATA%\\JARVIS\\instance.lock";
    let body_wide: Vec<u16> = OsStr::new(body)
        .encode_wide()
        .chain(Some(0))
        .collect();
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(),
            body_wide.as_ptr(),
            title.as_ptr(),
            MB_OK | MB_ICONERROR,
        );
    }
    println!("messagebox dismissed");
}