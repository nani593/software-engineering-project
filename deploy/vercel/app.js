"use strict";
const $ = id => document.getElementById(id);
const histories = new Map(), drafts = new Map();
let repos = [], current, mode = "search", action, pending;
let hostedAskEnabled = false;
let hostedIndexEnabled = false;
let hasAuthSession = false;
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
    if (!pending.signal.aborted) {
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
  const controls = document.querySelectorAll("button:enabled,select:enabled,textarea:enabled,input:enabled");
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

function entry({query, data}) {
  const article = element("article");
  article.append(element("div", query, "question"));
  const ask = mode === "ask";
  const sources = ask ? data.sources : data;
  const panels = sources.map(sourcePanel);
  article.append(element("b", ask ? "Code Atlas" : panels.length + " code results"));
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
  $("subtitle").textContent = ask ? "Get answers grounded in the code, with sources you can inspect." : "Search by meaning, function name, or file path.";
  $("input").placeholder = ask ? "Ask a question about this repository…" : "Search for a symbol or describe a behavior…";
  $("hint").textContent = ask ? "Groq receives your question and public source excerpts. Preview limit: 2/minute, 20/day." : "Hosted read-only hybrid search · Enter to search · Shift + Enter for a new line";
  $("suggestions").replaceChildren();
  const prompts = ask ? ["Where does execution start?", "How are errors handled?", "How is configuration loaded?"] : ["Entry point", "Error handling", "Configuration"];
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

$("composer").onsubmit = async event => {
  event.preventDefault();
  const query = $("input").value.trim();
  if (!query || !current || pending) return;
  const ask = mode === "ask";
  const history = histories.get(key()) || {rows: []};
  histories.set(key(), history);
  const body = {top_k: ask ? Math.min(5, Number($("limit").value)) : Number($("limit").value), [ask ? "question" : "query"]: query};
  await run(ask ? "Looking up sources and preparing an answer…" : "Searching the index…", async () => {
    const data = await api(endpoint() + "/" + mode, mode, body, current.id);
    const row = {query, data};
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
for (const tab of ["ask","search"]) $(tab).onclick = () => {
  if (mode === tab || (tab === "ask" && !hostedAskEnabled)) return;
  mode = tab;
  $("input").value = drafts.get(key()) || "";
  notice();
  render();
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
  } catch { /* Authentication is enforced server-side. */ }
}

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
  try {
    const response = await fetch("/capabilities", {cache: "no-store", credentials: "same-origin"});
    if (response.ok) {
      const data = await response.json();
      hostedAskEnabled = data.ask_enabled === true;
      hostedIndexEnabled = data.indexing_enabled === true;
    }
  } catch { /* Search remains available if feature discovery fails. */ }
  $("ask").title = hostedAskEnabled ? "20 requests per UTC day" : "Not enabled";
  for (const id of ["add", "refresh", "start"]) $(id).hidden = !hostedIndexEnabled;
  if (!hostedAskEnabled && mode === "ask") {
    mode = "search";
    if (current) render();
  }
}
$("reload").onclick = () => run("Reloading...", async () => { await checkIdentity(); await load(); await checkCapabilities(); });
run("Loading repositories...", async () => { await checkIdentity(); await load(); await checkCapabilities(); });
