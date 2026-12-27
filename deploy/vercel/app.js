"use strict";
const $ = id => document.getElementById(id);
const histories = new Map(), drafts = new Map();
let repos = [], current, mode = "search", action, pending;
let hostedAskEnabled = false;
let askAvailability = "checking", modeChosen = false;
let hostedIndexEnabled = false;
let hasAuthSession = false;
let accessRequestsEnabled = false, accessBusy = false;
const key = () => current.id + ":" + mode;
const endpoint = () => "/repositories/" + current.id;

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

async function api(path, kind, body, id) {
  try {
    return await requestJSON(path, kind, pending.signal, body, id);
  } catch (error) {
    if (!pending.signal.aborted && (kind === "health" || kind === "list")) {
      $("status").textContent = "Check status";
      $("reload").classList.remove("online");
    }
    throw error;
  }
}

function notice(message = "", style = "") {
  $("notice").className = style;
  $("notice").replaceChildren(message);
  if (style === "error") {
    const retry = element("button", "Reload list");
    retry.onclick = () => run("Reloading…", () => load());
    $("notice").append(retry);
  }
  $("notice").hidden = !message;
}

async function run(message, work) {
  if (pending) return;
  pending = new AbortController();
  const controls = document.querySelectorAll("button:enabled:not(#theme-toggle),select:enabled,textarea:enabled,input:enabled");
  controls.forEach(el => el.disabled = true);
  notice(message, "busy");
  const stop = element("button", "Stop waiting");
  stop.onclick = () => pending.abort();
  $("notice").append(stop);
  $("cancel").disabled = false;
  $("cancel").textContent = "Stop waiting";
  try {
    const result = await work();
    notice(result);
  } catch (err) {
    notice(err.message, "error");
  } finally {
    pending = null;
    controls.forEach(el => el.disabled = false);
    $("ask").disabled = !hostedAskEnabled;
    for (const id of ["add", "refresh", "start"]) $(id).disabled = !hostedIndexEnabled;
    $("cancel").textContent = "Cancel";
  }
}

function sidebar(open) {
  $("sidebar").classList.toggle("open", open);
  $("menu").setAttribute("aria-expanded", String(open));
}

function selectRepo(repo) {
  current = repo;
  $("input").value = repo ? drafts.get(key()) || "" : "";
  sidebar(false);
  $("title").textContent = repo ? repo.url.split("/").slice(-2).join("/") : "Workspace";
  $("workspace").hidden = $("actions").hidden = !repo;
  $("welcome").hidden = !!repo;
  $("github").hidden = !repo?.url.startsWith("https://github.com/");
  if (!$("github").hidden) $("github").href = repo.url;
  for (const button of $("repos").children)
    button.setAttribute("aria-current", String(button.dataset.id === repo?.id));
  if (repo) render();
}

function forget(id) {
  for (const tab of ["ask","search"]) {
    histories.delete(id + ":" + tab);
    drafts.delete(id + ":" + tab);
  }
}

async function load(preferred = current?.id) {
  const all = [];
  const ids = new Set();
  try {
    await api("/health", "health");
    for (;;) {
      const page = await api("/repositories?limit=100&offset=" + all.length, "list");
      for (const repo of page) {
        if (ids.has(repo.id)) throw Error("Repository list changed. Reload the list.");
        ids.add(repo.id);
        all.push(repo);
      }
      if (page.length < 100) break;
    }
  } catch (err) {
    $("status").textContent = "Retry";
    $("reload").classList.remove("online");
    throw err;
  }
  for (const repo of repos) if (!ids.has(repo.id)) forget(repo.id);
  repos = all;
  $("status").textContent = "Connected";
  $("reload").classList.add("online");
  showRepos(preferred);
}

function showRepos(preferred) {
  $("count").textContent = repos.length;
  $("repos").replaceChildren();
  for (const repo of repos) {
    const button = element("button");
    button.dataset.id = repo.id;
    button.title = repo.url;
    button.append(element("span", repo.url.split("/").slice(-2).join("/")));
    button.onclick = () => { if (!pending) { notice(); selectRepo(repo); } };
    $("repos").append(button);
  }
  selectRepo(repos.find(r => r.id === preferred) || repos[0]);
}

