// The one window, "main", and the rules about what it may show. It is built in Rust (the config
// lists no windows) because its first page is only known at launch: the first-launch page, the
// saved address, or a debug address. It shows the first-launch page or the owner's origin and
// nothing else: every other web address a link or a script reaches for goes to the default
// browser, and everything else is refused, so a stray link can never strand the chat inside the
// app. Closing the window hides it (main.rs) and the app keeps running, which is what lets replies
// arrive with the window closed; `show` is how every way back in (Dock click, second launch,
// banner, menu) brings it forward. Pure decisions (`route`, `start_page`, `first_launch_path`,
// `token_script`, `launched_hidden`) are kept apart from the functions that need a running app so
// they can be tested without one.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use tauri::utils::config::BackgroundThrottlingPolicy;
use tauri::webview::{DownloadEvent, NewWindowResponse, PageLoadEvent};
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tauri_plugin_opener::OpenerExt;

use crate::{address, bridge, shelllog};

pub const LABEL: &str = "main";
// the window the first time, in points: a phone-shaped column that a wide window can grow from
const START_WIDTH: f64 = 720.0;
const START_HEIGHT: f64 = 800.0;
// 320 is the narrowest phone the page is built for, so it is the honest floor
const MIN_WIDTH: f64 = 320.0;
const MIN_HEIGHT: f64 = 480.0;
// a window whose page never finishes loading is shown anyway, so an unreachable address cannot
// leave an app with no window at all
const SHOW_ANYWAY_AFTER: Duration = Duration::from_secs(5);
// how long a rebuild waits for the old window's label to be released: 100 steps of 20 ms
const LABEL_WAIT_STEPS: u32 = 100;

// The one origin the window may show besides the first-launch page. Managed state, read by the
// router on every navigation, so changing the address takes effect with no restart.
#[derive(Default)]
pub struct Allowed(pub Mutex<Option<Url>>);

pub fn allow(app: &AppHandle, origin: Option<Url>) {
    *app.state::<Allowed>()
        .0
        .lock()
        .unwrap_or_else(|e| e.into_inner()) = origin;
}

pub fn allowed(app: &AppHandle) -> Option<Url> {
    app.state::<Allowed>()
        .0
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone()
}

#[derive(Debug, PartialEq, Eq)]
pub enum Route {
    // the window may show it
    Stay,
    // not for this window: the default browser opens it
    Browser,
    // goes nowhere
    Refuse,
}

// Where a navigation, a new-window request or a download may go. `allowed` is the saved (or
// debug) origin; None before any address is chosen.
pub fn route(url: &Url, allowed: Option<&Url>) -> Route {
    let scheme = url.scheme();
    if scheme == "tauri" && url.host_str() == Some("localhost") {
        return Route::Stay;
    }
    if url.as_str() == "about:blank" || url.as_str() == "about:srcdoc" {
        return Route::Stay;
    }
    if matches!(scheme, "http" | "https") {
        if allowed.is_some_and(|a| a.origin() == url.origin()) {
            return Route::Stay;
        }
        return Route::Browser;
    }
    Route::Refuse
}

// What the window opens on.
#[derive(Debug, PartialEq, Eq)]
pub enum Start {
    // the bundled first-launch page, with the current address filled in when changing it
    FirstLaunch(Option<Url>),
    // the owner's hosted page
    Page(Url),
}

// A debug address (a test run's) wins, then the saved one, then the first-launch page.
pub fn start_page(debug: Option<Url>, saved: Option<Url>) -> Start {
    match debug.or(saved) {
        Some(origin) => Start::Page(origin),
        None => Start::FirstLaunch(None),
    }
}

// The first-launch page's path inside the app, with `?current=<address>` when one is to be
// filled in. The query is built by the URL type, so an odd address cannot break the page's own.
pub fn first_launch_path(current: Option<&Url>) -> String {
    let mut url = Url::parse("tauri://localhost/index.html").expect("a fixed address parses");
    if let Some(current) = current {
        let shown = current.origin().ascii_serialization();
        url.query_pairs_mut().append_pair("current", &shown);
    }
    match url.query() {
        Some(query) => format!("index.html?{query}"),
        None => "index.html".to_string(),
    }
}

// True when the app was started with --hidden (Open at Login does this): no window until asked.
pub fn launched_hidden(args: impl IntoIterator<Item = String>) -> bool {
    args.into_iter().skip(1).any(|a| a == "--hidden")
}

