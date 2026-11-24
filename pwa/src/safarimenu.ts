// Which Safari button the first iPhone install step names, read off the user
// agent in one pure function.
//
// Up to iOS 26, Safari's compact bar keeps Share behind the "•••" button in its
// own circle at the right of the address bar. iOS 27 took that button away:
// Share now sits behind the Page Menu button, three left-aligned bars (the last
// one shorter) at the left end inside the address bar (Apple's iPhone User
// Guide for iOS 27, "Browse the web using Safari on iPhone" and "Bookmark a
// website", which draw the button that way).
//
// How the version is read. Since Safari 26, iOS Safari no longer puts the real
// iOS version in its user agent: the "iPhone OS" part is frozen ("18_6" in
// 26.0, then "18_6_2", now "18_7"), while "Version/26.0" still names Safari's
// own version, and on an iPhone Safari's version is the iOS version (WebKit blog,
// "WebKit Features in Safari 26.0", section "Update to UA String"; WebKit bugs
// 298260 and 298473). So:
//   1. Safari with a Version/ token: that number decides;
//   2. anything else (an app's own web view, Chrome or Firefox for iOS) has no
//      Version/, so the "OS" part decides only where it cannot be the frozen
//      one: below 18.6 is an older iOS, and 19 or above is a real, unfrozen
//      version;
//   3. otherwise the agent does not say, and the step shows both buttons.
// Pure, so a table of user agents pins it (tests/safarimenu.test.ts).

/** "dots" is the old "•••", "bars" the iOS 27 Page Menu, "both" when unknown. */
export type SafariMenu = "dots" | "bars" | "both";

/** The first iOS (and so the first iPhone Safari) with the Page Menu button. */
export const PAGE_MENU_SINCE = 27;

export function safariMenu(ua: string): SafariMenu {
  const safari = /Safari\//.test(ua) && !/CriOS|FxiOS|EdgiOS/.test(ua);
  const version = safari ? /\bVersion\/(\d+)/.exec(ua) : null;
  if (version) return Number(version[1]) >= PAGE_MENU_SINCE ? "bars" : "dots";
  const os = /\bOS (\d+)_(\d+)/.exec(ua);
  if (!os) return "both";
  const major = Number(os[1]);
  const minor = Number(os[2]);
  // past every frozen value, so the phone's real version
  if (major >= 19) return major >= PAGE_MENU_SINCE ? "bars" : "dots";
  // below the first frozen value, so iOS 18.5 or older
  if (major < 18 || (major === 18 && minor < 6)) return "dots";
  // 18_6, 18_6_2 or 18_7: iOS 18.6, 18.7 or any version since 26, so it does
  // not say
  return "both";
}