function openDialog(type) {
  if (!hostedIndexEnabled || type === "delete") return;
  action = type;
  const add = type === "add", remove = type === "delete";
  const verb = add ? "Add repository" : remove ? "Remove index" : "Refresh index";
  $("dialogTitle").textContent = verb;
  $("description").textContent = add
    ? "Enter a public GitHub HTTPS URL. Indexing Python source may take several minutes."
    : (remove ? "Delete the local index for " : "Fetch the latest code and replace the index for ")
      + current.url + "? This clears its history in this tab. GitHub is unchanged.";
  $("urlLabel").hidden = $("url").disabled = !add;
  $("url").required = add;
  $("url").value = "";
  $("submit").textContent = add ? "Index repository" : verb;
  $("submit").classList.toggle("danger", remove);
  $("problem").hidden = true;
  $("dialog").showModal();
  $(add ? "url" : "cancel").focus();
}

// Hosted indexing returns a durable job immediately; a private worker processes it.
async function requestJob(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET", cache: "no-store", credentials: "same-origin",
    signal: AbortSignal.any([pending.signal, AbortSignal.timeout(20000)]),
    ...(body && {headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
  });
  const data = await response.json();
  if (!response.ok) throw Error(isText(data?.detail) ? data.detail : `Request failed (${response.status}).`);
  if (!isId(data?.id) || !["queued", "running", "succeeded", "failed"].includes(data?.status)) {
    throw Error("Invalid indexing job response.");
  }
  return data;
}

function indexProgress(job) {
  notice(job.status === "queued" ? "Indexing job queued..." : "Worker is indexing the public repository...", "busy");
  const stop = element("button", "Stop waiting");
  stop.onclick = () => pending.abort();
  $("notice").append(stop);
}

$("confirm").onsubmit = async event => {
  event.preventDefault();
  if (pending || !hostedIndexEnabled || action === "delete") return;
  const add = action === "add";
  const url = add ? $("url").value.trim() : current?.url;
  if (!url) return;
  $("problem").hidden = false;
  $("problem").textContent = "Submitting bounded indexing job...";
  await run("Submitting indexing job...", async () => {
    let job;
    try {
      job = await requestJob("/hosted-index/jobs", {repository_url: url, mode: add ? "add" : "refresh"});
    } catch (err) {
      $("problem").className = "error";
      $("problem").textContent = err.message;
      return;
    }
    $("dialog").close();
    const started = Date.now();
    let pollInterval = 3000;
    while (["queued", "running"].includes(job.status)) {
      indexProgress(job);
      if (pending.signal.aborted || Date.now() - started > 360000) {
        throw Error("Stopped waiting. The background job may still finish; reload the repository list later.");
      }
      await new Promise(resolve => setTimeout(resolve, pollInterval));
      pollInterval = Math.min(15000, Math.round(pollInterval * 1.6));
      if (pending.signal.aborted) throw Error("Stopped waiting. The job may still finish.");
      job = await requestJob("/hosted-index/jobs/" + job.id);
    }
    if (job.status === "failed") throw Error(job.error || "Indexing failed; the prior snapshot was retained.");
    if (!isId(job.repository_id) || !isCount(job.files_indexed) || !isCount(job.chunks_indexed)) {
      throw Error("Invalid completed indexing result. Reload the repository list.");
    }
    forget(job.repository_id);
    await load(job.repository_id);
    return `Indexed ${job.files_indexed} files and ${job.chunks_indexed} excerpts.`;
  });
};