// Debug builds only: PARATROOPER_MAC_ADDRESS stands in for the saved address, without saving it.
pub fn debug_address() -> Option<Url> {
    if !cfg!(debug_assertions) {
        return None;
    }
    address_from_env(std::env::var("PARATROOPER_MAC_ADDRESS").ok())
}

pub fn address_from_env(value: Option<String>) -> Option<Url> {
    address::normalise(&value?).ok()
}

// Debug builds only: PARATROOPER_MAC_TEST_TOKEN, seeded into the page's own sign-in storage.
fn debug_token() -> Option<String> {
    if !cfg!(debug_assertions) {
        return None;
    }
    std::env::var("PARATROOPER_MAC_TEST_TOKEN")
        .ok()
        .filter(|t| !t.is_empty())
}

// An initialization script that signs a test page in: on the given origin only, it sets
// localStorage.paratrooper_token when that is empty. Both values are written as JSON strings,
// so nothing in either can end the string early.
pub fn token_script(origin: &Url, token: &str) -> String {
    let origin = serde_json::to_string(&origin.origin().ascii_serialization()).unwrap_or_default();
    let token = serde_json::to_string(token).unwrap_or_default();
    format!(
        "(function () {{ try {{ if (location.origin !== {origin}) return; \
         if (!window.localStorage.getItem(\"paratrooper_token\")) {{ \
         window.localStorage.setItem(\"paratrooper_token\", {token}); }} }} catch (e) {{}} }})();"
    )
}

// An address for the log: its origin and path, never its query or fragment.
fn loggable(url: &Url) -> String {
    let mut shown = url.clone();
    shown.set_query(None);
    shown.set_fragment(None);
    shown.to_string()
}

// A link goes to the default browser through the opener plugin; only the host is logged.
pub fn open_in_browser(app: &AppHandle, url: &Url) {
    shelllog::log(&format!("link to browser host={}", address::label(url)));
    let _ = app.opener().open_url(url.as_str(), None::<&str>);
}

// Builds "main" on `start`. `show` says whether it is to be shown once its first page has
// loaded (or after five seconds), which a launch with --hidden asks not to.
pub fn build(app: &AppHandle, start: Start, show: bool) -> tauri::Result<WebviewWindow> {
    let (url, token_origin) = match &start {
        Start::FirstLaunch(current) => (
            WebviewUrl::App(first_launch_path(current.as_ref()).into()),
            None,
        ),
        Start::Page(origin) => (WebviewUrl::External(origin.clone()), Some(origin.clone())),
    };
    let revealed = Arc::new(AtomicBool::new(false));
    let measured = Arc::new(AtomicBool::new(false));
    let (nav, new_window, download, load) = (app.clone(), app.clone(), app.clone(), app.clone());
    let load_revealed = revealed.clone();

    let mut builder = WebviewWindowBuilder::new(app, LABEL, url)
        .title("Paratrooper")
        .inner_size(START_WIDTH, START_HEIGHT)
        .min_inner_size(MIN_WIDTH, MIN_HEIGHT)
        .hidden_title(true)
        .visible(false)
        .background_throttling(BackgroundThrottlingPolicy::Disabled)
        .disable_drag_drop_handler()
        .on_navigation(move |url| match route(url, allowed(&nav).as_ref()) {
            Route::Stay => true,
            Route::Browser => {
                open_in_browser(&nav, url);
                false
            }
            Route::Refuse => {
                shelllog::log(&format!("link refused scheme={}", url.scheme()));
                false
            }
        })
        .on_new_window(move |url, _features| {
            match route(&url, allowed(&new_window).as_ref()) {
                Route::Stay if matches!(url.scheme(), "http" | "https") => {
                    // the owner's own page asking for a second window: the one window goes there
                    if let Some(window) = new_window.get_webview_window(LABEL) {
                        let _ = window.navigate(url);
                    }
                }
                Route::Browser => open_in_browser(&new_window, &url),
                _ => {}
            }
            NewWindowResponse::Deny
        })
        .on_download(move |_webview, event| {
            if let DownloadEvent::Requested { url, .. } = event {
                if matches!(url.scheme(), "http" | "https") {
                    open_in_browser(&download, &url);
                }
                return false;
            }
            true
        })
        .on_page_load(move |window, payload| {
            if payload.event() != PageLoadEvent::Finished {
                return;
            }
            shelllog::log(&format!("page loaded {}", loggable(payload.url())));
            if !measured.swap(true, Ordering::SeqCst) {
                log_sizes(&window);
            }
            if show && !load_revealed.swap(true, Ordering::SeqCst) {
                show_main(&load);
            }
        });
    if let Some(origin) = token_origin {
        // the bridge goes on the hosted page before any of its own scripts run
        builder = builder.initialization_script(bridge::script(
            &origin,
            &app.package_info().version.to_string(),
        ));
        if let Some(token) = debug_token() {
            builder = builder
                .initialization_script(token_script(&origin, &token))
                .initialization_script(bridge::probe_script(&origin));
        }
    }
    let window = builder.build()?;
    standard_title_bar(&window);

    if show {
        let fallback = app.clone();
        std::thread::spawn(move || {
            std::thread::sleep(SHOW_ANYWAY_AFTER);
            let for_main = fallback.clone();
            let _ = fallback.run_on_main_thread(move || {
                if !revealed.swap(true, Ordering::SeqCst) {
                    shelllog::log("page did not finish loading in time");
                    show_main(&for_main);
                }
            });
        });
    }
    Ok(window)
}

