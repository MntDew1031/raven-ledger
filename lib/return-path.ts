const APP_ORIGIN = "https://raven.invalid";

function parseReturnPath(value: unknown): string | null {
  if (typeof value !== "string" || !value.startsWith("/") || value.startsWith("//")) {
    return null;
  }
  // Browsers treat backslashes as authority separators and strip some control
  // characters while parsing. Reject them before parsing, including escapes.
  const unsafe = /[\\\u0000-\u001f\u007f-\u009f]/;
  try {
    if (unsafe.test(value) || unsafe.test(decodeURIComponent(value))) return null;
    const parsed = new URL(value, APP_ORIGIN);
    if (parsed.origin !== APP_ORIGIN) return null;
    // Dot-segment normalization can turn /safe/..//host into //host. Returning
    // that pathname to location.replace would reinterpret it as an authority.
    if (parsed.pathname.startsWith("//") || decodeURIComponent(parsed.pathname).startsWith("//")) {
      return null;
    }
    return parsed.pathname + parsed.search + parsed.hash;
  } catch {
    return null;
  }
}

/** Only root-relative, same-origin destinations; the fallback is checked too. */
export function safeReturnPath(value: unknown, fallback: unknown = "/"): string {
  return parseReturnPath(value) ?? parseReturnPath(fallback) ?? "/";
}
