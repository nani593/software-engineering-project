
const repoA = {id:"11111111-1111-1111-1111-111111111111", name:"demo", url:"https://github.com/sample/demo"};
const repoB = {id:"22222222-2222-2222-2222-222222222222", name:"other", url:"https://github.com/sample/other"};
const excerpt = id => ({repository_id:id,file_path:"demo.py",start_line:1,end_line:2,content:"def demo():\n    return 1",name:"demo",chunk_type:"function",source_url:"https://github.com/sample/demo/blob/HEAD/demo.py#L1-L2"});
const calls = [];
let capability = "enabled", denyAsk = false, abstain = false;
const json = (data,status=200) => new Response(JSON.stringify(data),{status});
window.fetch = async (path, options={}) => {
  if (path === "/auth/me") return json({session:true,role:"admin"});
  if (path === "/health") return json({status:"ok"});
  if (path.startsWith("/repositories?")) return json([repoA,repoB]);
  if (path === "/capabilities") {
    if (capability === "failed") return json({detail:"Unavailable"},503);
    return json({ask_enabled:capability === "enabled",indexing_enabled:true});
  }
  if (/\/(ask|search)$/.test(path)) {
    const id=path.split("/")[2], body=JSON.parse(options.body);
    calls.push({path,body});
    if (path.endsWith("/search")) return json([excerpt(id)]);
    if (denyAsk) return json({detail:"Ask quota reached."},429);
    if (abstain) return json({text:"Not enough grounded evidence; try a more specific question.",sources:[]});
    return json({text:"The existing demo returns one [1].\nSuggested change: preserve the method [1].",sources:[excerpt(id)]});
  }
  throw Error("Unexpected API call: " + path);
};

// APP UNDER TEST
window.addEventListener("load", async () => {
  const check=(condition,message)=>{if(!condition)throw Error(message);};
  const tick=()=>new Promise(resolve=>setTimeout(resolve,50));
  const click=async id=>{$(id).click();await tick();};
  const send=async text=>{$("input").value=text;$("input").dispatchEvent(new Event("input"));await click("send");};
  const choose=async index=>{$("repos").children[index].click();await tick();};
  try {
    await tick();
    check($("ask").getAttribute("aria-pressed")==="true","default Ask when enabled");
    check($("hint").textContent.includes("Groq receives"),"provider disclosed");
    await send("tellme about this project");
    check(calls.at(-1).path.endsWith("/ask"),"overview routed to Ask, not Search");
    check($("history").textContent.includes("existing demo returns one"),"answer prose rendered");
    check(!$("history").textContent.includes("code results"),"no raw results in Ask");
    check(document.querySelector(".ref"),"citation rendered");
    check(!calls.at(-1).body.history,"first turn has no prior questions");
    await send("How does it work?");
    check(calls.at(-1).body.history[0]==="tellme about this project","real prior user question sent");
    check(calls.at(-1).body.history.length===1,"no prior answer text sent");
    check(recentQuestions([{query:"界".repeat(171)},{query:"last"}],"x".repeat(1022)).length===0,"Unicode and total history byte bounds");
    await click("search");
    await send("tellme about this project");
    check(calls.at(-1).path.endsWith("/search"),"explicit Search mode works");
    check($("history").textContent.includes("Search only: 1 code results"),"search clearly labeled");
    check(!calls.at(-1).body.history,"search never sends conversation");
    await click("ask");
    await choose(1);
    await send("What is this repository?");
    check(calls.at(-1).path.includes(repoB.id) && !calls.at(-1).body.history,"repository history isolation");
    await choose(0);
    await click("clear");
    await send("New conversation");
    check(!calls.at(-1).body.history,"clear resets prior questions");
    denyAsk=true;
    const count=calls.length;
    await send("Explain it");
    check(calls.length===count+1 && calls.at(-1).path.endsWith("/ask"),"Ask error never falls back to Search");
    check($("notice").textContent.includes("Ask quota reached"),"truthful Ask error");
    check($("input").value==="Explain it","failed draft retained");
    check($("status").textContent==="Connected","quota not presented as disconnected");
    denyAsk=false;abstain=true;
    await send("Explain it");
    check($("history").textContent.includes("No grounded answer"),"explicit abstention");
    check($("history").textContent.includes("Not enough grounded evidence"),"abstention message preserved");
    capability="disabled";
    await click("reload");
    check($("search").getAttribute("aria-pressed")==="true" && $("ask").disabled,"disabled capability explicit search mode");
    check($("notice").textContent.includes("Ask Atlas is unavailable"),"disabled explanation visible");
    capability="enabled";
    await click("reload");
    check($("search").getAttribute("aria-pressed")==="true","explicit Search choice retained on reload");
    await click("ask");
    capability="failed";
    await click("reload");
    check($("ask").disabled && $("search").getAttribute("aria-pressed")==="true","failed capability explicit fallback");
    check($("notice").textContent.includes("could not be checked"),"failed capability message");
    document.body.dataset.result="PASS";
  } catch (error) {document.body.dataset.result=String(error);}
});
