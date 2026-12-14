import { afterEach, describe, expect, it } from "vitest";

import { mountCaptureButton, readCaptureConfig } from "./capture";
import { cspDirectives } from "./csp";
import { DEFAULT_PUBLIC_CONFIG, readPublicConfig } from "./public-config";

const ON = {
  CAPTURE_URL: "https://capture.acme.example/",
  CAPTURE_SITE_KEY: "cap_pub_0123456789abcdef01234567",
  CAPTURE_SIGN_IN_URL: "https://capture.acme.example/oauth2/start?rd=/capture/signed-in",
};

describe("the bug button's settings", () => {
  it("is off without a server or a key", () => {
    expect(readCaptureConfig({})).toBeUndefined();
    expect(readCaptureConfig({ CAPTURE_URL: ON.CAPTURE_URL })).toBeUndefined();
    expect(readCaptureConfig({ CAPTURE_SITE_KEY: ON.CAPTURE_SITE_KEY })).toBeUndefined();
    expect(readCaptureConfig({ ...ON, CAPTURE_URL: "not a url" })).toBeUndefined();
  });

  it("reads the server as an origin, and only lengths for the place", () => {
    const config = readCaptureConfig({
      ...ON,
      CAPTURE_PLACE: '{"right": "84px", "bottom": "1px;color:red", "middle": "4px"}',
      CAPTURE_EXCLUDE_PATHS: " /admin* , /de/admin*,",
    });
    expect(config).toEqual({
      url: "https://capture.acme.example",
      siteKey: ON.CAPTURE_SITE_KEY,
      signIn: ON.CAPTURE_SIGN_IN_URL,
      place: { right: "84px" },
      excludePaths: ["/admin*", "/de/admin*"],
    });
    expect(readCaptureConfig({ ...ON, CAPTURE_PLACE: "{" })!.place).toEqual({});
  });

  it("lets the console reach the server, and nothing more, only when it is on", () => {
    const off = cspDirectives(DEFAULT_PUBLIC_CONFIG, "n")["connect-src"];
    const on = cspDirectives(readPublicConfig(ON), "n")["connect-src"];
    expect(off).not.toContain("https://capture.acme.example");
    expect(on).toContain("https://capture.acme.example");
    expect(cspDirectives(readPublicConfig(ON), "n")["script-src"]).toEqual(
      cspDirectives(DEFAULT_PUBLIC_CONFIG, "n")["script-src"],
    );
  });
});

describe("mounting the button", () => {
  afterEach(() => {
    document.head.innerHTML = "";
    document.body.innerHTML = "";
  });

  it("adds the widget once and the element with its settings, and takes it off", () => {
    const config = readCaptureConfig({ ...ON, CAPTURE_PLACE: '{"right": "84px"}' })!;
    const unmount = mountCaptureButton(config);
    mountCaptureButton(config)();
    expect(document.head.querySelectorAll("script")).toHaveLength(1);
    expect(document.head.querySelector("script")!.src).toBe(
      "https://capture.acme.example/capture/widget.js",
    );
    const element = document.body.querySelector("nexpatch-capture") as HTMLElement;
    expect(element.getAttribute("endpoint")).toBe("https://capture.acme.example");
    expect(element.getAttribute("site-key")).toBe(ON.CAPTURE_SITE_KEY);
    expect(element.getAttribute("sign-in")).toBe(ON.CAPTURE_SIGN_IN_URL);
    expect(element.style.getPropertyValue("--np-capture-right")).toBe("84px");
    unmount();
    expect(document.body.querySelector("nexpatch-capture")).toBeNull();
  });
});
