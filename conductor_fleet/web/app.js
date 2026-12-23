import {connections,editorsFor,taskList,review,submit} from "./tasks.js";
import {paint} from "./map.js";
import {e,status,icon,timeOf,seq,row,chip,empty,running,pending,label,machines,machineLine,machinePanel,
  machineDetails,queue,jobDetail,why,blockers,preferences,moveHistory,storageView,volumeDetails,network,sessionDetails,
  projectsView,activity,planView,decisionsView,decisionDetail} from "./views.js";
const $=id=>document.getElementById(id);
const title={fleet:"Fleet",decisions:"Decisions",network:"Network",storage:"Storage",activity:"Activity",projects:"Projects"};
let screen="fleet", state, nodes=[], selected="", scope="", page=0, list=false;
let signature="", chosen=false, query="", filter="all", stale=false, generation=0;
const reduced=matchMedia("(prefers-reduced-motion: reduce)");
let paused=reduced.matches;
function motion(){
  document.body.classList.toggle("paused",paused);
  $("pause").setAttribute("aria-pressed",String(paused));
  $("pause").title=paused?"Resume motion":"Pause motion";
  $("pause").innerHTML=`<svg viewBox="0 0 24 24"><path d="${paused?"M7 5l11 7-11 7z":"M8 6v12M16 6v12"}"/></svg>`;
}
function content(id,html){
  const el=$(id);
  if(el._render===html)return;
  const focused=el.contains(document.activeElement)?document.activeElement:null;
  const entry=focused&&Object.entries(focused.dataset)[0];
  el.innerHTML=html;
  el._render=html;
  if(entry)Array.from(el.querySelectorAll("button")).find(b=>b.dataset[entry[0]]===entry[1])?.focus({preventScroll:true});
}
function modal(name,html){
  $("detail-title").textContent=name;
  $("detail").innerHTML=html;
  $("details").showModal();
  $("detail").scrollTop=0;
}
async function api(path,data){
  const response=await fetch(path,data?{method:"POST",headers:{"Content-Type":"application/json","X-Conductor":"desktop"},
    body:JSON.stringify(data),signal:AbortSignal.timeout(path==="apply-update"?600000:90000)}:{cache:"no-store",signal:AbortSignal.timeout(8000)});
  const value=await response.json();
  if(!response.ok)throw new Error(value.error||"No response. Check that Conductor is open.");
  return value;
}
function focusProject(value){
  scope=value;
  chosen=true;
  selectCurrent();
  if(screen==="fleet") render();
  else location.hash="fleet";
}
function selectCurrent(){
  const task=state.tasks.find(j=>j.project===scope&&(running(j)||pending(j)));
  const pick=task?.host||task?.pin||state.local;
  const index=nodes.findIndex(n=>n.name===pick);
  selected=index<0?"":pick;
  page=Math.max(0,Math.floor(index/7));
}
function showMap(s){
  const names=[...new Set([...s.projects.map(p=>p.name),...s.tasks.map(t=>t.project),...(scope?[scope]:[])])];
  content("scope",'<option value="">All projects</option>'+names.sort((a,b)=>a.localeCompare(b,undefined,{numeric:true}))
    .map(n=>`<option value="${e(n)}">${e(n)}</option>`).join(""));
  $("scope").value=scope;
  const count=Math.ceil(nodes.length/7);
  if(page>=count)page=0;
  const shown=nodes.slice(page*7,page*7+7);
  if(!nodes.some(n=>n.name===selected))selected=nodes.find(n=>n.name===s.local)?.name||shown[0]?.name;
  if(!list&&!shown.some(n=>n.name===selected))selected=shown[0]?.name;
  const item=nodes.find(n=>n.name===selected);
  for(const id of ["previous","next","page"])$(id).hidden=list||count<=1;
  $("previous").disabled=page===0;
  $("next").disabled=page>=count-1;
  $("page").textContent=`${page+1} / ${count}`;
  $("list-view").hidden=!list;
  $("diagram").hidden=list;
  $("pause").hidden=list;
  $("list").setAttribute("aria-pressed",String(list));
  $("list").title=list?"Show map":"Show list";
  if(list)content("list-view",nodes.map(machineLine).join("")||empty("Waiting for machines…"));
  else {
    const key=JSON.stringify([selected,shown.map(n=>[n.name,n.label,n.state,n.note,n.collecting,n.kind])]);
    if(signature!==key){
      paint(shown,selected,$("drawing"),$("nodes"),e);
      signature=key;
    }
  }
  const hold=scope&&s.tasks.find(t=>t.project===scope&&pending(t));
  const sync=scope&&blockers(s,scope)[0];
  const strip=$("current-hold");
  strip.hidden=!hold&&!sync;
  delete strip.dataset.job;
  delete strip.dataset.sync;
  if(hold){
    strip.dataset.job=hold.id;
    content("current-hold",'<span>'+e(status(hold))+' · '+e(why(hold,s))+'</span>'+icon("out"));
  }else if(sync){
    strip.dataset.sync=s.sync.indexOf(sync);
    const note=sync.conflicts?seq(sync.conflicts,"sync conflict"):"Check sync";
    content("current-hold",'<span>'+e(note)+' · '+e(sync.name)+'</span>'+icon("out"));
  }
  content("machine",machinePanel(item,s));
  content("queue",queue(s,scope));
}
function secondary(s){
  content("content",screen==="projects"?projectsView(s,query,filter):screen==="network"?network(s):
    screen==="storage"?storageView(s):screen==="decisions"?decisionsView(s,query,filter):activity(s,query,filter));
}
function counts(s){
  const online=s.hosts.filter(h=>h.online&&!h.stale).length;
  const selected=s.tasks.filter(t=>!scope||t.project===scope);
  const open=selected.filter(running).length, wait=selected.filter(pending).length;
  const conflicts=blockers(s,"").reduce((n,r)=>n+r.conflicts,0);
  const issues=s.volumes.filter(v=>v.online&&!v.available&&!v.duplicate).length;
  if(!s.at)return "Checking availability…";
  switch(screen){
    case "fleet":return `${online} of ${s.hosts.length} computers online · ${open} running · ${wait} waiting`+
      (!s.privacy&&editorsFor(s,scope).length?` · ${seq(editorsFor(s,scope).length,"editor session")}`:"");
    case "projects":return `${seq(s.projects.filter(p=>p.local).length,"folder")} here · ${s.projects.filter(p=>p.hosts.length>1).length} on multiple machines`;
    case "storage":return `${seq(s.volumes.length,"mount")} observed · ${issues} at reserve`;
    case "network":return `${online} computers online · ${seq(s.sync.length,"sync session")} · ${seq(conflicts,"conflict")}`;
    case "decisions":{
      const live=(s.decisions?.live||[]).length, past=(s.decisions?.history||[]).length;
      return `${seq(live,"live update")} · ${seq(past,"recorded decision")}`;
    }
    default:return `${seq(s.tasks.filter(j=>j.receipt?.verified).length,"receipt")} verified on this computer`;
  }
}
function render(){
  if(!state)return;
  const s=state;
  s.connected=s.connected&&!stale;
  nodes=machines(s);
  if(!chosen&&s.projects.length){
    const connected=s.editors.filter(x=>x.local&&x.source==="connected");
    const active=s.editors.filter(x=>x.local);
    const recent=connected[0]||(active.length===1?active[0]:null);
    const preferred=s.projects.find(p=>p.id===(s.currentProject||recent?.id));
    if(preferred){
      scope=preferred.name;
      selectCurrent();
    }
    chosen=Boolean(preferred)||!s.currentProject;
  }
  $("summary").textContent=counts(s);
  const last=s.at?timeOf(s.at):"";
  const status=s.connected?"Live":!s.at&&!stale?"Connecting":"Disconnected";
  if($("connection").textContent!==status)$("connection").textContent=status;
  $("connection").className=s.connected?"working":"attention";
  $("time").textContent=last;
  document.body.classList.toggle("disconnected",!s.connected);
  const warning=stale?"Connection lost. Last readings are shown. Retrying…":
    !s.connected&&s.at?"The scheduler is unavailable. Showing its last response.":
    s.unavailable.length?"Inventory unavailable for "+s.unavailable.map(a=>label(s,a)).join(", ")+".":"";
  if($("warning").textContent!==warning)$("warning").textContent=warning;
  $("warning").hidden=!warning;
  $("plan").hidden=Boolean(s.client);
  $("foot").textContent=[s.backend,s.privacy?"Presentation mode":"",s.client?"Client":"",seq(s.models.length,"local model")].filter(Boolean).join(" · ");
  $("last").textContent=s.inventoryAt?"Inventory checked "+timeOf(s.inventoryAt):"Reading inventory…";
  if(screen==="fleet")showMap(s); else secondary(s);
}
function go(){
  screen=Object.hasOwn(title,location.hash.slice(1))?location.hash.slice(1):"fleet";
  document.title=title[screen]+" · Conductor";
  $("title").textContent=title[screen];
  for(const link of document.querySelectorAll("nav a")){
    if(link.hash==="#"+screen)link.setAttribute("aria-current","page");
    else link.removeAttribute("aria-current");
  }
  $("fleet").hidden=screen!=="fleet";
  $("secondary").hidden=screen==="fleet";
  query="";filter="all";
  const group=screen==="projects"?{all:"All projects",local:"On this computer",shared:"Multiple machines",review:"Check sync"}:
    screen==="activity"?{all:"All outcomes",active:"Open",verified:"Verified receipts",succeeded:"Passed",failed:"Failed"}:
    screen==="decisions"?{all:"All decisions",open:"Open",model:"Model",rules:"Rules-only"}:null;
  $("filters").hidden=!group;
  $("filters").innerHTML=!group?"":`<input type="search" id="search" placeholder="Search ${screen}" aria-label="Search ${screen}">
    <select id="filter" aria-label="Filter ${screen}">${Object.entries(group).map(([k,v])=>`<option value="${k}">${v}</option>`).join("")}</select>`;
  if(group){
    $("search").oninput=event=>{query=event.target.value;if(state)secondary(state)};
    $("filter").onchange=event=>{filter=event.target.value;if(state)secondary(state)};
  }
  render();
  window.scrollTo(0,0);
}
let nextRefresh;
async function refresh(){
  try{
    state=await api("state");
    stale=false;
  } catch {
    stale=true;
    if(!state){
      $("connection").textContent="Disconnected";
      $("summary").textContent="Couldn’t reach Conductor. Retrying…";
    }
  } finally {
    clearTimeout(nextRefresh);
    nextRefresh=setTimeout(refresh,document.hidden?6500:2000);
  }
  render();
  updateConnections();
}
function openPlan(){
  if(state?.client)return;
  const local=state.projects.filter(p=>p.local).sort((a,b)=>a.name.localeCompare(b.name));
  $("project").innerHTML=local.map(p=>`<option value="${e(p.id)}">${e(p.name)}</option>`).join("");
  const current=local.find(p=>p.name===scope);
  if(current)$("project").value=current.id;
  $("ask").disabled=Boolean(state.advise)||!state.router;
  $("ask").checked=Boolean(state.advise)||Boolean(state.router&&state.advise);
  $("plan-form").querySelector('[type="submit"]').disabled=!local.length;
  $("help").textContent=!local.length?"No local projects found. Check your project roots.":
    state.advise?"The model chooses the steps and the machine. A machine that is short of memory, disk, or a tool is left out. This preview does not start work.":
    !state.router?"Set up a local model to enable suggestions. You can preview with rules.":
    "Preview only. If enabled, the local planner receives the brief, the project type, and the tools that project needs.";
  $("preview").replaceChildren();
  $("saved-tasks").innerHTML=local.length?taskList(state,$("project").value):"";
  $("planner").showModal();
  $("brief").focus();
}
async function preview(event){
  event.preventDefault();
  const stamp=++generation;
  const button=event.target.querySelector('[type="submit"]');
  button.disabled=true;
  $("preview").textContent="Reviewing the task and available machines…";
  try{
    const result=await api("plan",{project:$("project").value,ask:$("ask").checked,brief:$("brief").value});
    if(stamp!==generation)return;
    $("preview").innerHTML=planView(result,state);
    $("preview").scrollIntoView({block:"nearest"});
  }catch(error){
    if(stamp===generation)$("preview").textContent=error.message;
  }finally{button.disabled=false}
}

