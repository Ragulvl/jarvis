use std::path::Path;

fn watch_if_exists(path: &str) {
    if Path::new(path).exists() {
        println!("cargo:rerun-if-changed={path}");
    }
}

fn main() {
    println!("cargo:rerun-if-changed=tauri.conf.json");
    println!("cargo:rerun-if-changed=tauri.release.conf.json");
    watch_if_exists("installer.nsh");
    watch_if_exists("../dist");
    watch_if_exists("binaries");
    watch_if_exists("binaries/jarvis-backend");
    watch_if_exists("binaries/jarvis-agent");
    watch_if_exists("binaries/jarvis-backend/jarvis-backend.exe");
    watch_if_exists("binaries/jarvis-agent/jarvis-agent.exe");
    watch_if_exists("binaries/jarvis-backend/_internal/jarvis_backend/build_meta.json");
    tauri_build::build()
}
