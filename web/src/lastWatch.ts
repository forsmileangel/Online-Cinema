import { storageKey } from "./appConfig";

/** The video page this tab was last on, so any other page can offer the way back to it. */
const KEY = storageKey("lastWatch");

export function rememberWatch(path: string) {
  try {
    sessionStorage.setItem(KEY, path);
  } catch {
    // Storage may be unavailable (private mode): the shortcut is then simply not offered.
  }
}

export function lastWatch(): string {
  try {
    const path = sessionStorage.getItem(KEY) || "";
    // Only a path inside this site, and only a video page.
    return /^\/(tv\/)?watch\/[^/]/.test(path) ? path : "";
  } catch {
    return "";
  }
}
