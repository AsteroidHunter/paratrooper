// Updates: the app checks for a new version 30 seconds after launch and every 12 hours, and a
// found update is downloaded, checked against the public key built into the app, and installed
// in the background, with no dialog and never a restart under the owner's hands. Once it is in
// place the App menu's "Check for Updates…" becomes "Restart to Update", which restarts the app
// into the new version. A check the owner asks for says what happened as a banner ("up to date",
// or "could not check"); a check the app makes by itself only writes the shell log. Debug builds
// make no check at all unless PARATROOPER_MAC_UPDATE_FEED names a feed, which then replaces the
// configured address, so no test run ever asks the real one. The decisions (which feed, what the
// menu says and does, which banner an outcome gets, whether an error is a refusal) are plain
// functions so they are tested without a running app or a network.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use tauri::menu::MenuItemKind;
use tauri::{AppHandle, Manager, Url};
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_updater::UpdaterExt;

use crate::shelllog;

// the menu item's id (menu.rs builds it; this file changes its words)
pub const MENU_ID: &str = "check-updates";
const CHECK_TEXT: &str = "Check for Updates…";
const RESTART_TEXT: &str = "Restart to Update";
const FIRST_CHECK_AFTER: Duration = Duration::from_secs(30);
const CHECK_EVERY: Duration = Duration::from_secs(12 * 60 * 60);
const UP_TO_DATE: &str = "Paratrooper is up to date.";
const CHECK_FAILED: &str = "Could not check for updates.";
// the banner's title for the app's own words (a chat banner's is "New message")
const BANNER_TITLE: &str = "Paratrooper";

// The version an update has put in place, once one has (None until then). Managed state.
#[derive(Default)]
pub struct Installed(Mutex<Option<String>>);

// Set while a check is running, so the schedule and the menu never run two at once.
#[derive(Default)]
pub struct Busy(AtomicBool);

// Where a check asks.
#[derive(Debug, PartialEq, Eq)]
pub enum Feed {
    // the address in the app's configuration
    Configured,
    // a test feed, replacing it
    Override(Url),
    // no check at all (a debug build with no feed named)
    Off,
}

// Release builds always ask the configured address and ignore the variable. Debug builds ask
// only a feed they were told about, and make no check without one.
pub fn feed(debug: bool, variable: Option<String>) -> Feed {
    if !debug {
        return Feed::Configured;
    }
    match variable.as_deref().map(Url::parse) {
        Some(Ok(url)) => Feed::Override(url),
        _ => Feed::Off,
    }
}

// What the menu item says: the check, or (once an update is in place) the restart.
pub fn menu_text(installed: bool) -> &'static str {
    if installed {
        RESTART_TEXT
    } else {
        CHECK_TEXT
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Click {
    Check,
    Restart,
}

pub fn click(installed: bool) -> Click {
    if installed {
        Click::Restart
    } else {
        Click::Check
    }
}

// How a check ended.
#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    UpToDate,
    Installed(String),
    Failed,
}

// The banner an outcome gets: only a check the owner asked for speaks, and an installed update
// speaks through the menu, not a banner.
pub fn banner(outcome: &Outcome, manual: bool) -> Option<&'static str> {
    if !manual {
        return None;
    }
    match outcome {
        Outcome::UpToDate => Some(UP_TO_DATE),
        Outcome::Failed => Some(CHECK_FAILED),
        Outcome::Installed(_) => None,
    }
}

// An update whose signature, or the version it was signed for, does not match is refused; the
// log says so apart from a network failure.
pub fn is_refusal(error: &tauri_plugin_updater::Error) -> bool {
    use tauri_plugin_updater::Error;
    matches!(
        error,
        Error::Minisign(_)
            | Error::Base64(_)
            | Error::SignatureUtf8(_)
            | Error::SignedVersionMismatch { .. }
    )
}

fn installed(app: &AppHandle) -> Option<String> {
    app.state::<Installed>()
        .0
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone()
}

// Starts the schedule: the first check after 30 seconds, then one every 12 hours. A debug build
// without a named feed starts nothing. Once an update is in place the schedule stops asking: the
// running app is still the old one and would find the same update again.
pub fn start(app: &AppHandle) {
    if feed(cfg!(debug_assertions), feed_variable()) == Feed::Off {
        shelllog::log("update schedule off (debug build, no feed named)");
        return;
    }
    let app = app.clone();
    std::thread::spawn(move || {
        std::thread::sleep(FIRST_CHECK_AFTER);
        while installed(&app).is_none() {
            tauri::async_runtime::block_on(run(&app, false));
            std::thread::sleep(CHECK_EVERY);
        }
    });
}

fn feed_variable() -> Option<String> {
    std::env::var("PARATROOPER_MAC_UPDATE_FEED").ok()
}

// The App menu item was clicked: restart into the update if one is in place, else check now.
pub fn on_menu(app: &AppHandle) {
    match click(installed(app).is_some()) {
        Click::Restart => {
            shelllog::log("restart to update");
            app.restart();
        }
        Click::Check => {
            let app = app.clone();
            tauri::async_runtime::spawn(async move { run(&app, true).await });
        }
    }
}

