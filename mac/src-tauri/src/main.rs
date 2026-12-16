// Paratrooper for the Mac: a Tauri shell that loads the owner's hosted Paratrooper page in one
// window and does the Mac things around it (menu bar, Dock, a log of what it did). It never
// renders chat itself. This file wires the pieces: plugins in the order that matters (the
// single-instance plugin first, so a second launch hands over before anything else starts), the
// window's close and focus events, the Dock's reopen, and the start-up choice of first page.
// The behaviour lives in address.rs (the address and its check), window.rs (the window and what
// it may show), bridge.rs (the two calls the hosted page may make), menu.rs (the menu bar),
// updates.rs (the updater) and shelllog.rs (the trail the checks read).
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod address;
mod appkit;
mod bridge;
mod menu;
mod shelllog;
mod updates;
mod window;

use tauri::{Manager, RunEvent, WindowEvent};
use tauri_plugin_window_state::StateFlags;

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            shelllog::log("second launch");
            window::show(app);
        }))
        // size, place and zoomed state only: restoring hidden or full-screen state at launch would
        // start the app invisible or in a space of its own
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(StateFlags::SIZE | StateFlags::POSITION | StateFlags::MAXIMIZED)
                .build(),
        )
        // banners for the hosted page (bridge.rs); after the window-state plugin
        .plugin(tauri_plugin_notification::init())
        // Open at Login: a LaunchAgent that starts the app hidden (the owner ticks it in the App
        // menu; nothing here ever turns it on)
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .macos_launcher(tauri_plugin_autostart::MacosLauncher::LaunchAgent)
                .arg("--hidden")
                .app_name(menu::APP_NAME)
                .build(),
        )
        // updates (updates.rs); the key and the address come from tauri.conf.json
        .plugin(tauri_plugin_updater::Builder::new().build())
        // no script injected into pages: links are routed by window.rs, not by the plugin
        .plugin(
            tauri_plugin_opener::Builder::new()
                .open_js_links_on_click(false)
                .build(),
        )
        .enable_macos_default_menu(false)
        .menu(menu::build)
        .on_menu_event(menu::on_event)
        .invoke_handler(tauri::generate_handler![
            address::check_address,
            address::open_address,
            bridge::notify,
            bridge::set_badge
        ])
        .manage(window::Allowed::default())
        .manage(updates::Installed::default())
        .manage(updates::Busy::default())
        .setup(|app| {
            let handle = app.handle();
            shelllog::start(handle);
            bridge::on_banner_tap(handle);
            updates::start(handle);
            let hidden = window::launched_hidden(std::env::args());
            let debug = window::debug_address();
            let saved = handle
                .path()
                .app_config_dir()
                .ok()
                .and_then(|dir| address::load(&dir));
            let start = window::start_page(debug, saved);
            if let window::Start::Page(origin) = &start {
                window::allow(handle, Some(origin.clone()));
                bridge::grant(handle, origin);
            }
            window::build(handle, start, !hidden)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() != window::LABEL {
                return;
            }
            match event {
                // closing hides: the app keeps running so replies keep arriving
                WindowEvent::CloseRequested { api, .. } => {
                    api.prevent_close();
                    window::hide(window.app_handle());
                }
                WindowEvent::Focused(focused) => shelllog::log(&format!("focus {focused}")),
                _ => {}
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building Paratrooper");

    app.run(|app, event| match event {
        // a Dock click while the window is hidden
        RunEvent::Reopen { .. } => window::show(app),
        // the last window going away (as in a rebuild) is not a reason to quit; Command+Q is
        RunEvent::ExitRequested { api, code, .. } if code.is_none() => api.prevent_exit(),
        _ => {}
    });
}
