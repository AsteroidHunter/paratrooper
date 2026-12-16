// The owner's address: what the first-launch page may type, how it is cleaned and checked, and
// where the answer is kept. The shell never takes the page's word for anything: `normalise`
// runs again inside `open_address`, so a page that lies about its origin gets nothing. The rules
// are strict on purpose: only the origin survives (a path or query would be a second thing to
// distrust), user names and passwords are refused (they would sit in the saved file and in logs),
// and plain http is only for this Mac, because the password and every message would cross a
// plain connection in the clear. `check` asks the one public thing a Paratrooper says about
// itself, /api/health, so a typo is caught before the sign-in card.
use std::fs;
use std::path::Path;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, Url};

use crate::{bridge, shelllog, window};

const FILE_NAME: &str = "address.json";
const CHECK_TIMEOUT: Duration = Duration::from_secs(10);

#[derive(Debug, PartialEq, Eq)]
pub enum AddressError {
    // not something that can be an address at all
    Invalid,
    // plain http to somewhere that is not this Mac
    NeedsHttps,
    // nothing (or a failing server) answered at this host
    Unreachable(String),
    // something answered, but not the way a Paratrooper does
    NotParatrooper(String),
}

impl std::fmt::Display for AddressError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            AddressError::Invalid => write!(f, "That does not look like an address."),
            AddressError::NeedsHttps => write!(
                f,
                "Use an https address. Plain http only works for this Mac (localhost)."
            ),
            AddressError::Unreachable(host) => write!(
                f,
                "Could not reach {host}. Check the address and your connection."
            ),
            AddressError::NotParatrooper(host) => {
                write!(f, "{host} answered, but it is not a Paratrooper.")
            }
        }
    }
}

// The host as the owner reads it in a sentence: the name, and the port when there is one.
pub fn label(origin: &Url) -> String {
    match (origin.host_str(), origin.port()) {
        (Some(host), Some(port)) => format!("{host}:{port}"),
        (Some(host), None) => host.to_string(),
        _ => origin.as_str().to_string(),
    }
}

// Whatever was typed, as an origin (scheme, host, port) or a refusal.
pub fn normalise(input: &str) -> Result<Url, AddressError> {
    let typed = input.trim();
    if typed.is_empty() {
        return Err(AddressError::Invalid);
    }
    // A scheme is only recognised when written with "//": "localhost:5391" is a host and a port,
    // not a scheme called localhost.
    let text = if typed.contains("://") {
        typed.to_string()
    } else {
        format!("https://{typed}")
    };
    let url = Url::parse(&text).map_err(|_| AddressError::Invalid)?;
    if url.scheme() != "http" && url.scheme() != "https" {
        return Err(AddressError::Invalid);
    }
    let host = url
        .host_str()
        .filter(|h| !h.is_empty())
        .ok_or(AddressError::Invalid)?;
    if !url.username().is_empty() || url.password().is_some() {
        return Err(AddressError::Invalid);
    }
    if url.scheme() == "http" && host != "localhost" && host != "127.0.0.1" {
        return Err(AddressError::NeedsHttps);
    }
    Url::parse(&url.origin().ascii_serialization()).map_err(|_| AddressError::Invalid)
}

// The shape of /api/health's answer (app.py): `ok` true, and `version` and `profile` strings.
pub fn is_paratrooper(body: &serde_json::Value) -> bool {
    body.get("ok") == Some(&serde_json::Value::Bool(true))
        && body.get("version").is_some_and(|v| v.is_string())
        && body.get("profile").is_some_and(|v| v.is_string())
}

// reqwest is built without a crypto provider of its own (the updater's way, so one TLS stack is
// built); one is installed before the first client exists. Idempotent. The ring provider is
// deprecated for lacking post-quantum key exchange; it is still the one the updater installs, and
// this connection only asks one public question, so the two stay on the same provider.
#[allow(deprecated)]
fn ensure_tls_provider() {
    if rustls::crypto::CryptoProvider::get_default().is_none() {
        let _ = rustls::crypto::ring::default_provider().install_default();
    }
}

