// The AppKit calls Tauri does not expose, through the objc2 crates Tauri itself links. Two things
// need them. Tauri's default title bar style turns on FullSizeContentView (a workaround for the
// web inspector), which puts the page under the title bar: the window's inner height then equals
// its outer height and the top of the page, its own top bar, is hidden behind the title bar. The
// window keeps a standard title bar with the page below it, as in any browser, so that style bit
// is turned off after the window is built (window.rs). And since macOS 14 an app started by
// another process (a script, a login item) may not take the front itself, so a window shown by a
// second launch or a banner is ordered in front without activating any other app's rules.
// Every function here must run on the main thread; callers are already on it.
use std::ffi::c_void;

use objc2::MainThreadMarker;
use objc2_app_kit::{NSWindow, NSWindowStyleMask};

// `ns_window` is the raw pointer Tauri's `ns_window()` hands out; it is valid while the window
// lives, and every caller uses it at once.
unsafe fn window_ref<'a>(ns_window: *mut c_void) -> Option<&'a NSWindow> {
    unsafe { (ns_window as *const NSWindow).as_ref() }
}

// Turns FullSizeContentView on or off for the window.
pub fn set_full_size_content(ns_window: *mut c_void, on: bool) {
    if MainThreadMarker::new().is_none() {
        return;
    }
    let Some(window) = (unsafe { window_ref(ns_window) }) else {
        return;
    };
    let mut mask = window.styleMask();
    let full = NSWindowStyleMask::FullSizeContentView;
    if mask.contains(full) == on {
        return;
    }
    if on {
        mask.insert(full);
    } else {
        mask.remove(full);
    }
    window.setStyleMask(mask);
}

// The window in front of other apps' windows, without activating any app.
pub fn order_front_regardless(ns_window: *mut c_void) {
    if MainThreadMarker::new().is_none() {
        return;
    }
    if let Some(window) = unsafe { window_ref(ns_window) } {
        window.orderFrontRegardless();
    }
}