// One check, start to finish: ask, and when a newer version is there, download it, verify it
// and install it. Logs every step; `manual` says the owner asked, so the outcome gets a banner.
async fn run(app: &AppHandle, manual: bool) {
    if app.state::<Busy>().0.swap(true, Ordering::SeqCst) {
        return;
    }
    let outcome = check(app, manual).await;
    app.state::<Busy>().0.store(false, Ordering::SeqCst);
    if let Outcome::Installed(version) = &outcome {
        *app.state::<Installed>()
            .0
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = Some(version.clone());
        set_menu_text(app, true);
    }
    if let Some(text) = banner(&outcome, manual) {
        let _ = app
            .notification()
            .builder()
            .title(BANNER_TITLE)
            .body(text)
            .show();
    }
}

async fn check(app: &AppHandle, manual: bool) -> Outcome {
    shelllog::log(if manual {
        "update check (menu)"
    } else {
        "update check"
    });
    let builder = app.updater_builder();
    let builder = match feed(cfg!(debug_assertions), feed_variable()) {
        Feed::Off => {
            shelllog::log("update check skipped (debug build, no feed named)");
            return Outcome::Failed;
        }
        Feed::Override(url) => match builder.endpoints(vec![url]) {
            Ok(builder) => builder,
            Err(why) => {
                shelllog::log(&format!("update check failed: {why}"));
                return Outcome::Failed;
            }
        },
        Feed::Configured => builder,
    };
    let updater = match builder.build() {
        Ok(updater) => updater,
        Err(why) => {
            shelllog::log(&format!("update check failed: {why}"));
            return Outcome::Failed;
        }
    };
    let update = match updater.check().await {
        Ok(Some(update)) => update,
        Ok(None) => {
            shelllog::log("update none found");
            return Outcome::UpToDate;
        }
        Err(why) => {
            shelllog::log(&format!("update check failed: {why}"));
            return Outcome::Failed;
        }
    };
    let version = update.version.clone();
    shelllog::log(&format!("update found {version}"));
    match update.download_and_install(|_, _| {}, || {}).await {
        Ok(()) => {
            shelllog::log(&format!("update installed {version}"));
            Outcome::Installed(version)
        }
        Err(why) if is_refusal(&why) => {
            shelllog::log(&format!("update refused {version}: {why}"));
            Outcome::Failed
        }
        Err(why) => {
            shelllog::log(&format!("update failed {version}: {why}"));
            Outcome::Failed
        }
    }
}

// Changes the menu item's words, on the main thread.
fn set_menu_text(app: &AppHandle, installed: bool) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(MenuItemKind::MenuItem(item)) = handle.menu().and_then(|menu| menu.get(MENU_ID))
        {
            let _ = item.set_text(menu_text(installed));
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(text: &str) -> Url {
        Url::parse(text).unwrap()
    }

    #[test]
    fn a_release_build_always_asks_the_configured_address() {
        assert_eq!(feed(false, None), Feed::Configured);
        assert_eq!(
            feed(false, Some("http://127.0.0.1:5399/latest.json".into())),
            Feed::Configured
        );
    }

    #[test]
    fn a_debug_build_asks_only_a_feed_it_was_given() {
        assert_eq!(
            feed(true, Some("http://127.0.0.1:5399/latest.json".into())),
            Feed::Override(url("http://127.0.0.1:5399/latest.json"))
        );
        assert_eq!(feed(true, None), Feed::Off);
        assert_eq!(feed(true, Some(String::new())), Feed::Off);
        assert_eq!(feed(true, Some("not an address".into())), Feed::Off);
    }

    #[test]
    fn the_menu_item_says_restart_once_an_update_is_in_place() {
        assert_eq!(menu_text(false), "Check for Updates…");
        assert_eq!(menu_text(true), "Restart to Update");
        assert_eq!(click(false), Click::Check);
        assert_eq!(click(true), Click::Restart);
    }

    #[test]
    fn only_a_check_the_owner_asked_for_posts_a_banner() {
        assert_eq!(
            banner(&Outcome::UpToDate, true),
            Some("Paratrooper is up to date.")
        );
        assert_eq!(
            banner(&Outcome::Failed, true),
            Some("Could not check for updates.")
        );
        assert_eq!(banner(&Outcome::UpToDate, false), None);
        assert_eq!(banner(&Outcome::Failed, false), None);
    }

    #[test]
    fn an_installed_update_speaks_through_the_menu_not_a_banner() {
        assert_eq!(banner(&Outcome::Installed("0.1.1".into()), true), None);
        assert_eq!(banner(&Outcome::Installed("0.1.1".into()), false), None);
    }

    #[test]
    fn a_bad_signature_is_a_refusal_and_a_missing_feed_is_not() {
        use tauri_plugin_updater::Error;
        assert!(is_refusal(&Error::SignatureUtf8("x".into())));
        assert!(is_refusal(&Error::SignedVersionMismatch {
            signed: "0.1.0".into(),
            announced: "0.1.1".into(),
        }));
        assert!(!is_refusal(&Error::ReleaseNotFound));
        assert!(!is_refusal(&Error::Network("down".into())));
    }
}