// Gives the window a standard title bar with the page below it (see appkit.rs). Tauri built the
// window with the page under the title bar, and the window-state plugin has already restored
// the saved (or the first-run) size on that footing, where the content size is the whole frame.
// Taking the style bit off shrinks the content by the title bar, so the content size read before
// is set again after, and the corner is put back, which keeps the size the owner left it at.
fn standard_title_bar(window: &WebviewWindow) {
    let Ok(ns_window) = window.ns_window() else {
        return;
    };
    let (size, position) = (window.inner_size(), window.outer_position());
    crate::appkit::set_full_size_content(ns_window, false);
    if let Ok(size) = size {
        let _ = window.set_size(size);
    }
    if let Ok(position) = position {
        let _ = window.set_position(position);
    }
}

// Replaces "main" with a new one on `start`, shown when it has loaded (the owner is looking: they
// just connected or chose Change Address). Called on the main thread. Destroying a window is not
// finished when `destroy` returns, and the label stays taken until it is, so the new window is
// built from a short wait on another thread, back on the main thread, once the label is free.
pub fn rebuild(app: &AppHandle, start: Start) {
    if let Some(old) = app.get_webview_window(LABEL) {
        let _ = old.destroy();
    }
    let app = app.clone();
    std::thread::spawn(move || {
        for _ in 0..LABEL_WAIT_STEPS {
            if app.get_webview_window(LABEL).is_none() {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        let on_main = app.clone();
        let _ = app.run_on_main_thread(move || {
            if let Err(why) = build(&on_main, start, true) {
                shelllog::log(&format!("window build failed: {why}"));
            }
        });
    });
}

// The window's outer and inner sizes in points, logged once per window. The outer height is
// larger than the inner by the title bar; equal heights would mean the page sits under it.
fn log_sizes(window: &WebviewWindow) {
    let scale = window.scale_factor().unwrap_or(1.0);
    if let (Ok(outer), Ok(inner)) = (window.outer_size(), window.inner_size()) {
        let (outer, inner) = (
            outer.to_logical::<f64>(scale),
            inner.to_logical::<f64>(scale),
        );
        shelllog::log(&format!(
            "window outer={:.0}x{:.0} inner={:.0}x{:.0}",
            outer.width, outer.height, inner.width, inner.height
        ));
    }
}

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(LABEL) {
        let _ = window.unminimize();
        let _ = window.show();
        if let Ok(ns_window) = window.ns_window() {
            crate::appkit::order_front_regardless(ns_window);
        }
        let _ = window.set_focus();
        shelllog::log("window shown");
    }
}

// Brings the window forward: unminimised, shown, focused, and the app unhidden if it was hidden.
// Every way back in goes through here.
pub fn show(app: &AppHandle) {
    let _ = app.show();
    show_main(app);
}

// Closing hides the window and the app keeps running. A window in full screen leaves it first
// (hiding a full-screen window would leave an empty space behind), so the hide waits, for at
// most two seconds, for macOS to finish leaving.
pub fn hide(app: &AppHandle) {
    shelllog::log("window closed");
    let Some(window) = app.get_webview_window(LABEL) else {
        return;
    };
    if !window.is_fullscreen().unwrap_or(false) {
        let _ = window.hide();
        return;
    }
    let _ = window.set_fullscreen(false);
    let waiting = app.clone();
    std::thread::spawn(move || {
        for _ in 0..40 {
            std::thread::sleep(Duration::from_millis(50));
            if !window.is_fullscreen().unwrap_or(false) {
                break;
            }
        }
        let on_main = waiting.clone();
        let _ = waiting.run_on_main_thread(move || {
            if let Some(window) = on_main.get_webview_window(LABEL) {
                let _ = window.hide();
            }
        });
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(text: &str) -> Url {
        Url::parse(text).unwrap()
    }

    fn rig() -> Url {
        url("http://127.0.0.1:5391")
    }

    #[test]
    fn the_first_launch_page_and_blank_pages_stay() {
        assert_eq!(
            route(&url("tauri://localhost/index.html?current=x"), None),
            Route::Stay
        );
        assert_eq!(route(&url("about:blank"), None), Route::Stay);
        assert_eq!(route(&url("about:srcdoc"), Some(&rig())), Route::Stay);
    }

    #[test]
    fn the_allowed_origin_stays_on_any_path() {
        assert_eq!(
            route(&url("http://127.0.0.1:5391/"), Some(&rig())),
            Route::Stay
        );
        assert_eq!(
            route(&url("http://127.0.0.1:5391/api/x?y=1"), Some(&rig())),
            Route::Stay
        );
    }

    #[test]
    fn a_different_port_or_scheme_is_another_origin() {
        assert_eq!(
            route(&url("http://127.0.0.1:5392/"), Some(&rig())),
            Route::Browser
        );
        assert_eq!(
            route(&url("https://127.0.0.1:5391/"), Some(&rig())),
            Route::Browser
        );
        assert_eq!(
            route(&url("http://localhost:5391/"), Some(&rig())),
            Route::Browser
        );
    }

    #[test]
    fn other_web_addresses_go_to_the_browser() {
        let owner = url("https://my.example");
        assert_eq!(
            route(&url("https://github.com/x/y/pull/1"), Some(&owner)),
            Route::Browser
        );
        assert_eq!(
            route(&url("http://other.example/"), Some(&owner)),
            Route::Browser
        );
        // before any address is chosen nothing is the owner's
        assert_eq!(route(&url("https://my.example/"), None), Route::Browser);
    }

    #[test]
    fn every_other_scheme_is_refused() {
        let owner = url("https://my.example");
        for text in [
            "mailto:a@b.example",
            "file:///etc/hosts",
            "javascript:alert(1)",
            "ftp://x.example/",
            "data:text/html,x",
            "blob:https://my.example/1234",
            "tauri://other/index.html",
        ] {
            assert_eq!(route(&url(text), Some(&owner)), Route::Refuse, "{text}");
        }
    }

    #[test]
    fn the_start_page_prefers_debug_then_saved_then_first_launch() {
        let (a, b) = (url("http://127.0.0.1:5391/"), url("https://my.example/"));
        assert_eq!(start_page(Some(a.clone()), Some(b.clone())), Start::Page(a));
        assert_eq!(start_page(None, Some(b.clone())), Start::Page(b));
        assert_eq!(start_page(None, None), Start::FirstLaunch(None));
    }

    #[test]
    fn the_first_launch_path_fills_in_the_current_address() {
        assert_eq!(first_launch_path(None), "index.html");
        assert_eq!(
            first_launch_path(Some(&url("https://x.example/"))),
            "index.html?current=https%3A%2F%2Fx.example"
        );
    }

    #[test]
    fn hidden_is_read_from_the_arguments_after_the_program_name() {
        let args = |list: &[&str]| list.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert!(launched_hidden(args(&["Paratrooper", "--hidden"])));
        assert!(!launched_hidden(args(&["Paratrooper"])));
        assert!(!launched_hidden(args(&["--hidden"])));
        assert!(!launched_hidden(args(&["Paratrooper", "--other"])));
    }

    #[test]
    fn the_env_address_is_cleaned_like_a_typed_one() {
        assert_eq!(
            address_from_env(Some("http://127.0.0.1:5391/x".into())),
            Some(rig())
        );
        assert_eq!(address_from_env(Some("http://x.example".into())), None);
        assert_eq!(address_from_env(None), None);
    }

    #[test]
    fn the_token_script_is_limited_to_its_origin_and_quotes_its_values() {
        let script = token_script(&rig(), "a\"b");
        assert!(script.contains("location.origin !== \"http://127.0.0.1:5391\""));
        assert!(script.contains("paratrooper_token"));
        assert!(script.contains("\"a\\\"b\""));
        assert!(script.contains("getItem"));
    }

    #[test]
    fn the_logged_address_has_no_query() {
        assert_eq!(
            loggable(&url(
                "tauri://localhost/index.html?current=https%3A%2F%2Fx.example"
            )),
            "tauri://localhost/index.html"
        );
    }
}
