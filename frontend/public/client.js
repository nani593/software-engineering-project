"use strict";

const deadlines = {read: 15000, search: 90000, ask: 240000, index: 900000};
const isText = value => typeof value === "string" && value.trim().length > 0;
const isId = value => typeof value === "string" &&
  /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value);
const isGitHub = value => isText(value) && value.startsWith("https://github.com/");
const isCount = value => Number.isSafeInteger(value) && value >= 0;

function validPayload(kind, data, id) {
  const validHits = hits => Array.isArray(hits) && hits.every(hit =>
    hit?.repository_id === id && isText(hit.file_path) && isText(hit.content) &&
    isCount(hit.start_line) && hit.start_line > 0 &&
    isCount(hit.end_line) && hit.end_line >= hit.start_line &&
    isText(hit.chunk_type) && [hit.parent_name, hit.name].every(v => v == null || isText(v)) &&
    (hit.source_url == null || isGitHub(hit.source_url))
  );
  switch (kind) {
    case "health": return data?.status === "ok";
    case "list": return Array.isArray(data) && data.length <= 100 &&
      data.every(r => isId(r?.id) && isText(r.name) && isText(r.url));
    case "index": return isId(data?.repository_id) && (!id || data.repository_id === id) &&
      isGitHub(data.repository_url) && isCount(data.files_indexed) && isCount(data.chunks_indexed);
    case "ask": return isText(data?.text) && validHits(data.sources);
    case "search": return validHits(data);
    default: return false;
  }
}

async function requestJSON(path, kind, signal, body, id) {
  const method = kind === "delete" ? "DELETE" : body ? "POST" : "GET";
  const timeout = AbortSignal.timeout(deadlines[kind] ?? deadlines.read);
  const combined = AbortSignal.any([signal, timeout]);
  let response, data;
  try {
    response = await fetch(path, {
      method, signal: combined, cache: "no-store",
      ...(body && {headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
    });
    if (response.status === 204 && kind === "delete") return;
    data = await response.json();
  } catch (error) {
    if (combined.aborted || !response || !(error instanceof SyntaxError)) {
      const reason = timeout.aborted ? "Request timed out." :
        signal.aborted ? "Stopped waiting." : "Connection lost.";
      throw Error(reason + (kind === "index" || kind === "delete"
        ? " The server may still finish. Reload the list before retrying." : " Try again."));
    }
  }
  if (!response.ok) {
    const detail = data?.detail;
    const message = Array.isArray(detail) ? detail[0]?.msg : detail;
    throw Error(isText(message) ? message : "Request failed (" + response.status + ").");
  }
  if (!validPayload(kind, data, id)) throw Error("Invalid response from the server. Reload and try again.");
  return data;
}


// Cosmetic, browser-local preference; no account or request data is involved.
(() => {
  const key = "atlas.theme";
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const readPreference = () => {
    try {
      const saved = localStorage.getItem(key);
      return saved === "light" || saved === "dark" ? saved : null;
    } catch { return null; }
  };
  let preference = readPreference();
  const current = () => preference ?? (media.matches ? "dark" : "light");
  const apply = () => {
    const theme = current();
    document.documentElement.dataset.theme = theme;
    document.getElementById("theme-toggle")?.setAttribute(
      "aria-pressed", String(theme === "dark")
    );
  };
  apply(); // Set the page theme before body rendering.
  const bind = () => {
    const toggle = document.getElementById("theme-toggle");
    if (!toggle) return;
    apply();
    toggle.addEventListener("click", () => {
      preference = current() === "dark" ? "light" : "dark";
      try { localStorage.setItem(key, preference); } catch {
        // Private/blocked storage still permits toggling on this page.
      }
      apply();
    });
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind, {once: true});
  } else bind();
  media.addEventListener("change", () => {
    if (preference === null) apply();
  });
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) {
      preference = readPreference();
      apply();
    }
  });
})();