// Only create text nodes for source and model output. Never inject HTML.
function highlight(source) {
  const pre = element("pre");
  const tokens = /#[^\n]*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\b(?:class|def|async|await|if|elif|else|for|in|while|try|except|finally|return|from|import|as|with|not|is|and|or|raise|yield|True|False|None|pass|break|continue)\b/g;
  let pos = 0;
  for (const match of source.matchAll(tokens)) {
    const word = match[0];
    const kind = word[0] === "#" ? "comment" : /^['"]/.test(word) ? "str" : "kw";
    pre.append(source.slice(pos, match.index), element("span", word, kind));
    pos = match.index + word.length;
  }
  pre.append(source.slice(pos));
  return pre;
}

function sourcePanel(hit, index) {
  const details = element("details");
  const title = "[" + (index + 1) + "] " + hit.file_path + ":" + hit.start_line + "–" + hit.end_line;
  const row = element("div", undefined, "row");
  row.append(element("code", [hit.parent_name,hit.name].filter(Boolean).join(".") || hit.chunk_type));
  if (hit.source_url?.startsWith("https://github.com/")) {
    const link = element("a", "View on GitHub ↗");
    link.href = hit.source_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    row.append(link);
  }
  details.append(element("summary", title), row);
  details.ontoggle = () => {
    if (!details.open) return;
    details.append(highlight(hit.content));
    details.ontoggle = null;
  };
  return details;
}

function entry({query, data, kind}) {
  const article = element("article");
  article.append(element("div", query, "question"));
  const ask = kind === "ask";
  const sources = ask ? data.sources : data;
  const panels = sources.map(sourcePanel);
  article.append(element("b", ask ? (panels.length ? "Code Atlas answer" : "No grounded answer") : "Search only: " + panels.length + " code results"));
  if (ask) {
    for (const line of data.text.split("\n")) {
      const p = element("p");
      for (const part of line.split(/((?<!\w)\[\d+\]|\x60[^\x60]+\x60|\*\*[^*]+\*\*)/g)) {
        const panel = /^\[\d+\]$/.test(part) && panels[Number(part.slice(1,-1))-1];
        if (panel) {
          const ref = element("button", part, "ref");
          ref.title = panel.firstChild.textContent;
          ref.onclick = () => {
            panel.open = true;
            panel.firstChild.focus();
            panel.scrollIntoView({block:"nearest"});
          };
          p.append(ref);
        } else if (part.startsWith("\x60")) p.append(element("code", part.slice(1,-1)));
        else if (part.startsWith("**")) p.append(element("strong", part.slice(2,-2)));
        else p.append(part);
      }
      article.append(p);
    }
  } else if (panels.length) panels[0].open = true;
  else article.append(element("p", "Try a different identifier or description."));
  article.append(...panels);
  return article;
}

function render() {
  const ask = mode === "ask";
  for (const tab of ["ask","search"]) $(tab).setAttribute("aria-pressed", String(tab === mode));
  const rows = histories.get(key())?.rows || [];
  $("intro").hidden = !!rows.length;
  $("clear").hidden = !rows.length;
  $("heading").textContent = ask ? "Ask about " + current.name : "Find code in " + current.name;
  const searchExplanation = {
    available: "Search retrieves matching code only. Switch to Ask Atlas for an explanation.",
    disabled: "Search only. Ask Atlas is not enabled for this account or deployment.",
    failed: "Search only. Ask Atlas availability could not be checked; reload to retry.",
    checking: "Search only while checking Ask Atlas availability."
  };
  $("subtitle").textContent = ask
    ? "Understand existing code and get cited implementation guidance."
    : searchExplanation[askAvailability];
  $("limit").closest("label").hidden = ask;
  $("input").placeholder = ask ? "Ask a question about this repository…" : "Search for a symbol or describe a behavior…";
  $("hint").textContent = ask
    ? "Groq receives your question, selected public source excerpts and up to two recent questions in this repository. Limit: 2/minute, 20/day."
    : "Search retrieves code excerpts, not an AI answer. Use Ask Atlas for a conversation when available.";
  $("suggestions").replaceChildren();
  const prompts = ask ? ["Tell me about this project", "Where does execution start?", "How would I implement a new feature here?"] : ["Entry point", "Error handling", "Configuration"];
  for (const prompt of prompts) {
    const button = element("button", prompt);
    button.onclick = () => {
      drafts.set(key(), prompt);
      $("input").value = prompt;
      $("input").focus();
    };
    $("suggestions").append(button);
  }
  $("history").replaceChildren(...rows.map(entry));
  if (rows.length) $("history").lastChild.scrollIntoView({block:"start"});
}

// Keep conversation hints bounded to successful Ask turns in this repository.
const utf8Bytes = value => new TextEncoder().encode(value).length;
function recentQuestions(rows, question) {
  let remaining = 1024 - utf8Bytes(question);
  const previous = [];
  for (const row of rows.slice(-2).reverse()) {
    const size = utf8Bytes(row.query);
    if (size <= 512 && size <= remaining) {
      previous.unshift(row.query);
      remaining -= size;
    }
  }
  return previous;
}

$("composer").onsubmit = async event => {
  event.preventDefault();
  const query = $("input").value.trim();
  if (!query || !current || pending) return;
  const ask = mode === "ask";
  if (ask && !hostedAskEnabled) {
    notice("Ask Atlas is unavailable. Reload to check availability; no query was sent.", "error");
    return;
  }
  if (ask && utf8Bytes(query) > 1024) {
    notice("Question exceeds the 1024-byte Ask limit. Try a shorter question.", "error");
    return;
  }
  const history = histories.get(key()) || {rows: []};
  histories.set(key(), history);
  const kind = mode, repositoryId = current.id, route = endpoint() + "/" + kind;
  const body = {top_k: ask ? 5 : Number($("limit").value), [ask ? "question" : "query"]: query};
  if (ask) {
    const previous = recentQuestions(history.rows, query);
    if (previous.length) body.history = previous;
  }
  await run(ask ? "Looking up sources and preparing an answer…" : "Searching the index…", async () => {
    const data = await api(route, kind, body, repositoryId);
    if (pending.signal.aborted || current?.id !== repositoryId || mode !== kind) {
      throw Error("Stopped waiting. No result was added to this conversation.");
    }
    const row = {query, data, kind};
    const article = entry(row);
    const rows = history.rows;
    rows.push(row);
    if (rows.length > 20) {
      rows.shift();
      $("history").firstChild.remove();
    }
    drafts.delete(key());
    $("input").value = "";
    $("intro").hidden = true;
    $("clear").hidden = false;
    $("history").append(article);
    article.scrollIntoView({block:"start"});
  });
  $("input").focus();
};
$("input").oninput = () => drafts.set(key(), $("input").value);
$("input").onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
};
function switchMode(tab, explicit = false) {
  if (tab === "ask" && !hostedAskEnabled) return;
  if (explicit) modeChosen = true;
  if (mode === tab) return;
  mode = tab;
  if (current) {
    $("input").value = drafts.get(key()) || "";
    render();
  }
}
for (const tab of ["ask","search"]) $(tab).onclick = () => {
  notice();
  switchMode(tab, true);
};
for (const type of ["add","refresh","delete"]) $(type).onclick = () => openDialog(type);
$("start").onclick = () => openDialog("add");
$("dialog").oncancel = event => {
  if (pending) { event.preventDefault(); pending.abort(); }
};
$("cancel").onclick = () => pending ? pending.abort() : $("dialog").close();
$("clear").onclick = () => { histories.delete(key()); render(); };
$("menu").onclick = () => sidebar(!$("sidebar").classList.contains("open"));
async function checkIdentity() {
  accessRequestsEnabled = false;
  $("manage-access").hidden = true;
  try {
    const response = await fetch("/auth/me", {cache: "no-store", credentials: "same-origin"});
    if (response.status === 401) {
      location.replace("/auth/sign-in");
      return;
    }
    if (!response.ok) return;
    const data = await response.json();
    hasAuthSession = data.session === true;
    $("logout").hidden = !hasAuthSession;
    $("apiDocs").hidden = data.role !== "admin";
    accessRequestsEnabled = hasAuthSession && data.role === "admin" &&
      data.access_requests_enabled === true;
    $("manage-access").hidden = !accessRequestsEnabled;
  } catch { /* Authentication is enforced server-side. */ }
}