function manageStorage(){
  modal("Manage storage",preferences(state));
  if(state.privacy||state.client)return;
  const form=$("care");
  form.onsubmit=async event=>{
    event.preventDefault();
    const button=form.querySelector('[type="submit"]'), result=$("care-result");
    button.disabled=true;
    const edits=Object.fromEntries([...form.querySelectorAll("input:enabled")].map(k=>[k.name,k.checked]));
    try{
      await api("storage-policy",edits);
      result.textContent=edits.automatic?"Saved. Conductor will recheck before making a change.":"Saved. Automatic storage care is paused.";
      await refresh();
    }catch{result.textContent="Couldn’t save these changes. Reopen the app to check the current settings."}
    finally{button.disabled=false}
  };
}

function accountDetails(access){
  const readings=(access.providers||[]).filter(p=>p.installed);
  const items=readings.map(p=>{
    const amount=(p.limits||[]).map(l=>l.used+"% of "+(l.minutes===10080?"weekly":l.minutes===300?"5-hour":"current")+" limit").join(" · ");
    const status=p.signedIn?(p.plan||"Signed in"):p.signedIn===false?"Signed out":"Installed only";
    return row(p.name,status+(amount?" · "+amount:""));
  }).join("");
  return (items||empty("No recent plan readings."))+
    row("Approved cloud profiles",access.profiles?.length||"None")+
    access.runs.map(r=>row(r.profile,r.state+(r.run?" · "+r.run:""))).join("");
}
function setupAccess(){
  if(state.client){
    modal("Coding accounts",accountDetails(state.access)+
      `<p class="explain">This Mac is a client. Account checks stay on the Conductor machine.</p>`);
    return;
  }
  modal("Coding accounts",`<p class="explain">With your permission, Conductor asks installed tools for sign-in status, subscription tier and usage limits. Their status commands may contact the provider.</p>
    <label class="choose"><input id="allow-accounts" type="checkbox" ${state.access.enabled?"checked":""}>
    <span><strong>Allow account checks</strong><small>Save only the current readings on this computer. Switch off to clear them.</small></span></label>
    <div id="accounts-list">${accountDetails(state.access)}</div>
    <p class="explain">Cloud work needs a separate profile for an exact task, public repository, commit and daily limit. Running a check sends no project files.</p>
    <button class="primary" id="refresh-accounts">Update preferences</button>
    <p class="explain" role="status" id="account-note"></p>`);
  const input=$("allow-accounts"),button=$("refresh-accounts"),note=$("account-note");
  function change(){
    button.textContent=input.checked?"Check accounts":"Save and clear readings";
    button.disabled=!input.checked&&!state.access.enabled;
  }
  input.onchange=change;
  change();
  button.onclick=async()=>{
    const enabled=input.checked, list=$("accounts-list");
    input.disabled=true;
    button.disabled=true;
    note.textContent=enabled?"Checking installed tools…":"Clearing saved plan readings…";
    try{
      const result=await api("accounts",{enabled});
      list.innerHTML=accountDetails({...state.access,providers:result.providers});
      note.textContent=enabled?"Account check complete. Some tools only report installation.":"Account checks are off.";
      await refresh();
    }catch{note.textContent="Couldn’t finish the check. Review the current preferences."}
    finally{input.disabled=false;change()}
  };
}

