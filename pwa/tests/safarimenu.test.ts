// Pins for which Safari button the first iPhone step names (src/safarimenu.ts):
// the old "•••" before iOS 27, the Page Menu's bars from iOS 27, and both when
// the user agent does not say. A table of user agents, the way devicekind.test.ts
// pins the face.
import { describe, expect, it } from "vitest";
import { PAGE_MENU_SINCE, safariMenu } from "../src/safarimenu";

/** iPhone Safari, as WebKit's own examples write it: the OS part, then Safari's version. */
const safari = (os: string, version: string) =>
  `Mozilla/5.0 (iPhone; CPU iPhone OS ${os} like Mac OS X) AppleWebKit/605.1.15 ` +
  `(KHTML, like Gecko) Version/${version} Mobile/15E148 Safari/604.1`;

describe("Safari's own version decides when Safari gives it", () => {
  it("iOS 27 and later: the Page Menu's bars", () => {
    expect(PAGE_MENU_SINCE).toBe(27);
    // the OS part is frozen at 18_7, and Version/ is the real one
    expect(safariMenu(safari("18_7", "27.0"))).toBe("bars");
    expect(safariMenu(safari("18_7", "27.2"))).toBe("bars");
    expect(safariMenu(safari("18_7", "28.0"))).toBe("bars");
  });

  it("iOS 26: the •••, though its OS part reads like iOS 18", () => {
    // WebKit's own example of Safari 26.0, and the later freeze values
    expect(safariMenu(safari("18_6", "26.0"))).toBe("dots");
    expect(safariMenu(safari("18_6_2", "26.0"))).toBe("dots");
    expect(safariMenu(safari("18_7", "26.4"))).toBe("dots");
  });

  it("iOS 18 and older: the old button too", () => {
    // WebKit's own example of Safari 18.6, before the freeze
    expect(safariMenu(safari("18_6", "18.6"))).toBe("dots");
    expect(safariMenu(safari("17_5", "17.5"))).toBe("dots");
  });
});

describe("without Safari's version, only an OS part that cannot be frozen decides", () => {
  const webView = (os: string) =>
    `Mozilla/5.0 (iPhone; CPU iPhone OS ${os} like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148`;

  it("an app's web view on the frozen value shows both", () => {
    expect(safariMenu(webView("18_6"))).toBe("both");
    expect(safariMenu(webView("18_7"))).toBe("both");
    expect(
      safariMenu(
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) " +
          "Mobile/22G86 Instagram 380.0.0.0 (iPhone15,3; iOS 18_7; en_US; en; scale=3.00; 1290x2796; 123)",
      ),
    ).toBe("both");
  });

  it("one below the first frozen value is an older iPhone: the •••", () => {
    expect(safariMenu(webView("18_5"))).toBe("dots");
    expect(safariMenu(webView("17_4_1"))).toBe("dots");
  });

  it("one past every frozen value is real, and decides", () => {
    // Chrome for iOS has no Version/ token and has been seen sending the real OS
    const chrome = (os: string) =>
      `Mozilla/5.0 (iPhone; CPU iPhone OS ${os} like Mac OS X) AppleWebKit/605.1.15 ` +
      "(KHTML, like Gecko) CriOS/141.0.7390.41 Mobile/15E148 Safari/604.1";
    expect(safariMenu(chrome("26_0"))).toBe("dots");
    expect(safariMenu(chrome("27_1"))).toBe("bars");
    expect(safariMenu(chrome("18_7"))).toBe("both");
  });

  it("Chrome's or Firefox's own version is never read as Safari's", () => {
    const firefox =
      "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 " +
      "(KHTML, like Gecko) FxiOS/144.0 Version/27.0 Mobile/15E148 Safari/605.1.15";
    expect(safariMenu(firefox)).toBe("both");
  });

  it("an agent with no iOS version at all shows both", () => {
    expect(safariMenu("")).toBe("both");
    expect(safariMenu("Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 Mobile/15E148")).toBe("both");
  });
});
