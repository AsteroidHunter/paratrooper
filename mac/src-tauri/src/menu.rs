// The menu bar: App, Edit, View, Window. Tauri's default macOS menu is turned off (main.rs) and
// this one is built from Tauri's menu builders and predefined items. The Edit menu is not
// decoration: without Undo, Redo, Cut, Copy, Paste and Select All in the menu, WebKit gets no
// Command+C or Command+V at all. Quit is a custom item, so quitting always goes through
// `app.exit` and never depends on how a platform item reaches the run loop. What an item does is
// decided by `action` from its id alone, a pure mapping that is tested without a running app.
// The App menu also holds two items whose words or state come from elsewhere: "Open at Login"
// (a check mark that follows the login item macOS holds, off until the owner ticks it, never
// ticked by the build) and "Check for Updates…" (which becomes "Restart to Update", updates.rs).
use tauri::menu::{
    AboutMetadata, CheckMenuItem, Menu, MenuEvent, MenuItem, MenuItemKind, PredefinedMenuItem,
    Submenu,
};
use tauri::{AppHandle, Manager, Wry};
use tauri_plugin_autostart::{AutoLaunchManager, ManagerExt};

use crate::{shelllog, updates, window};

pub const APP_NAME: &str = "Paratrooper";

const CHANGE_ADDRESS: &str = "change-address";
const OPEN_AT_LOGIN: &str = "open-at-login";
const QUIT: &str = "quit";
const RELOAD: &str = "reload";
const SHOW_WINDOW: &str = "show-window";

#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    ChangeAddress,
    CheckUpdates,
    OpenAtLogin,
    Quit,
    Reload,
    ShowWindow,
    // a predefined item, which macOS carries out itself
    None,
}

pub fn action(id: &str) -> Action {
    match id {
        CHANGE_ADDRESS => Action::ChangeAddress,
        updates::MENU_ID => Action::CheckUpdates,
        OPEN_AT_LOGIN => Action::OpenAtLogin,
        QUIT => Action::Quit,
        RELOAD => Action::Reload,
        SHOW_WINDOW => Action::ShowWindow,
        _ => Action::None,
    }
}

// The check mark's state from what macOS says about the login item. Not being able to read it
// counts as off: the item then shows what a fresh install shows.
pub fn login_checked<E>(read: Result<bool, E>) -> bool {
    read.unwrap_or(false)
}

#[derive(Debug, PartialEq, Eq)]
pub enum LoginChange {
    Enable,
    Disable,
}

// A click flips the check mark itself, so the mark as it is after the click is what the owner
// asked for.
pub fn login_change(checked_after_click: bool) -> LoginChange {
    if checked_after_click {
        LoginChange::Enable
    } else {
        LoginChange::Disable
    }
}

