// The menu bar: App, Edit, View, Window. Tauri's default macOS menu is turned off (main.rs) and
// this one is built from Tauri's menu builders and predefined items. The Edit menu is not
// decoration: without Undo, Redo, Cut, Copy, Paste and Select All in the menu, WebKit gets no
// Command+C or Command+V at all. Quit is a custom item, so quitting always goes through
// `app.exit` and never depends on how a platform item reaches the run loop. What an item does is
// decided by `action` from its id alone, a pure mapping that is tested without a running app.
use tauri::menu::{AboutMetadata, Menu, MenuEvent, MenuItem, PredefinedMenuItem, Submenu};
use tauri::{AppHandle, Manager, Wry};

use crate::window;

pub const APP_NAME: &str = "Paratrooper";

const CHANGE_ADDRESS: &str = "change-address";
const QUIT: &str = "quit";
const RELOAD: &str = "reload";
const SHOW_WINDOW: &str = "show-window";

#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    ChangeAddress,
    Quit,
    Reload,
    ShowWindow,
    // a predefined item, which macOS carries out itself
    None,
}

pub fn action(id: &str) -> Action {
    match id {
        CHANGE_ADDRESS => Action::ChangeAddress,
        QUIT => Action::Quit,
        RELOAD => Action::Reload,
        SHOW_WINDOW => Action::ShowWindow,
        _ => Action::None,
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_custom_id_has_its_action() {
        assert_eq!(action("change-address"), Action::ChangeAddress);
        assert_eq!(action("quit"), Action::Quit);
        assert_eq!(action("reload"), Action::Reload);
        assert_eq!(action("show-window"), Action::ShowWindow);
    }

    #[test]
    fn anything_else_is_left_to_macos() {
        assert_eq!(action(""), Action::None);
        assert_eq!(action("copy"), Action::None);
        assert_eq!(action("Quit"), Action::None);
    }
}