const accessStates = new Set(["pending", "approved", "rejected", "revoked", "expired"]);
const validDecimal = value => typeof value === "string" &&
  /^[1-9][0-9]{0,18}$/.test(value) && BigInt(value) <= 9223372036854775807n;
const validAccessRecord = record => record && validDecimal(record.account_id) &&
  validDecimal(record.revision) &&
  typeof record.github_login === "string" &&
  /^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$/.test(record.github_login) &&
  accessStates.has(record.status) && typeof record.managed_by_config === "boolean";

function accessStatus(message, error = false) {
  $("access-status").textContent = message;
  $("access-status").classList.toggle("error", error);
}

function setAccessBusy(busy) {
  accessBusy = busy;
  $("access-refresh").disabled = busy;
  for (const button of $("access-list").querySelectorAll("button"))
    button.disabled = busy;
}

async function accessFetch(path, body) {
  const response = await fetch(path, {
    credentials: "same-origin", cache: "no-store",
    signal: AbortSignal.timeout(15000),
    ...(body && {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(body)})
  });
  if (response.status === 401) {
    location.replace("/auth/sign-in");
    throw Error("Sign-in required.");
  }
  if (response.status === 409) {
    const error = Error("Request changed. Refresh and review before deciding.");
    error.stale = true;
    throw error;
  }
  if (response.status === 429)
    throw Error("Viewer capacity reached. Revoke a viewer or try again later.");
  if (!response.ok) {
    if (response.status === 403 || response.status === 404) {
      accessRequestsEnabled = false;
      $("manage-access").hidden = true;
    }
    throw Error("Access requests are unavailable. Try again later.");
  }
  return response.json();
}