const disconnecting=new Set();
function updateConnections(){
  for(const label of document.querySelectorAll("#editor-list [data-profile]")){
    const {profile,saved}=label.dataset;
    const recent=(state?.editors||[]).filter(item=>item.local&&item.editor===profile&&
      item.at>Date.now()/1000-90&&item.at<=Date.now()/1000+5&&!stale);
    const connected=recent.some(item=>item.source==="connected");
    const waiting=recent.length?"Observed":"Waiting";
    label.classList.toggle("linked",connected);
    if(!connected&&!stale)disconnecting.delete(profile);
    const removed=disconnecting.has(profile);
    const note=$("editor-note");
    if(note?.dataset.follow===profile&&!stale){
      if(saved==="available"&&!connected){
        note.textContent=profile+" entry removed.";
        delete note.dataset.follow;
      }else if(saved==="configured"&&connected){
        note.textContent=profile+" is connected.";
        delete note.dataset.follow;
      }
    }
    if(connected&&saved==="configured")label.textContent="Connected";
    else if(connected&&removed)label.textContent="Connected · Reopen to disconnect";
    else if(connected&&saved==="available")label.textContent="Connected · Manual setup";
    else if(connected)label.textContent="Connected · "+label.dataset.default;
    else label.textContent=saved==="configured"?"Configured · "+waiting:label.dataset.default;
    const button=label.closest(".connection").querySelector("button");
    if(button&&saved==="available"){
      button.textContent=connected?(removed?"Reconnect":"Save setup"):"Connect";
      button.setAttribute("aria-label",button.textContent+" "+profile);
    }
  }
}
async function manageEditors(){
  modal("Connect editors",`<p class="explain link-lead">Choose which editors can read fleet status and receipts. Connected editors share project names with the fleet. The connection doesn’t send prompts.</p>
    <p class="explain">Conductor adds or removes a read-only MCP server in local settings. Reopen the editor to apply changes.</p>
    <div id="editor-list"></div><p class="explain" role="status" id="editor-note"></p>
    <button class="text-link" id="reload-links" hidden>Recheck settings</button>
    <details><summary>Manual setup</summary>
      <p class="explain">For other editors, add a local stdio server. Launch it in the project or supply an absolute project path.</p>
      <code class="sample">conductor mcp --editor codex --project .</code></details>`);
  const list=$("editor-list"), note=$("editor-note"), retry=$("reload-links");
  retry.onclick=()=>save();
  const states={configured:"Configured",available:"Ready to connect",absent:"No local settings found",review:"Review existing settings"};
  async function save(client){
    const remove=client?.state==="configured";
    const data=client?{editor:client.id,remove}:{};
    list.querySelectorAll("button").forEach(b=>b.disabled=true);
    retry.hidden=true;
    delete note.dataset.follow;
    note.classList.remove("attention");
    note.textContent=client?"Updating "+client.name+"…":"Checking local settings…";
    try{
      const {clients}=await api("editor-links",data);
      if(!list.isConnected)return;
      list.innerHTML=clients.map(c=>{
        const action=c.state==="configured"?"Disconnect":c.state==="available"?"Connect":"";
        const button=action?`<button class="text-link" data-client="${e(c.id)}" aria-label="${action} ${e(c.name)}">${action}</button>`:"";
        return `<div class="connection"><strong>${e(c.name)}</strong><span data-profile="${e(c.name)}" data-saved="${e(c.state)}" data-default="${e(states[c.state])}"></span><small>${button}</small></div>`;
      }).join("");
      if(client){
        if(remove)disconnecting.add(client.name);
        else disconnecting.delete(client.name);
      }
      note.textContent=client?"Reopen "+client.name+" to "+(remove?"disconnect.":"start the connection."):"";
      if(client)note.dataset.follow=client.name;
      updateConnections();
      for(const button of list.querySelectorAll("button")){
        const item=clients.find(c=>c.id===button.dataset.client);
        button.onclick=()=>save(item);
        if(client?.id===item.id)button.focus({preventScroll:true});
      }
    }catch{
      if(!list.isConnected)return;
      note.textContent="Couldn’t confirm the change. Recheck the saved settings before trying again.";
      note.classList.add("attention");
      retry.hidden=false;
      if($("details").open)retry.focus();
    }
  }
  await save();
}
function settings(){
  const s=state;
  modal("Conductor",row("Version",s.version)+row("Scheduler",s.backend)+row("This computer",label(s,s.local))+
    row("Role",s.client?"Client. View only.":"Conductor")+
    row("Presentation mode",s.privacy?"On":"Off")+row("Local planner",s.router?"Configured":"Off")+
    s.models.map(m=>row(m.id,m.hosts.map(a=>label(s,a)).join(", ")||"No worker")).join("")+
    "<h3>Editor connections</h3>"+connections(s)+
    "<h3>Cloud work</h3>"+(s.access?row("Approved profiles",s.access.profiles.length)+
    '<button id="access" class="secondary">Coding accounts</button>':empty("Hidden in presentation mode."))+
    "<h3>Application</h3>"+
    '<button id="check" class="secondary">Check for updates</button><p id="updates" role="status">Checks the public GitHub release when you ask.</p>');
  $("check").onclick=async event=>{
    const target=$("updates"),button=event.target;
    $("install")?.remove();
    target.textContent="Checking release…";button.disabled=true;
    try{
      const update=await api("check-update",{});
      if(!update.available){target.textContent="You have the latest release.";return}
      target.textContent="Version "+update.version+" is available. The release signature is verified.";
      if(!s.privacy&&!s.client&&update.installable){
        target.textContent+=" Install while idle. Conductor keeps the previous version and backs up settings and the queue.";
        const install=document.createElement("button");
        install.className="primary";
        install.id="install";
        install.textContent="Install "+update.version;
        target.after(install);
        install.onclick=async()=>{
          install.disabled=true;button.disabled=true;
          target.textContent="Verifying the download and checking the queue…";
          try{
            const done=await api("apply-update",{version:update.version});
            target.textContent="Version "+done.version+" installed. Quit and reopen Conductor to use it.";
            clearTimeout(nextRefresh);
            $("connection").textContent="Reopen app";
          }catch{
            target.textContent="Installation unconfirmed. Check active jobs and the update record before retrying.";
            button.disabled=false;
          }
        };
      }
    }catch{target.textContent="Couldn’t verify a release. No files were changed."}
    finally{button.disabled=false}
  };
}
function pick(event){
  const button=event.target.closest("button");
  if(!button)return;
  if(button.matches(".close")){button.closest("dialog").close();return}
  const data=button.dataset;
  if(!state)return;
  if(button.id==="settings")settings();
  if(button.id==="editor-links"&&!state.privacy&&!state.client)manageEditors();
  if(data.openEditor){$("details").close();focusProject(data.openEditor)}
  if(data.reviewTask&&!state.privacy){
    const task=state.saved?.find(t=>t.id===data.reviewTask&&t.project===$("project").value);
    if(task){
      $("planner").close();
      modal("Review saved task",review(task,state));
      if($("submit-task"))$("submit-task").onclick=()=>submit(task,api,refresh);
    }
  }
  if(button.id==="access"&&state.access)setupAccess();
  if(button.id==="plan"&&!state.client)openPlan();
  if(data.node){
    selected=data.node;
    showMap(state);
    const h=nodes.find(n=>n.name===selected);
    $("announce").textContent=h.label+" selected. "+h.note;
    if(list)modal(h.label,machineDetails(h,state));
  }
  if(data.inspect){
    const h=nodes.find(n=>n.name===data.inspect);
    if(h)modal(h.label,machineDetails(h,state));
  }
  if(data.job){
    const item=state.tasks.find(j=>j.id===data.job);
    if(item)modal(item.project,jobDetail(item,state));
  }
  if(data.live!==undefined){
    const row=state.decisions?.live?.[Number(data.live)];
    if(row)modal(row.kind==="editor"?row.editor:row.project,decisionDetail(row,state));
  }
  if(data.decision!==undefined){
    const row=state.decisions?.history?.[Number(data.decision)];
    if(row)modal(row.project||"Decision",decisionDetail(row,state));
  }
  if(data.focus)focusProject(data.focus);
  if(data.relief!==undefined)manageStorage();
  if(data.history!==undefined)modal("Restore records",moveHistory(state));
  if(data.drive!==undefined){
    const v=state.volumes[Number(data.drive)];
    modal(v.name,volumeDetails(v,state));
  }
  if(data.sync!==undefined){
    const m=state.sync[Number(data.sync)];
    modal(m.name,sessionDetails(m,state));
  }
}
matchMedia("(max-width:690px)").addEventListener("change",()=>{signature="";render()});
window.addEventListener("hashchange",go);
document.addEventListener("click",pick);
$("project").onchange=()=>{$("saved-tasks").innerHTML=taskList(state,$("project").value)};
$("plan-form").onsubmit=preview;
$("plan-form").oninput=()=>{generation++;$("preview").replaceChildren()};
$("planner").onclose=()=>{generation++};
$("scope").onchange=event=>focusProject(event.target.value);
$("previous").onclick=()=>{page--;render()};
$("next").onclick=()=>{page++;render()};
$("list").onclick=()=>{list=!list;render()};
$("pause").onclick=()=>{paused=!paused;motion()};
reduced.addEventListener("change",()=>{paused=reduced.matches;motion()});
motion();
go();
refresh();