// Asks `<origin>/api/health`: ten seconds, no redirects (a redirect is somebody else answering),
// and only a 200 with the right shape passes. A server that fails (5xx) counts as unreachable,
// because a Paratrooper that is down or waking up is the owner's to wait out, not a wrong
// address; every other answer that is not a Paratrooper's says so.
pub async fn check(origin: &Url) -> Result<(), AddressError> {
    ensure_tls_provider();
    let host = label(origin);
    let client = reqwest::Client::builder()
        .timeout(CHECK_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none())
        .user_agent(concat!("Paratrooper-Mac/", env!("CARGO_PKG_VERSION")))
        .build()
        .map_err(|_| AddressError::Unreachable(host.clone()))?;
    let url = origin
        .join("api/health")
        .map_err(|_| AddressError::Invalid)?;
    let response = client
        .get(url)
        .send()
        .await
        .map_err(|_| AddressError::Unreachable(host.clone()))?;
    let status = response.status();
    if status.is_server_error() {
        return Err(AddressError::Unreachable(host));
    }
    if status != reqwest::StatusCode::OK {
        return Err(AddressError::NotParatrooper(host));
    }
    match response.json::<serde_json::Value>().await {
        Ok(body) if is_paratrooper(&body) => Ok(()),
        _ => Err(AddressError::NotParatrooper(host)),
    }
}

#[derive(Serialize, Deserialize)]
struct Saved {
    origin: String,
}

// The saved address, or None when there is none or the file is not what `save` writes. The saved
// text goes through `normalise` again, so a hand-edited file is no more trusted than the page.
pub fn load(dir: &Path) -> Option<Url> {
    let text = fs::read_to_string(dir.join(FILE_NAME)).ok()?;
    let saved: Saved = serde_json::from_str(&text).ok()?;
    normalise(&saved.origin).ok()
}

// Writes address.json by way of a temporary file and a rename, so a crash never leaves half a
// file where the address was.
pub fn save(dir: &Path, origin: &Url) -> std::io::Result<()> {
    fs::create_dir_all(dir)?;
    let saved = Saved {
        origin: origin.origin().ascii_serialization(),
    };
    let text = serde_json::to_string(&saved).map_err(std::io::Error::other)?;
    let temporary = dir.join(format!("{FILE_NAME}.tmp"));
    fs::write(&temporary, text)?;
    fs::rename(&temporary, dir.join(FILE_NAME))
}

// The first-launch page's first question: is this an address of a Paratrooper? The answer is the
// cleaned origin, which the page hands back to `open_address`.
#[tauri::command]
pub async fn check_address(address: String) -> Result<String, String> {
    let origin = normalise(&address).map_err(|e| e.to_string())?;
    check(&origin).await.map_err(|e| e.to_string())?;
    Ok(origin.origin().ascii_serialization())
}

