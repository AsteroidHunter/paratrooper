// The bridge between the hosted page and the shell: the two calls the page may make (a banner
// and the Dock badge), the script that puts them on the page, and the run-time grant that lets
// only the saved address reach them. The page never learns it is in Tauri: it finds an object,
// `window.paratrooperMac`, with a version, `notify(text)` and `setBadge(count)`, and turns its
// Mac behaviours on when that object is there. Nothing else is reachable from the page: the grant
// names these two commands and no plugin or core permission, so there is no file, window or
// shell access from a remote origin. The decisions (the script, the text cut, the badge number,
// whether a banner is wanted) are plain functions so they are tested without a running app.
use std::collections::HashSet;
use std::sync::Mutex;

use tauri::ipc::CapabilityBuilder;
use tauri::{AppHandle, Manager, Url, WebviewWindow};
use tauri_plugin_notification::NotificationExt;

use crate::{shelllog, window};

// a banner's text is cut here, as the page cuts it before sending
const MAX_TEXT_CHARS: usize = 200;
// the Dock badge never shows more than this
const MAX_BADGE: u32 = 9999;
// the phone's banner title (pwa/public/sw.js)
const TITLE: &str = "New message";

// Origins that already have their grant, so a second grant for the same address adds nothing.
static GRANTED: Mutex<Option<HashSet<String>>> = Mutex::new(None);

// The address pattern the grant is made for: the origin and everything under it.
pub fn grant_pattern(origin: &Url) -> String {
    format!("{}/*", origin.origin().ascii_serialization())
}

// Lets the page at `origin` call `notify` and `set_badge`, and nothing else. Made before the
// window loads the origin. A remote grant (`local(false)`) never applies to the bundled
// first-launch page, which has its own static one.
pub fn grant(app: &AppHandle, origin: &Url) {
    let pattern = grant_pattern(origin);
    {
        let mut done = GRANTED.lock().unwrap_or_else(|e| e.into_inner());
        if !done
            .get_or_insert_with(HashSet::new)
            .insert(pattern.clone())
        {
            return;
        }
    }
    let capability = CapabilityBuilder::new("hosted-page")
        .remote(pattern)
        .local(false)
        .window(window::LABEL)
        .permission("allow-notify")
        .permission("allow-set-badge");
    if let Err(why) = app.add_capability(capability) {
        shelllog::log(&format!("bridge grant failed: {why}"));
    }
}

// The initialization script: on the saved origin only, defines `window.paratrooperMac` as a
// frozen object, not writable and not configurable, so the page's own scripts cannot replace it.
// Each call looks up Tauri's invoke at call time (the global one first, the internal one when the
// global is missing) and swallows every failure: a banner that cannot be shown must never break
// the chat. Both values are written as JSON strings, so nothing in them can end the string early.
pub fn script(origin: &Url, version: &str) -> String {
    let origin = serde_json::to_string(&origin.origin().ascii_serialization()).unwrap_or_default();
    let version = serde_json::to_string(version).unwrap_or_default();
    format!(
        "(function () {{ try {{ if (location.origin !== {origin}) return; \
         var call = function (name, args) {{ try {{ \
         var invoke = window.__TAURI__?.core?.invoke ?? window.__TAURI_INTERNALS__?.invoke; \
         if (typeof invoke !== \"function\") return; \
         var done = invoke(name, args); \
         if (done && typeof done.catch === \"function\") done.catch(function () {{}}); \
         }} catch (e) {{}} }}; \
         var bridge = Object.freeze({{ version: {version}, \
         notify: function (text) {{ call(\"notify\", {{ text: String(text).slice(0, {MAX_TEXT_CHARS}) }}); }}, \
         setBadge: function (count) {{ var n = Math.floor(Number(count)); \
         if (!(n >= 0)) n = 0; if (n > {MAX_BADGE}) n = {MAX_BADGE}; \
         call(\"set_badge\", {{ count: n }}); }} }}); \
         Object.defineProperty(window, \"paratrooperMac\", \
         {{ value: bridge, writable: false, configurable: false, enumerable: true }}); \
         }} catch (e) {{}} }})();"
    )
}

// Debug builds with the test token only: once the page has loaded, one `setBadge(0)`, so the
// IPC path shows in the shell log ("badge 0") before any page logic runs.
pub fn probe_script(origin: &Url) -> String {
    let origin = serde_json::to_string(&origin.origin().ascii_serialization()).unwrap_or_default();
    format!(
        "(function () {{ try {{ if (location.origin !== {origin}) return; \
         window.addEventListener(\"load\", function () {{ try {{ \
         window.paratrooperMac.setBadge(0); }} catch (e) {{}} }}); }} catch (e) {{}} }})();"
    )
}

// The banner's text: cut to 200 characters (characters, not bytes).
pub fn clip(text: &str) -> String {
    text.chars().take(MAX_TEXT_CHARS).collect()
}

