/**
 * The NexPatch bug button (`<nexpatch-capture>`, NexPatch/capture) in the console.
 *
 * A patch our own image carries, not one for upstream (NexPatch/infra plan 022,
 * wave 2). The deployment turns it on with `CAPTURE_URL` and `CAPTURE_SITE_KEY`;
 * without both there is no button and the CSP stays as it was. The widget's
 * script comes from the capture server, which `'strict-dynamic'` admits because
 * the console's own (trusted) code adds it; its requests go to the same origin,
 * which `connect-src` then names.
 */

/** The sides the page may move the button to (the widget's `--np-capture-*`). */
const SIDES = ["top", "right", "bottom", "left"] as const;
type Side = (typeof SIDES)[number];

/** A CSS length or `auto`: nothing a style could be bent with. */
const LENGTH = /^(auto|0|\d{1,4}(\.\d+)?(px|rem|em|vh|vw|%))$/;

export interface CaptureConfig {
  /** The capture server's origin. */
  url: string;
  /** The site's public key. */
  siteKey: string;
  /** The sign-in the widget opens in a small window when it has no session yet. */
  signIn?: string;
  /** Where the button sits, when not in the widget's own corner. */
  place: Partial<Record<Side, string>>;
  /** Paths without the button; `/admin*` matches a prefix. */
  excludePaths: readonly string[];
}

function place(value: string | undefined): Partial<Record<Side, string>> {
  if (!value?.trim()) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    return {};
  }
  if (!parsed || typeof parsed !== "object") return {};
  const out: Partial<Record<Side, string>> = {};
  for (const side of SIDES) {
    const length = (parsed as Record<string, unknown>)[side];
    if (typeof length === "string" && LENGTH.test(length)) out[side] = length;
  }
  return out;
}

/**
 * Read the button's settings out of an environment, or `undefined` for none.
 *
 * `CAPTURE_URL`, `CAPTURE_SITE_KEY`, `CAPTURE_SIGN_IN_URL`, `CAPTURE_PLACE`
 * (JSON: `{"right": "84px"}`) and `CAPTURE_EXCLUDE_PATHS` (comma list). A URL
 * that does not parse turns the button off rather than the page.
 */
export function readCaptureConfig(
  env: Readonly<Record<string, string | undefined>>,
): CaptureConfig | undefined {
  const raw = env.CAPTURE_URL?.trim();
  const siteKey = env.CAPTURE_SITE_KEY?.trim();
  if (!raw || !siteKey) return undefined;
  let url: string;
  try {
    url = new URL(raw).origin;
  } catch {
    return undefined;
  }
  return {
    url,
    siteKey,
    signIn: env.CAPTURE_SIGN_IN_URL?.trim() || undefined,
    place: place(env.CAPTURE_PLACE),
    excludePaths: (env.CAPTURE_EXCLUDE_PATHS ?? "")
      .split(",")
      .map((path) => path.trim())
      .filter(Boolean),
  };
}

/** Put the button on the page; returns what takes it off again. */
export function mountCaptureButton(config: CaptureConfig, doc: Document = document): () => void {
  const element = doc.createElement("nexpatch-capture");
  element.setAttribute("endpoint", config.url);
  element.setAttribute("site-key", config.siteKey);
  if (config.signIn) element.setAttribute("sign-in", config.signIn);
  if (config.excludePaths.length)
    element.setAttribute("exclude-paths", config.excludePaths.join(","));
  for (const [side, length] of Object.entries(config.place)) {
    element.style.setProperty(`--np-capture-${side}`, length);
  }
  const src = `${config.url}/capture/widget.js`;
  let script = doc.querySelector<HTMLScriptElement>(`script[src="${src}"]`);
  if (!script) {
    script = doc.createElement("script");
    script.src = src;
    script.async = true;
    doc.head.append(script);
  }
  doc.body.append(element);
  return () => element.remove();
}