function renderAccessRequests(records) {
  $("access-list").replaceChildren();
  $("access-count").textContent = records.length + " request" + (records.length === 1 ? "" : "s");
  if (!records.length) {
    $("access-list").append(element("li", "No access requests."));
    return;
  }
  for (const record of records) {
    const row = element("li", undefined, "access-request");
    const heading = element("div", undefined, "access-request-heading");
    heading.append(
      element("strong", record.github_login),
      element("span", record.status, "access-request-badge")
    );
    const metadata = element("div",
      "GitHub account " + record.account_id +
        (record.managed_by_config ? " · Managed by configuration" : ""),
      "access-request-meta");
    row.append(heading, metadata);
    if (!record.managed_by_config) {
      const choices = record.status === "pending" ? ["approve","reject"] :
        record.status === "approved" ? ["revoke"] : [];
      const actions = element("div", undefined, "access-request-actions");
      for (const decision of choices) {
        const label = decision === "approve" ? "Approve viewer" :
          decision === "reject" ? "Reject request" : "Revoke access";
        const button = element("button", label, decision === "approve" ? "primary" : "danger");
        button.type = "button";
        button.dataset.accountId = record.account_id;
        button.dataset.decision = decision;
        button.setAttribute("aria-label", label + ": " + record.github_login);
        button.disabled = accessBusy;
        button.onclick = () => decideAccess(record, decision);
        actions.append(button);
      }
      row.append(actions);
    }
    $("access-list").append(row);
  }
}

async function fetchAccessRequests() {
  const result = await accessFetch("/auth/access-requests");
  if (!Array.isArray(result?.requests) || result.requests.length > 128 ||
      !result.requests.every(validAccessRecord) ||
      new Set(result.requests.map(record => record.account_id)).size !== result.requests.length)
    throw Error("Invalid access request response.");
  renderAccessRequests(result.requests);
}

async function loadAccessRequests() {
  if (accessBusy || !accessRequestsEnabled) return;
  setAccessBusy(true);
  accessStatus("Loading access requests...");
  try {
    await fetchAccessRequests();
    accessStatus("");
  } catch (err) { accessStatus(err.message, true); }
  finally { setAccessBusy(false); }
}

async function decideAccess(record, decision) {
  if (accessBusy || !accessRequestsEnabled) return;
  setAccessBusy(true);
  accessStatus("Updating access request...");
  try {
    const result = await accessFetch("/auth/access-requests/decision", {
      account_id:record.account_id, decision, expected_revision:record.revision
    });
    if (!validAccessRecord(result) || result.account_id !== record.account_id)
      throw Error("The request may have changed. Refresh before retrying.");
    // Refresh once as a consequence of this deliberate action; no polling.
    await fetchAccessRequests();
    accessStatus("Access request updated.");
  } catch (err) {
    if (err.stale) {
      try {
        await fetchAccessRequests();
        accessStatus("Request changed. List refreshed; review before deciding.", true);
      } catch { accessStatus(err.message, true); }
    } else accessStatus(err.message, true);
  } finally { setAccessBusy(false); }
}

$("manage-access").onclick = () => {
  if (!accessRequestsEnabled) return;
  $("access-dialog").showModal();
  loadAccessRequests();
};
$("access-refresh").onclick = loadAccessRequests;
$("access-close").onclick = () => $("access-dialog").close();

$("logout").onclick = async () => {
  try {
    const response = await fetch("/auth/logout", {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: {"Content-Type": "application/json"}, body: "{}"
    });
    if (response.status === 204 || response.status === 401) {
      location.replace("/auth/sign-in");
    } else notice("Sign out failed. Please retry.", "error");
  } catch { notice("Sign out failed. Please retry.", "error"); }
};

async function checkCapabilities() {
  hostedAskEnabled = false;
  hostedIndexEnabled = false;
  askAvailability = "failed";
  try {
    const response = await fetch("/capabilities", {cache: "no-store", credentials: "same-origin"});
    if (response.ok) {
      const data = await response.json();
      if (typeof data.ask_enabled !== "boolean" || typeof data.indexing_enabled !== "boolean") {
        throw Error("Invalid capabilities");
      }
      hostedAskEnabled = data.ask_enabled;
      hostedIndexEnabled = data.indexing_enabled;
      askAvailability = hostedAskEnabled ? "available" : "disabled";
    }
  } catch { /* A visible capability state explains the search-only fallback. */ }
  $("ask").title = hostedAskEnabled ? "Ask Atlas: 20 requests per UTC day"
    : askAvailability === "failed" ? "Availability check failed; reload to retry" : "Not available for this account or deployment";
  for (const id of ["add", "refresh", "start"]) $(id).hidden = !hostedIndexEnabled;
  if (hostedAskEnabled && !modeChosen) switchMode("ask");
  if (!hostedAskEnabled && mode === "ask") switchMode("search");
  if (current) render();
  if (askAvailability === "failed") return "Ask Atlas availability could not be checked. Search only; reload to retry.";
  if (askAvailability === "disabled") return "Ask Atlas is unavailable for this account or deployment. Search code remains available.";
}

async function refreshWorkspace() {
  await checkIdentity();
  await load();
  return checkCapabilities();
}
$("reload").onclick = () => run("Reloading...", refreshWorkspace);
run("Loading repositories...", refreshWorkspace);