// A banner is wanted unless the reader is already looking at the window: in front and visible.
pub fn wants_banner(focused: bool, visible: bool) -> bool {
    !(focused && visible)
}

// The Dock badge for a count: none at 0, the number up to 9999.
pub fn badge_value(count: u32) -> Option<i64> {
    match count {
        0 => None,
        n => Some(i64::from(n.min(MAX_BADGE))),
    }
}

// A banner "New message" with the text, unless the window is in front and visible.
#[tauri::command]
pub fn notify(app: AppHandle, window: WebviewWindow, text: String) {
    let focused = window.is_focused().unwrap_or(false);
    let visible = window.is_visible().unwrap_or(false);
    if !wants_banner(focused, visible) {
        shelllog::log("notify skipped");
        return;
    }
    let text = clip(&text);
    shelllog::log(&format!("notify chars={}", text.chars().count()));
    if let Err(why) = app.notification().builder().title(TITLE).body(text).show() {
        shelllog::log(&format!("notify failed: {why}"));
    }
}

// The Dock badge: the count above 0, cleared at 0.
#[tauri::command]
pub fn set_badge(window: WebviewWindow, count: u32) {
    let value = badge_value(count);
    shelllog::log(&format!("badge {}", count.min(MAX_BADGE)));
    let _ = window.set_badge_count(value);
}

// A click on a banner's body brings the window forward. The notification plugin reports it as the
// action "tap" (since 2.6.0) to a handler registered here.
pub fn on_banner_tap(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.notification().on_action(move |action| {
        if action.action_id() != "tap" {
            return;
        }
        shelllog::log("banner tap");
        let on_main = handle.clone();
        let _ = handle.run_on_main_thread(move || window::show(&on_main));
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rig() -> Url {
        Url::parse("http://127.0.0.1:5391/some/path?x=1").unwrap()
    }

    #[test]
    fn the_grant_covers_the_origin_and_everything_under_it() {
        assert_eq!(grant_pattern(&rig()), "http://127.0.0.1:5391/*");
        assert_eq!(
            grant_pattern(&Url::parse("https://my.example/").unwrap()),
            "https://my.example/*"
        );
    }

    #[test]
    fn the_script_quotes_and_escapes_the_origin_and_the_version() {
        let script = script(&rig(), "1\"; evil(); \"");
        assert!(script.contains("location.origin !== \"http://127.0.0.1:5391\""));
        assert!(script.contains("version: \"1\\\"; evil(); \\\"\""));
    }

    #[test]
    fn the_script_defines_one_frozen_object_with_three_names() {
        let script = script(&rig(), "0.1.0");
        assert!(script.contains("Object.freeze({ version:"));
        assert!(script.contains("notify: function"));
        assert!(script.contains("setBadge: function"));
        assert!(script.contains("writable: false, configurable: false"));
        assert!(script.contains("\"paratrooperMac\""));
        // nothing else is put on the page
        assert_eq!(script.matches("defineProperty").count(), 1);
        assert_eq!(script.matches("call(\"").count(), 2);
    }

    #[test]
    fn the_script_clamps_what_it_sends() {
        let script = script(&rig(), "0.1.0");
        assert!(script.contains("String(text).slice(0, 200)"));
        assert!(script.contains("Math.floor(Number(count))"));
        assert!(script.contains("if (!(n >= 0)) n = 0; if (n > 9999) n = 9999;"));
    }

    #[test]
    fn the_script_finds_invoke_at_call_time_and_swallows_failures() {
        let script = script(&rig(), "0.1.0");
        assert!(
            script.contains("window.__TAURI__?.core?.invoke ?? window.__TAURI_INTERNALS__?.invoke")
        );
        assert!(script.contains("catch (e) {}"));
        assert!(script.contains("done.catch"));
    }

    #[test]
    fn the_probe_is_limited_to_its_origin_and_sets_the_badge_to_zero() {
        let script = probe_script(&rig());
        assert!(script.contains("location.origin !== \"http://127.0.0.1:5391\""));
        assert!(script.contains("setBadge(0)"));
    }

    #[test]
    fn a_banner_text_is_cut_to_200_characters_not_bytes() {
        assert_eq!(clip("short"), "short");
        assert_eq!(clip(&"a".repeat(250)).chars().count(), 200);
        let long = "é".repeat(300);
        assert_eq!(clip(&long).chars().count(), 200);
    }

    #[test]
    fn a_banner_is_wanted_unless_the_window_is_in_front_and_visible() {
        assert!(!wants_banner(true, true));
        assert!(wants_banner(true, false));
        assert!(wants_banner(false, true));
        assert!(wants_banner(false, false));
    }

    #[test]
    fn the_badge_is_cleared_at_zero_and_capped_at_9999() {
        assert_eq!(badge_value(0), None);
        assert_eq!(badge_value(1), Some(1));
        assert_eq!(badge_value(9999), Some(9999));
        assert_eq!(badge_value(10_000), Some(9999));
        assert_eq!(badge_value(u32::MAX), Some(9999));
    }
}
