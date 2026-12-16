// The shell's own trail: one timestamped line per event, appended to shell.log in the app's log
// folder (~/Library/Logs/com.theonetrueakash.paratrooper/). Tauri has no WebDriver on macOS, so
// this file is how a script (the smoke check, the start check) and the owner see that the
// shell did what it should: the page loaded, the window was shown, focus moved, a link went to
// the browser. It records facts, never content: a notification's character count and never its
// text, a link's host and never its address. A logging failure is swallowed, since the app must
// never stop for the sake of its own diary.
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use tauri::{AppHandle, Manager};

const FILE_NAME: &str = "shell.log";
// past this the old log is moved aside once at start-up, so the file never grows without end
const ROTATE_AT: u64 = 512 * 1024;

static FILE: Mutex<Option<PathBuf>> = Mutex::new(None);

// Starts the log: makes the folder, moves a long old log aside, remembers where to write, and
// writes the first line.
pub fn start(app: &AppHandle) {
    let Ok(dir) = app.path().app_log_dir() else {
        return;
    };
    let _ = fs::create_dir_all(&dir);
    let file = dir.join(FILE_NAME);
    if fs::metadata(&file)
        .map(|m| m.len() > ROTATE_AT)
        .unwrap_or(false)
    {
        let _ = fs::rename(&file, dir.join(format!("{FILE_NAME}.1")));
    }
    *FILE.lock().unwrap_or_else(|e| e.into_inner()) = Some(file);
    log(&format!("start version={}", app.package_info().version));
}

// Appends one event. Safe to call from any thread, and before `start` (then it does nothing).
pub fn log(event: &str) {
    let Some(path) = FILE.lock().unwrap_or_else(|e| e.into_inner()).clone() else {
        return;
    };
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let line = line(now.as_secs(), now.subsec_millis(), event);
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) {
        let _ = file.write_all(line.as_bytes());
    }
}

// One log line: a UTC time down to the millisecond, then the event, then a newline. Newlines
// inside the event are flattened, so one event is always one line.
pub fn line(secs: u64, millis: u32, event: &str) -> String {
    let event = event.replace(['\n', '\r'], " ");
    format!("{} {event}\n", timestamp(secs, millis))
}

// Seconds since the Unix epoch as `YYYY-MM-DDTHH:MM:SS.mmmZ` (days to a calendar date by
// Howard Hinnant's civil-from-days, so no date crate is needed for one line format).
pub fn timestamp(secs: u64, millis: u32) -> String {
    let (days, rest) = (secs / 86_400, secs % 86_400);
    let z = days as i64 + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{millis:03}Z",
        rest / 3_600,
        rest % 3_600 / 60,
        rest % 60
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_epoch_is_midnight_on_the_first_of_january_1970() {
        assert_eq!(timestamp(0, 0), "1970-01-01T00:00:00.000Z");
    }

    #[test]
    fn a_known_moment_formats_with_its_milliseconds() {
        // 2026-12-15 18:50:07 UTC
        assert_eq!(timestamp(1_797_360_607, 42), "2026-12-15T18:50:07.042Z");
    }

    #[test]
    fn a_leap_day_is_a_real_day() {
        // 2024-02-29 12:00:00 UTC
        assert_eq!(timestamp(1_709_208_000, 0), "2024-02-29T12:00:00.000Z");
    }

    #[test]
    fn one_event_is_one_line() {
        let text = line(0, 5, "page loaded\nhttps://x.example");
        assert_eq!(
            text,
            "1970-01-01T00:00:00.005Z page loaded https://x.example\n"
        );
        assert_eq!(text.matches('\n').count(), 1);
    }
}