pub fn build(app: &AppHandle) -> tauri::Result<Menu<Wry>> {
    let about = AboutMetadata {
        name: Some(APP_NAME.into()),
        version: Some(app.package_info().version.to_string()),
        ..Default::default()
    };
    let app_menu = Submenu::with_items(
        app,
        APP_NAME,
        true,
        &[
            &PredefinedMenuItem::about(app, Some("About Paratrooper"), Some(about))?,
            &PredefinedMenuItem::separator(app)?,
            &MenuItem::with_id(app, CHANGE_ADDRESS, "Change Address…", true, None::<&str>)?,
            &MenuItem::with_id(
                app,
                updates::MENU_ID,
                updates::menu_text(false),
                true,
                None::<&str>,
            )?,
            &CheckMenuItem::with_id(
                app,
                OPEN_AT_LOGIN,
                "Open at Login",
                true,
                login_checked(
                    app.try_state::<AutoLaunchManager>()
                        .map(|login| login.is_enabled())
                        .unwrap_or(Ok(false)),
                ),
                None::<&str>,
            )?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::services(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::hide(app, Some("Hide Paratrooper"))?,
            &PredefinedMenuItem::hide_others(app, None)?,
            &PredefinedMenuItem::show_all(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &MenuItem::with_id(app, QUIT, "Quit Paratrooper", true, Some("CmdOrCtrl+Q"))?,
        ],
    )?;
    let edit = Submenu::with_items(
        app,
        "Edit",
        true,
        &[
            &PredefinedMenuItem::undo(app, None)?,
            &PredefinedMenuItem::redo(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, None)?,
            &PredefinedMenuItem::copy(app, None)?,
            &PredefinedMenuItem::paste(app, None)?,
            &PredefinedMenuItem::select_all(app, None)?,
        ],
    )?;
    let view = Submenu::with_items(
        app,
        "View",
        true,
        &[
            &MenuItem::with_id(app, RELOAD, "Reload", true, Some("CmdOrCtrl+R"))?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::fullscreen(app, Some("Enter Full Screen"))?,
        ],
    )?;
    let window_menu = Submenu::with_items(
        app,
        "Window",
        true,
        &[
            &PredefinedMenuItem::minimize(app, None)?,
            &PredefinedMenuItem::maximize(app, Some("Zoom"))?,
            // Command+W comes with the predefined item; the close it sends is turned into a hide
            &PredefinedMenuItem::close_window(app, Some("Close Window"))?,
            &PredefinedMenuItem::separator(app)?,
            &MenuItem::with_id(app, SHOW_WINDOW, "Paratrooper", true, Some("CmdOrCtrl+0"))?,
        ],
    )?;
    Menu::with_items(app, &[&app_menu, &edit, &view, &window_menu])
}

pub fn on_event(app: &AppHandle, event: MenuEvent) {
    match action(event.id().as_ref()) {
        Action::ChangeAddress => {
            let current = window::allowed(app);
            window::rebuild(app, window::Start::FirstLaunch(current));
        }
        Action::CheckUpdates => updates::on_menu(app),
        Action::OpenAtLogin => change_login_item(app),
        Action::Quit => app.exit(0),
        Action::Reload => {
            if let Some(main) = app.get_webview_window(window::LABEL) {
                let _ = main.reload();
            }
        }
        Action::ShowWindow => window::show(app),
        Action::None => {}
    }
}

// Turns the login item on or off to match the check mark. If macOS refuses, the mark is put back
// so the menu never says something that is not so.
fn change_login_item(app: &AppHandle) {
    let Some(MenuItemKind::Check(item)) = app.menu().and_then(|menu| menu.get(OPEN_AT_LOGIN))
    else {
        return;
    };
    let Ok(checked) = item.is_checked() else {
        return;
    };
    let login = app.autolaunch();
    let done = match login_change(checked) {
        LoginChange::Enable => login.enable(),
        LoginChange::Disable => login.disable(),
    };
    match done {
        Ok(()) => shelllog::log(&format!(
            "open at login {}",
            if checked { "on" } else { "off" }
        )),
        Err(why) => {
            shelllog::log(&format!("open at login failed: {why}"));
            let _ = item.set_checked(!checked);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_custom_id_has_its_action() {
        assert_eq!(action("change-address"), Action::ChangeAddress);
        assert_eq!(action("quit"), Action::Quit);
        assert_eq!(action("reload"), Action::Reload);
        assert_eq!(action("show-window"), Action::ShowWindow);
        assert_eq!(action("open-at-login"), Action::OpenAtLogin);
        assert_eq!(action("check-updates"), Action::CheckUpdates);
    }

    #[test]
    fn the_login_mark_follows_the_login_item_and_is_off_when_unreadable() {
        assert!(login_checked::<()>(Ok(true)));
        assert!(!login_checked::<()>(Ok(false)));
        assert!(!login_checked(Err("unreadable")));
    }

    #[test]
    fn a_tick_enables_the_login_item_and_an_untick_disables_it() {
        assert_eq!(login_change(true), LoginChange::Enable);
        assert_eq!(login_change(false), LoginChange::Disable);
    }

    #[test]
    fn anything_else_is_left_to_macos() {
        assert_eq!(action(""), Action::None);
        assert_eq!(action("copy"), Action::None);
        assert_eq!(action("Quit"), Action::None);
    }
}