// The second: use it. Normalises again (the page is not trusted), saves it, makes it the one
// origin the window may show, and then rebuilds "main" on it. The rebuild is queued for the main
// thread and happens after this command has answered, because the window that asked is the one
// being replaced.
#[tauri::command]
pub async fn open_address(app: AppHandle, origin: String) -> Result<(), String> {
    let origin = normalise(&origin).map_err(|e| e.to_string())?;
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    save(&dir, &origin).map_err(|_| "Could not save the address.".to_string())?;
    window::allow(&app, Some(origin.clone()));
    bridge::grant(&app, &origin);
    shelllog::log(&format!("address saved {}", label(&origin)));
    let handle = app.clone();
    app.run_on_main_thread(move || {
        window::rebuild(&handle, window::Start::Page(origin));
    })
    .map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    fn origin(input: &str) -> String {
        normalise(input).unwrap().as_str().to_string()
    }

    #[test]
    fn a_bare_host_gets_https() {
        assert_eq!(origin("my.onrender.com"), "https://my.onrender.com/");
    }

    #[test]
    fn spaces_around_it_are_trimmed_and_the_host_is_lowercased() {
        assert_eq!(origin("  My.OnRender.COM \n"), "https://my.onrender.com/");
    }

    #[test]
    fn only_the_origin_is_kept() {
        assert_eq!(
            origin("https://x.example/path/a?b=c#d"),
            "https://x.example/"
        );
    }

    #[test]
    fn plain_http_is_refused_for_a_real_address() {
        assert_eq!(normalise("http://x.example"), Err(AddressError::NeedsHttps));
    }

    #[test]
    fn plain_http_is_kept_for_this_mac_with_its_port() {
        assert_eq!(origin("http://localhost:5391"), "http://localhost:5391/");
        assert_eq!(origin("http://127.0.0.1:5391/x"), "http://127.0.0.1:5391/");
    }

    #[test]
    fn a_host_and_port_without_a_scheme_is_a_host_and_port() {
        assert_eq!(origin("localhost:5391"), "https://localhost:5391/");
    }

    #[test]
    fn a_user_name_or_password_is_refused() {
        assert_eq!(
            normalise("https://me@x.example"),
            Err(AddressError::Invalid)
        );
        assert_eq!(
            normalise("https://me:pw@x.example"),
            Err(AddressError::Invalid)
        );
    }

    #[test]
    fn nothing_and_other_schemes_are_refused() {
        assert_eq!(normalise(""), Err(AddressError::Invalid));
        assert_eq!(normalise("   "), Err(AddressError::Invalid));
        assert_eq!(normalise("ftp://x.example"), Err(AddressError::Invalid));
        assert_eq!(normalise("javascript:alert(1)"), Err(AddressError::Invalid));
        assert_eq!(normalise("file:///etc/hosts"), Err(AddressError::Invalid));
        assert_eq!(normalise("https://"), Err(AddressError::Invalid));
    }

    #[test]
    fn the_refusals_read_as_the_plan_says() {
        assert_eq!(
            AddressError::Invalid.to_string(),
            "That does not look like an address."
        );
        assert_eq!(
            AddressError::NeedsHttps.to_string(),
            "Use an https address. Plain http only works for this Mac (localhost)."
        );
        assert_eq!(
            AddressError::Unreachable("a.example".into()).to_string(),
            "Could not reach a.example. Check the address and your connection."
        );
        assert_eq!(
            AddressError::NotParatrooper("a.example".into()).to_string(),
            "a.example answered, but it is not a Paratrooper."
        );
    }

    #[test]
    fn the_health_shape_needs_ok_true_and_two_strings() {
        let good = serde_json::json!({"ok": true, "version": "0.3.171", "profile": "x"});
        assert!(is_paratrooper(&good));
        assert!(!is_paratrooper(
            &serde_json::json!({"ok": false, "version": "1", "profile": "x"})
        ));
        assert!(!is_paratrooper(
            &serde_json::json!({"ok": true, "version": 1, "profile": "x"})
        ));
        assert!(!is_paratrooper(
            &serde_json::json!({"ok": true, "version": "1"})
        ));
        assert!(!is_paratrooper(&serde_json::json!("ok")));
    }

    // One answer from a local listener, then it is gone: returns the origin to ask.
    fn serve_once(reply: &'static str) -> Url {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buffer = [0u8; 2048];
                let _ = stream.read(&mut buffer);
                let _ = stream.write_all(reply.as_bytes());
            }
        });
        Url::parse(&format!("http://127.0.0.1:{port}/")).unwrap()
    }

    fn json_reply(status: &str, body: &str) -> String {
        format!(
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
    }

    fn run(reply: String) -> Result<(), AddressError> {
        let reply: &'static str = Box::leak(reply.into_boxed_str());
        let origin = serve_once(reply);
        tauri::async_runtime::block_on(check(&origin))
    }

    #[test]
    fn a_good_health_answer_passes() {
        let body = r#"{"ok": true, "version": "0.3.171", "profile": "prod"}"#;
        assert_eq!(run(json_reply("200 OK", body)), Ok(()));
    }

    #[test]
    fn a_wrong_shape_is_not_a_paratrooper() {
        let result = run(json_reply("200 OK", r#"{"ok": true}"#));
        assert!(matches!(result, Err(AddressError::NotParatrooper(_))));
    }

    #[test]
    fn a_server_error_counts_as_unreachable() {
        let result = run(json_reply("500 Internal Server Error", "{}"));
        assert!(matches!(result, Err(AddressError::Unreachable(_))));
    }

    #[test]
    fn a_redirect_is_not_followed() {
        let reply = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
        let result = run(reply.to_string());
        assert!(matches!(result, Err(AddressError::NotParatrooper(_))));
    }

    #[test]
    fn an_answer_that_is_not_json_is_not_a_paratrooper() {
        let reply = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 6\r\nConnection: close\r\n\r\n<html>";
        let result = run(reply.to_string());
        assert!(matches!(result, Err(AddressError::NotParatrooper(_))));
    }

    #[test]
    fn nobody_listening_is_unreachable() {
        let port = {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            listener.local_addr().unwrap().port()
        };
        let origin = Url::parse(&format!("http://127.0.0.1:{port}/")).unwrap();
        let result = tauri::async_runtime::block_on(check(&origin));
        assert!(matches!(result, Err(AddressError::Unreachable(_))));
    }

    fn scratch(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "paratrooper-mac-test-{name}-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        dir
    }

    #[test]
    fn a_saved_address_loads_back() {
        let dir = scratch("roundtrip");
        let saved = Url::parse("https://my.example/").unwrap();
        save(&dir, &saved).unwrap();
        assert_eq!(load(&dir), Some(saved));
        assert!(!dir.join("address.json.tmp").exists());
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn no_file_and_a_bad_file_both_load_as_none() {
        let dir = scratch("bad");
        assert_eq!(load(&dir), None);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("address.json"), "not json").unwrap();
        assert_eq!(load(&dir), None);
        fs::write(
            dir.join("address.json"),
            r#"{"origin": "http://x.example"}"#,
        )
        .unwrap();
        assert_eq!(load(&dir), None);
        fs::remove_dir_all(&dir).unwrap();
    }
}
