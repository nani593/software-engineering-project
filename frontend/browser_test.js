// This fixture is prepended only by backend/test_frontend.py.
const sample = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "demo", url: "https://github.com/example/demo"
};
const other = {
  id: "22222222-2222-2222-2222-222222222222",
  name: "other", url: "https://github.com/example/other"
};
const excerpt = {
  repository_id: sample.id, file_path: "demo.py", start_line: 1, end_line: 2,
  content: 'def demo():\n    return "<img src=x>"', chunk_type: "function",
  source_url: sample.url + "/blob/HEAD/demo.py#L1-L2"
};
let records = [sample, other], failure = "";
const sentSessions = [], sentUsers = [];
window.fetch = async (path, options) => {
  if (/\/(ask|search)$/.test(path)) {
    const body = JSON.parse(options.body);
    sentSessions.push(body.session_id);
    sentUsers.push(body.user_id);
  }
  const json = data => new Response(JSON.stringify(data));
  if (path === "/health") return json({status: "ok"});
  if (path.startsWith("/repositories?")) {
    if (failure === "list") throw Error("Disconnected");
    return json(records);
  }
  if (failure === "hang") return new Promise((resolve, reject) => {
    options.signal.addEventListener("abort", () => reject(options.signal.reason));
  });
  if (failure === "json") return new Response("invalid");
  if (failure === "shape") return json({text: "missing sources"});
  if (failure === "scope") return json({text:"Bad [1]", sources:[{...excerpt, repository_id: other.id}]});
  if (path.endsWith("/ask")) return json({text:"Example [1]", sources:[excerpt]});
  if (path.endsWith("/search")) return json([excerpt]);
  if (options.method === "DELETE") {
    records = records.filter(r => !path.endsWith(r.id));
    return new Response(null, {status:204});
  }
  if (path === "/repositories") records.push(sample);
  return json({repository_id:sample.id, repository_url:sample.url, files_indexed:1, chunks_indexed:1});
};

// APP UNDER TEST
window.addEventListener("load", async () => {
  const check = (ok, label) => { if (!ok) throw Error(label); };
  const tick = () => new Promise(resolve => setTimeout(resolve, 40));
  const type = text => {
    $("input").value = text;
    $("input").dispatchEvent(new Event("input"));
  };
  const click = async id => { $(id).click(); await tick(); };
  const choose = async index => {
    if (innerWidth < 800) await click("menu");
    $("repos").children[index].click();
    await tick();
  };
  try {
    await tick();
    check($("title").textContent === "example/demo", "initial selection");
    type("unsent");
    await click("search");
    check(!$("input").value, "mode isolation");
    type("lookup");
    await click("send");
    check(document.querySelector("details[open] pre"), "search preview");
    await click("ask");
    await choose(1);
    check(!$("input").value, "repository isolation");
    await choose(0);
    check($("input").value === "unsent", "restore draft");
    for (failure of ["json","shape","scope"]) {
      await click("send");
      check($("notice").classList.contains("error"), failure);
      check(!$("history").childElementCount && $("input").value === "unsent", "safe retry");
    }
    failure = "hang";
    deadlines.ask = 5;
    await click("send");
    check($("notice").textContent.includes("timed out") && !$("send").disabled, "timeout");
    deadlines.ask = 240000;
    await click("send");
    $("notice").querySelector("button").click();
    await tick();
    check(!$("send").disabled && $("input").value === "unsent", "abort");
    failure = "";
    await click("send");
    const first = document.querySelector("details");
    check(first && !first.querySelector("pre"), "lazy");
    document.querySelector(".ref").click();
    await tick();
    check(first.open && first.querySelector("pre") && !first.querySelector("img"), "safe preview");
    check(first.querySelector("a").href === excerpt.source_url, "link");
    type("second");
    await click("send");
    check(first.isConnected && first.open, "incremental append");
    check(document.body.scrollWidth <= document.body.clientWidth, "layout overflow");
    await choose(1);
    check(!$("history").childElementCount, "no history leak");
    await choose(0);
    check($("history").childElementCount === 2, "restore history");
    const [searchId, ...asks] = sentSessions;
    check(searchId && asks[0] && searchId !== asks[0], "separate mode sessions");
    check(asks.every(id => id === asks[0]), "stable session across retries and turns");
    await click("clear");
    type("new conversation");
    await click("send");
    check(sentSessions.at(-1) !== asks[0], "fresh session after clear");
    check(sentUsers[0] && sentUsers.every(id => id === sentUsers[0]), "stable user");
    check(browserUserId() === sentUsers[0], "persisted user");
    await click("refresh");
    await click("submit");
    check(!$("history").childElementCount, "refresh invalidation");
    await click("delete");
    await click("cancel");
    check(records.length === 2, "confirmation");
    failure = "list";
    await click("delete");
    await click("submit");
    check($("repos").childElementCount === 1 && $("title").textContent === "example/other", "delete sync");
    check($("notice").textContent.includes("Update saved"), "partial success");
    failure = "";
    await click("add");
    $("url").value = sample.url;
    await click("submit");
    check($("title").textContent === "example/demo" && records.length === 2, "add");
    document.body.dataset.result = "PASS";
  } catch (error) {
    document.body.dataset.result = String(error);
  }
});
