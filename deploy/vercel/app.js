"use strict";
const $ = id => document.getElementById(id);
const histories = new Map(), drafts = new Map();
let repos = [], current, mode = "search", action, pending;
let hostedAskEnabled = false;
const key = () => current.id + ":" + mode;
const endpoint = () => "/repositories/" + current.id;

function browserUserId() {
  const storageKey = "atlas.traceUserId";
  const fresh = crypto.randomUUID?.();
  try {
    const saved = localStorage.getItem(storageKey);
    if (/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(saved)) {
      return saved;
    }
    if (fresh) localStorage.setItem(storageKey, fresh);
  } catch {
    // Storage may be blocked. Keep the ID for this page only.
  }
  return fresh;
}

let traceUserId;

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
    retry.onclick = () => run("Reloadingâ€¦", () => load());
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

$("confirm").onsubmit = async event => {
  event.preventDefault();
  if (pending) return;
  const add = action === "add", remove = action === "delete";
  const url = $("url").value.trim();
  const id = current?.id;
  const path = add ? "/repositories" : endpoint() + (remove ? "" : "/refresh");
  const message = remove ? "Removing indexâ€¦" : "Indexing Python filesâ€¦ This can take several minutes.";
  $("problem").hidden = false;
  $("problem").className = "busy";
  $("problem").textContent = message;
  await run(message, async () => {
    let result;
    try {
      result = await api(path, remove ? "delete" : "index",
        add ? {repository_url: url} : {}, add ? undefined : id);
    } catch (err) {
      $("problem").className = "error";
      $("problem").textContent = err.message;
      return;
    }
    $("dialog").close();
    if (add) {
      const {repository_id, repository_url} = result;
      repos.push({id: repository_id, url: repository_url, name: repository_url.split("/").pop()});
    } else {
      forget(id);
      if (remove) repos = repos.filter(repo => repo.id !== id);
    }
    // Keep the confirmed change visible even if the follow-up read fails.
    try {
      await load(result?.repository_id);
    } catch (err) {
      showRepos(result?.repository_id);
      throw Error("Update saved. Could not synchronize the repository list. " + err.message);
    }
    if (remove) return "Index removed.";
    const files = result.files_indexed, chunks = result.chunks_indexed;
    return "Indexed " + files + (files === 1 ? " file" : " files")
      + " Â· " + chunks + (chunks === 1 ? " excerpt" : " excerpts");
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
  const title = "[" + (index + 1) + "] " + hit.file_path + ":" + hit.start_line + "â€“" + hit.end_line;
  const row = element("div", undefined, "row");
  row.append(element("code", [hit.parent_name,hit.name].filter(Boolean).join(".") || hit.chunk_type));
  if (hit.source_url?.startsWith("https://github.com/")) {
    const link = element("a", "View on GitHub â†—");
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
  $("input").placeholder = ask ? "Ask a question about this repositoryâ€¦" : "Search for a symbol or describe a behaviorâ€¦";
  $("hint").textContent = ask ? "Groq receives your question and public source excerpts. Preview limit: 2/minute, 20/day." : "Hosted read-only hybrid search Â· Enter to search Â· Shift + Enter for a new line";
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
  const history = histories.get(key()) || {rows: [], sessionId: crypto.randomUUID?.()};
  histories.set(key(), history);
  const body = {top_k: ask ? Math.min(5, Number($("limit").value)) : Number($("limit").value), [ask ? "question" : "query"]: query,
    session_id: history.sessionId, user_id: traceUserId ??= browserUserId()};
  await run(ask ? "Looking up sources and preparing an answerâ€¦" : "Searching the indexâ€¦", async () => {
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
async function checkCapabilities() {
  hostedAskEnabled = false;
  try {
    const response = await fetch("/capabilities", {cache: "no-store", credentials: "same-origin"});
    if (response.ok) {
      const data = await response.json();
      hostedAskEnabled = data.ask_enabled === true;
    }
  } catch { /* Search remains available if feature discovery fails. */ }
  $("ask").title = hostedAskEnabled ? "20 requests per UTC day" : "Not enabled";
  if (!hostedAskEnabled && mode === "ask") {
    mode = "search";
    if (current) render();
  }
}
$("reload").onclick = () => run("Reloading...", async () => { await load(); await checkCapabilities(); });
run("Loading repositories...", async () => { await load(); await checkCapabilities(); });
