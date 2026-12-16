// Build script: has tauri-build generate the permissions for the two commands the first-launch
// page may call, so capabilities/first-launch.json can grant them by name and nothing else. The
// commands are listed here, not found by scanning, so a command added later is unreachable until
// someone lists it on purpose.
fn main() {
    let app = tauri_build::AppManifest::new().commands(&["check_address", "open_address"]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(app))
        .expect("tauri build script failed");
}
