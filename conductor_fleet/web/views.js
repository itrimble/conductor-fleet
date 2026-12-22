const routes={"out":"M6 18 18 6M7 6h11v11","one":"M3 12h18m-6-6 6 6-6 6","two":"M4 8h16l-4-4M20 16H4l4 4"};
export const icon = key=>`<svg class="inlineIcon" aria-hidden="true" viewBox="0 0 24 24"><path d="${routes[key]}"/></svg>`;
export const e = value => String(value ?? "").replace(/[&<>"']/g, c => ({
  "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
})[c]);
export const timeOf = epoch => epoch ? new Date(epoch*1000).toLocaleTimeString([],{
  hour:"numeric",minute:"2-digit",second:"2-digit"
}) : "—";
export const size = n => {
  if(!Number.isFinite(n)) return "—";
  if(n===0) return "0 B";
  const a=Math.max(0,Math.min(4,Math.floor(Math.log(Math.max(1,n))/Math.log(1024))));
  return (n/(1024**a)).toFixed(n>=100*1024**a || !a?0:1)+" "+["B","KiB","MiB","GiB","TiB"][a];
};
export const duration = n => {
  if(!Number.isFinite(n)) return "—";
  n=Math.max(0,Math.round(n));
  return n>=3600 ? `${Math.floor(n/3600)}h ${Math.floor(n%3600/60)}m` :
    n>=60 ? `${Math.floor(n/60)}m ${n%60}s` : `${n}s`;
};
export const running = j => ["reserved","running","staging","collecting","cancelling"].includes(j.state);
export const pending = j => ["queued","lost","uncertain"].includes(j.state);
export function label(s, alias) {
  return s.hosts.find(h=>h.name===alias)?.label || (alias ? alias : "Unassigned");
}
export const osName = n => ({linux:"Linux",macos:"macOS",windows:"Windows"}[n] || "Unknown OS");
export const routeName = r => ({
  local:"This computer",lan:"LAN","tailscale-direct":"Tailscale direct","tailscale-relay":"Tailscale relay",
  tailscale:"Tailscale",wan:"WAN","ssh-proxy":"SSH proxy",unreachable:"Unreachable"
}[r?.kind]||"Route unknown");
const medium = r => r?.medium==="wi-fi" ? "Wi-Fi" : r?.medium==="ethernet" ? "Ethernet" : "";
const routeDetail = r => [routeName(r),medium(r),r?.ms!=null? Number(r.ms).toFixed(1)+" ms":null].filter(Boolean).join(" · ");
export const seq = (n,s,p=s+"s")=>`${n.toLocaleString()} ${n===1?s:p}`;
export const empty = message => `<p class="empty">${e(message)}</p>`;
export const chip = (text,cls="") => `<span class="chip ${cls}"><i class="dot"></i>${e(text)}</span>`;
export const metric = (key,value,note="") => `<div class="metric"><small>${e(key)}</small><strong>${e(value)}</strong>${note?`<span>${e(note)}</span>`:""}</div>`;
export const row = (k,v) => `<div class="pair"><span>${e(k)}</span><strong>${e(v)}</strong></div>`;
const diag = (text,kind="") => `<p class="explain ${kind}">${e(text)}</p>`;
export const line = (n,d) => `<span class="meter"><i style="width:${d?Math.round(100*Math.min(1,Math.max(0,n/d))):0}%"></i></span>`;
export function machines(s){
  const items=s.hosts.map(h=>{
    const work=s.tasks.filter(j=>j.host===h.name&&running(j));
    let state="ready", note="Ready";
    if(!h.online){ state="offline";note="Offline"; }
    else if(h.stale||!s.connected){ state="offline";note="Last reading"; }
    else if(h.paused){ state="held";note="On hold"; }
    else if(work.length){ state="working";note=work.length===1?work[0].phase:seq(work.length,"job"); }
    else if(h.runaways?.length){ state="attention";note=h.runaways[0].label; }
    else if(h.pressure?.length){ state="attention";note=h.pressure[0].replace(/^./,c=>c.toUpperCase()); }
    else if(h.benchmark){ state="attention";note="Benchmark"; }
    else if(h.gpuLock){ note="GPU in use"; }
    else if(!h.slots){state="attention";note="At capacity";}
    return {...h,state,note,collecting:work.some(j=>j.phase==="Collecting outputs")};
  });
  const priority={laptop:0,mini:1,compute:2,portable:3,computer:3,tower:4};
  items.sort((a,b)=>(priority[a.kind]??3)-(priority[b.kind]??3));
  const nas=s.volumes.find(v=>v.role==="archive"&&v.host===s.local);
  if(nas)items.push({...nas,name:"@archive",label:nas.name,kind:"nas",
    state:nas.online&&nas.available>0?"ready":nas.online?"attention":"offline",
    note:nas.online?size(nas.free)+" free":"Unmounted"});
  return items;
}
export function machineLine(h){
  return `<button data-node="${e(h.name)}" class="listline ${h.state}">
    <span>${chip(h.label,h.state)}</span><span>${h.kind==="nas"?"Archive":e(osName(h.os))}</span>
    <span>${e(h.note)}</span><span>${h.online?size(h.kind==="nas"?h.available:h.memory):"—"}</span>
    <span class="arrow">${icon("out")}</span></button>`;
}
export function machinePanel(h,s){
  if(!h)return empty("Waiting for the first machine reading.");
  const nas=h.kind==="nas", online=h.online;
  const show=v=>online?v:"—";
  let detail=nas?"Verified archive":(h.detail||osName(h.os));
  if(h.statbar)detail+=" · StatBar";
  if(h.stale) detail+=" · Last reading";
  const data=nas?metric("Available",show(size(h.available)))+metric("Reserve",show(size(h.reserve)))+
      metric("Verified here",s.archives.length)+metric("Role","Archive"):
    metric("CPU",show(h.load==null?"Unknown":Math.round(h.load*100)+"%"))+metric("RAM for jobs",show(size(h.memory)))+
    metric("Disk for jobs",show(size(h.disk)))+metric("Connection",show(medium(h.route)||routeName(h.route)));
  return `<div class="panelHeader"><div class="identity ${h.state}"><i class="dot"></i><strong>${e(h.label)}</strong>
    <span>${e(detail)}</span></div><button class="text-link" data-inspect="${e(h.name)}">Inspect <span>${icon("out")}</span></button></div>
    <div class="metrics">${data}</div>`;
}
export function machineDetails(h,s){
  if(h.kind==="nas")return volumeDetails(h,s);
  const note=h.stale||!s.connected?"These readings are old. Admission needs a fresh sample.":
    h.paused?"Placement is paused. Existing work can finish.":h.online?"":"No live reading. Work waits for an eligible machine.";
  return chip(h.note,h.state)+(note?diag(note):"")
    +(h.detail?row("Machine",h.detail):"")
    +row("System",osName(h.os))+row("Path",routeDetail(h.route))
    +row("Reading",timeOf(h.at))+(h.online?
      row("Free build slots",h.paused?0:h.slots)+row("Processor",Math.round(h.load*100)+"% in use")
      +row("RAM available for work",size(h.memory))+row("Total RAM",size(h.totalMemory))
      +row("Working space after reserve",size(h.disk))
      +(h.freeDisk!=null?row("Free on the working drive",size(h.freeDisk)):"")
      +row("Editors",h.editors?.join(", ")||"None observed")
      +row("Local models",h.models?.join(", ")||"None reported")
      +(h.gpuLock||h.benchmark?diag("The GPU is reserved. CPU work depends on the broker’s limits."):"")
      +(h.runaways||[]).map(r=>diag(r.label+" at "+Math.round(r.cpu)+"% for "+duration(r.age)+(
        r.action==="stop"?(r.stopped?". Conductor stopped it. It had no terminal and had held a core."
          :". Conductor is stopping it. It had no terminal and had held a core.")
        :". Conductor left it running."),"attention")).join("")
      +(h.pressure?.length?diag(h.pressure.join(" · "),"attention"):"")
      +row("Last inventory",h.projects==null?"Unavailable":seq(h.projects,"folder")):"");
}
export const status = (j) => j.state==="succeeded"?"Passed":j.state==="queued"?"Waiting":
  j.state==="failed"?"Failed":j.state==="lost"||j.state==="uncertain"?"Needs receipt":j.phase;
const style = j => running(j)?"working":pending(j)?"attention":j.state==="failed"?"error":
  j.state==="succeeded"?"ready":"offline";
export function why(j,s){
  const denied=j.alternatives?.filter(a=>a.blockers.length)||[];
  if(["uncertain","lost"].includes(j.state))return "Check the original receipt before resubmitting.";
  if(j.supervisorLate)return "Supervisor check overdue. Inspect before restarting.";
  function priority(choice) {
    const host=s.hosts.find(h=>h.name===choice.host);
    return (!host?.online||host.paused?1e7:0)+(!j.step.toLowerCase().startsWith(host?.os)?1e5:0)+
      choice.blockers.reduce((cost,b)=>cost+(b.includes("short by")?Number(b.match(/[0-9.]+/)?.[0]||0):
      ["Unreachable","Missing tools","Platform mismatch","Maintenance"].includes(b)?1e4:1),0);
  }
  const match=denied.find(a=>a.host===j.pin)||denied.sort((a,b)=>priority(a)-priority(b))[0];
  if(match)return (j.pin?"Pinned to ":"")+label(s,match.host)+" · "+match.blockers.join(" · ");
  return j.reason || (j.pin?"Pinned to "+label(s,j.pin):"Waiting for capacity");
}
export function job(j,s){
  const run=running(j), wait=pending(j), success=j.state==="succeeded", track=style(j);
  const delta=(run||wait?Date.now()/1000:j.updated)-(j.started||j.created);
  const note=wait?why(j,s):[j.step.replace(/^linux/,"Linux"),label(s,j.host)].join(" · ");
  const check=success?'<path d="m4 11 5 5 10-10"/>':j.state==="failed"?'<path d="M6 6l12 12M18 6 6 18"/>':
    run?'<path d="m3 12 5 0 3-8 4 16 3-8h3"/>':'<circle cx="12" cy="12" r="8"/><path d="M12 7v5l4 2"/>';
  return `<button class="job ${track}" data-job="${e(j.id)}"><span class="symbol"><svg viewBox="0 0 24 24">${check}</svg></span>
    <span class="jobBody"><strong>${e(j.project)}</strong><span>${e(note)}</span></span>
    <span class="jobState"><span>${e(status(j))}</span><small>${duration(delta)}</small></span></button>`;
}
export function blockers(s,scope){
  return s.sync.filter(m=>m.state!=="current"&&(!scope||m.projects.includes(scope)));
}
export function queue(s,scope){
  const items=s.tasks.filter(j=>!scope||j.project===scope);
  const active=items.filter(running), waiting=items.filter(pending);
  const ended=items.filter(t=>!pending(t)&&!running(t)).sort((a,b)=>b.updated-a.updated);
  const trouble=blockers(s,scope);
  const group=(title,jobs,max=4)=>jobs.length?`<div class="sectionHead"><h3>${title}</h3><span>${jobs.length}</span></div>${jobs.slice(0,max).map(j=>job(j,s)).join("")}`:"";
  const conflicted=trouble.reduce((n,m)=>n+m.conflicts,0);
  return `<div class="queueTitle"><h2>Work queue</h2><a href="#activity">History <span>${icon("out")}</span></a></div>`+
    (scope?`<div class="subtitle">${e(scope)}</div>`:"")+
    (scope?s.editors.filter(x=>x.name===scope).map(x=>`<span class="connected">${e(x.editor)} · ${e(label(s,x.host))}</span>`).join(""):"")+
    group("Running",active,active.length)+group("Waiting",waiting,waiting.length)+
    (!waiting.length&&!active.length?empty("No work in the queue"+(scope?" for this project.":".")):"")+
    (trouble.length?`<a class="alertLink" href="#network"><span>${conflicted?seq(conflicted,"sync conflict"):seq(trouble.length,"sync to review","syncs to review")}</span><span>Inspect ${icon("out")}</span></a>`:"")+
    group("Recently finished",ended,Math.max(2,6-active.length-waiting.length))+
    (!ended.length&&scope?`<p class="empty">No recent results for ${e(scope)}.</p>`:"");
}
export function jobDetail(j,s){
  const receipt=j.receipt;
  const picked=j.alternatives?.find(a=>a.host===j.host);
  return chip(status(j),style(j))+`<p class="jobRef">${e(j.id)} · ${e(j.editor)}</p>`+
    (pending(j)?diag(why(j,s),"attention"):"")+
    row("Task",j.step)+row("Placement",j.pin?"Pinned to "+label(s,j.pin):"Automatic")+
    row("Worker",label(s,j.host))+(picked?.external?row("Build location","External working drive"):"")+row("Requested RAM",size(j.memory))+row("Requested disk",size(j.disk))+
    row("Source",size(j.sourceBytes))+row("Submitted",timeOf(j.created))+
    (j.started?row("Wait",duration(j.started-j.created)):"")+
    (receipt?`<h3>Receipt</h3>`+row("Identity",receipt.verified?"Verified":"Review needed")+
    row("Exit code",receipt.exit)+row("Elapsed",duration(receipt.elapsed))+row("Declared outputs",receipt.outputs):
    !pending(j)&&!running(j)?diag("This computer has no receipt for this job. The status comes from the worker."):"")+
    (j.direction?.why?`<h3>Thinking</h3><p class="thought">${e(j.direction.why)}</p>`:"")+
    (j.direction?`<h3>Placement model</h3>`+
    row("Asked the model",j.direction.attempted?"Yes":"No")+
    row("Model answered",j.direction.succeeded?"Yes":"No")+
    (j.direction.rulesOnly||j.direction.reason==="rules-only fallback"?row("Fallback","rules-only fallback"):"")+
    (j.direction.reason&&j.direction.reason!=="rules-only fallback"?row("Note",j.direction.reason):"")+
    (j.direction.preferredHost?row("Preferred",label(s,j.direction.preferredHost)):"")+
    (j.direction.fallbacks?.length?row("Fallbacks",j.direction.fallbacks.map(h=>label(s,h)).join(", ")):"")+
    (j.direction.considered||[]).map(item=>row(label(s,item.host),
      (item.result||"")+ (item.reason?" · "+item.reason:""))).join(""):"")+
    (picked?.focus?"<h3>What shaped this decision</h3>"+
    row("Preference",picked.focus)+row("Advisor",picked.adviser||"Local rules")+
    (picked.history?row("Completed jobs",picked.history.toLocaleString()):"")+
    (picked.samples!=null?row("Similar jobs on this worker",picked.samples):"")+
    (j.pin?diag("This task requested one machine. It still had to pass the resource checks."):
       picked.rankedByTime===false?diag("Too few comparable runs. Resource headroom took priority."):
       diag("Only machines that passed the resource checks were compared.")):"")+
    (j.alternatives?.length?`<h3>Machine decisions</h3>`+j.alternatives.map(a=>row(label(s,a.host),
    (a.selected||a.host===j.host?"Selected":a.blockers.join(", ")||"Eligible")+
    (a.external?" · external drive":"")+(a.finish!=null?` · ~${duration(a.finish)}`:""))).join(""):"");
}

const roles = {system:"System",archive:"Archive",scratch:"Working drive"};
function driveStatus(v){
  return !v.online ? "Unmounted" : !v.writable ? "Read only" : v.duplicate ? "Same device" : !v.available ? "At reserve" : "Available";
}

function preparation(s){
  const p=s.space;
  if(!p)return "";
  const f=p.forecast, fresh=Number.isFinite(f.free);
  const linked=p.moves.filter(m=>m.state==="linked").length;
  const archived=p.moves.filter(m=>m.state==="archived").length;
  const colour=fresh?(f.gap?"attention":"ready"):"offline";
  const figure=fresh?(f.gap?size(f.gap)+" needed":size(f.free-f.target)+" to spare"):"Reading disk…";
  const note=fresh?`${size(f.free)} free · ${size(f.target)} target`:"Waiting for this computer";
  const protectedCount=archived+linked;
  return `<div class="group funding ${colour}">
    <div class="budget">
      <div><h2>Storage forecast for ${e(label(s,s.local))}</h2><strong class="estimate">${figure}</strong>
          <p>${note}</p>${fresh?line(f.free,f.target):""}</div>
      <div class="provision">${fresh?
        row("Keep free",size(f.reserve))+row("Active jobs",size(f.committed))+
        row("Next jobs or growth",size(Math.max(0,f.target-f.reserve-f.committed))):
        diag("Conductor needs a fresh drive reading before it can prepare space.")}</div>
      <div class="provision"><div class="panelHeader">${chip(p.status)}<button data-relief class="plain">Manage storage</button></div>
        <p>${p.automatic?"Automatic care is on":"Automatic care is off"}${s.privacy?". Preview only.":s.client?". This client only watches.":"."}</p>
        <button data-history class="plain history">${seq(protectedCount,"restore record")} ${icon("out")}</button>
      </div>
    </div>
  </div>`;
}
export function preferences(s){
  const p=s.space,f=p.forecast;
  const option=(id,name,note,checked,available=true)=>`<label class="choose"><input type="checkbox" name="${id}"
     ${checked?"checked":""} ${!available||s.privacy||s.client?"disabled":""}><span><strong>${e(name)}</strong><small>${e(note)}</small></span></label>`;
  const native=s.backend==="Conductor";
  return `<form id="care">
    ${option("automatic","Prepare space automatically","While this app is open, check the disk before the next job. Switch off to pause all actions here.",p.automatic)}
    ${native?option("cleanScratch","Retire expired build copies","Only verified inputs with finished jobs, no open files and at least seven days of inactivity.",p.clean):
       diag("The connected broker manages its own build copies. These settings apply to this computer.")}
    ${option("archive","Archive completed results",p.archives?"After "+p.age+" days, copy eligible outputs to the archive. Verify the copy and save a restore record before removing local files.":"Add an archive volume first.",p.archive,p.archives)}
    ${option("relocate","Move approved builds",p.canRelocate?seq(p.managed,"approved folder")+". The original paths will need the external drive.":"Register individual build folders on a Mac first.",p.relocate,p.canRelocate)}
    ${p.lowReturn?diag("Last check skipped "+seq(p.lowReturn,"item")+" that would free little or no space. Shared blocks can stay on disk after a move."):""}
    ${s.privacy?diag("Presentation mode is read-only."):s.client?diag("This Mac is a client. It can show storage and cannot change it."):`<button class="primary" type="submit">Save preferences</button>`}
    <p role="status" class="explain" id="care-result"></p></form>
    ${Number.isFinite(f.free)?"<h3>How the target is calculated</h3>"+
    row("Free space target",size(f.target))+row("Minimum reserve",size(f.reserve))+
    row("Committed to active jobs",size(f.committed))+row("Next queued work",size(f.waiting))+
    row("Recent large job",f.count>=5?size(f.typicalHigh):"Waiting for five jobs")+
    row("Next 15 minutes of growth",size(f.growth))+
    diag("The reserve covers the system. Add active jobs and the largest of the next three estimates, capped together at 24 GiB or 10% of the disk, whichever is smaller. The large-job estimate uses the 90th percentile of successful requests in the past week."):""}`;
}
export function moveHistory(s){
  const items=s.space.moves;
  if(!items.length)return empty("No builds or results have moved on this computer.");
  return diag(s.privacy?"Identifiers are hidden for this presentation.":"Use the restore command in your terminal. For archives, replace NEW_FOLDER with a new destination.")+
    items.map(m=>{
      const archive=m.kind==="archive";
      const ready=archive?m.state==="archived":m.state==="linked";
      const cmd=archive?"restore-job "+m.id+" NEW_FOLDER":"restore-folder "+m.id;
      return `<div class="move">${row(archive?"Archive":"External drive",size(m.bytes)+" · "+m.state)}
        <small>${m.at?e(new Date(m.at*1000).toLocaleString()):"Time unavailable"}</small>
        ${Number.isFinite(m.estimated)?row("Estimated space to recover",size(m.estimated)):""}
        ${Number.isFinite(m.freeDelta)?row("Observed free space change",(m.freeDelta<0?"−":"+")+size(Math.abs(m.freeDelta))):""}
        ${!s.privacy&&ready?`<code>conductor ${e(cmd)}</code>`:""}</div>`;
    }).join("");
}

export function storageView(s){
  const groups=[...new Set(s.volumes.map(v=>v.host))];
  const cards=groups.map(a=>{
    const drives=s.volumes.map((v,i)=>{
      if(v.host!==a)return "";
      const good=driveStatus(v)==="Available";
      return `<button class="volume ${good?"ready":v.online?"attention":"offline"}" data-drive="${i}">
        <span><strong>${e(v.name)}</strong><small>${roles[v.role]}</small></span>
        <span class="barLabel">${v.online?size(v.free)+" free of "+size(v.total):"Free space unknown"}
        ${line(v.total-v.free,v.total)}</span>
        <span>${chip(driveStatus(v))}<small>${v.online?size(v.reserve)+" reserved":"No reading"}</small></span>
        <span class="readout">${good?size(v.available):"—"}<small>Usable</small></span>
        <span class="arrow">${icon("out")}</span></button>`;
    }).join("");
    return `<div class="group"><h2>${e(label(s,a))}${a===s.local?"<small>This computer</small>":""}</h2>${drives}</div>`;
  }).join("");
  const archive=s.archives.length?`<div class="group"><h2>Recent archive checks</h2>${
    s.archives.map(o=>row(o.volume+" · "+size(o.size),new Date(o.verified*1000).toLocaleString())).join("")
  }</div>`:"";
  return preparation(s)+(cards||empty("Waiting for a storage reading."))+archive;
}
export function volumeDetails(v,s){
  return chip(driveStatus(v),driveStatus(v)==="Available"?"ready":"attention")+
    row("Computer",label(s,v.host))+row("Purpose",roles[v.role])+
    (v.online?row("Capacity",size(v.total))+row("In use",size(v.total-v.free))+row("Free",size(v.free))+
      row("Minimum free space",size(v.reserve))+row("Usable",size(v.writable?v.available:0))+
      row("Last measured",timeOf(v.at)):diag("Check the mount on the computer that owns this path."))+
    (v.role==="archive"?diag("Archives are copied and checked by SHA-256. A shared mount can appear on several machines. Its capacity counts only once per archive write."):
      diag("A job must fit after the reserve and other commitments. The worker checks again before starting."))+
    (v.duplicate?diag("This path shares a device with another entry. Its space has already been counted.","attention"):"");
}
const syncMode=m=>({"two-way-safe":"Two-way safe","two-way-resolved":"Two-way resolved",
  "one-way-safe":"One-way safe","one-way-replica":"One-way replica",default:"Session default"}[m]||m);
export function network(s){
  const links=s.hosts.map(h=>`<button class="route" data-inspect="${e(h.name)}">
    <strong>${e(h.label)}</strong><span>${e(routeName(h.route))}</span><span>${e(medium(h.route)||"—")}</span>
    <span>${h.route?.ms!=null?Number(h.route.ms).toFixed(1)+" ms":"—"}</span>
    ${chip(h.stale?"Stale":h.online?"Online":"Offline",h.stale||!h.online?"offline":"working")}<span class="arrow">${icon("out")}</span></button>`).join("");
  const sessions=s.sync.map((m,i)=>`<button class="session ${m.state==="current"?"ready":"attention"}" data-sync="${i}">
    <span><strong>${e(m.name)}</strong><small>${e(m.projects.join(", ")||"Project not identified")}</small></span>
    <span>${e(label(s,m.owner))} ${icon(m.mode.startsWith("one-")?"one":"two")} ${e(label(s,m.peer))}</span>
    <span>${e(syncMode(m.mode))}</span>
    <span>${chip(m.conflicts?seq(m.conflicts,"conflict"):m.state)}</span><span class="arrow">${icon("out")}</span></button>`).join("");
  return `<div class="group"><h2>Routes<small>From ${e(label(s,s.local))}</small></h2>${links||empty("Checking connections…")}</div>
    <div class="group"><h2>Mutagen<small>${seq(s.controllers.length,"controller")}</small></h2>${
      sessions||empty(s.controllers.length?"No sessions reported.":"No sync controller has reported in.")}</div>`;
}
export function sessionDetails(m,s){
  const issue=m.issues?.length?row("Affected files",m.issues.join(", ")):"";
  const help=m.conflicts?
    "Keep both copies. Compare the conflicting files on the two machines, save a reviewed version, then wait for Mutagen to finish a clean cycle.":
    m.state==="current"?"This session has completed a sync cycle. Each job still uses its own source snapshot.":
    "Check the controller and its connection. Work that needs this sync should wait for a clean cycle.";
  return chip(m.state,m.state==="current"?"ready":"attention")+diag(help)+row("Mode",syncMode(m.mode))+
    row("Project",m.projects.join(", ")||"Unknown")+row("Controller",label(s,m.owner))+row("Peer",label(s,m.peer))+
    row("Successful cycles",m.cycles)+row("Conflicts",m.conflicts)+issue+
    (m.ignoredCaches?row("Excluded cache warnings",m.ignoredCaches):"")+
    (m.issues?.includes("Git metadata")?diag("Check each working tree separately before resolving Git metadata. Never replace an active index automatically.","attention"):"");
}
export function projectsView(s,query,filter){
  const rows=s.projects.filter(p=>p.name.toLowerCase().includes(query.toLowerCase())&&(
    filter==="all" || filter==="local"&&p.local || filter==="shared"&&p.hosts.length>1 ||
    filter==="review"&&blockers(s,p.name).length)).sort((a,b)=>a.name.localeCompare(b.name,undefined,{numeric:true}));
  const contents=rows.map(p=>{
    const work=s.tasks.filter(j=>j.project===p.name);
    const state=blockers(s,p.name).length?chip("Check sync","attention"):
      work.some(running)?chip("Running","working"):work.some(pending)?chip("Waiting","attention"):
      work.length?chip(status(work[0]),style(work[0])):"";
    const homes=p.hosts.map(a=>label(s,a)).join(", ");
    const editors=[...new Set(s.editors.filter(x=>x.name===p.name).map(x=>x.editor))];
    const needs=[p.kind, ...(p.os&&p.os!=="any"?[p.os]:[]), ...(p.tools||[]), ...(p.capabilities||[])];
    return `<button class="project" data-focus="${e(p.name)}"><strong>${e(p.name)}${editors.length?`<small class="connected">${e(editors.join(", "))}</small>`:""}</strong>
      <span>${e(needs.filter(Boolean).join(" · "))}</span><span>${e(homes)}</span><span>${state}</span><span class="arrow">${icon("out")}</span></button>`;
  }).join("");
  return `<div class="group"><h2>${seq(rows.length,"project")}<small>Grouped by folder name</small></h2>${
    contents||empty("No project matches the current filters.")}</div>`;
}
export function activity(s,query,filter){
  const items=s.tasks.filter(j=>[j.project,j.step,j.editor,label(s,j.host)].join(" ").toLowerCase().includes(query.toLowerCase())&&(
    filter==="all" || filter==="active"&&(running(j)||pending(j)) || filter===j.state ||
    filter==="verified"&&j.receipt?.verified));
  return `<div class="group"><h2>${seq(items.length,"job")}<small>Current and recent work</small></h2>${items.map(j=>job(j,s)).join("")||empty("No matching jobs.")}</div>`;
}
export function planView(p,s){
  const plannerLabel=p.planner==="rules"?"Built-in rules":p.planner==="waiting"?"Waiting for the model":p.planner;
  const emptyThought=p.planner==="rules"?"Rules-only fallback. A model did not direct this preview.":
    p.planner==="waiting"?"The model did not answer. Nothing was placed.":
    "No thinking was recorded for this preview.";
  const header=`<h3>Plan preview</h3>`+row("Planner",plannerLabel)+
    row("Decision",p.decision.refused?"Blocked":p.decision.lane||"Local")+
    (p.thinking?`<h3>Thinking</h3><p class="thought">${e(p.thinking)}</p>`:
      diag(emptyThought))+
    (p.classifier?row("Model advice",p.classifier.label||p.classifier.lane||"No recommendation"):"")+
    p.notes.map(n=>diag(n)).join("");
  if(p.decision.refused)return header+diag("The policy blocked this request. Nothing was submitted.","attention");
  return header+p.steps.map((a,i)=>{
    const choice=a.placement;
    const held=choice&&!choice.selected;
    const where=!choice?(a.id==="archive"?"Archive":"Editor"):held?"Would wait":label(s,choice.selected);
    const reason=held?choice.alternatives.map(o=>row(label(s,o.host),o.blockers.join(", ")||"No current reading")).join(""):"";
    const need=a.after.length?"After "+a.after.join(" + "):"Can start first";
    return `<div class="step"><div class="panelHeader"><strong>${i+1}. ${e(a.name)}</strong>
        ${chip(where,held?"attention":"working")}</div><p>${e(need)}${a.requires.length?" · "+e(a.requires.join(", ")):""}</p>${reason}</div>`;
  }).join("")+diag("Placement is checked again when a task starts.");
}
function decisionButton(row,s,attr,index){
  const editor=row.kind==="editor";
  const title=editor?row.editor:row.project;
  const where=row.preferredHost?label(s,row.preferredHost):row.host?label(s,row.host):"No machine yet";
  const note=editor?(row.activity==="thinking"?"Thinking":"Working")+" · "+row.project+" · "+where:
    [row.rulesOnly?"rules-only fallback":row.source==="model"?"Model":"Broker rules",where,row.thinking||row.explanation||""].filter(Boolean).join(" · ");
  const stamp=editor?"Live":row.open?"Open":row.kind==="plan"?"Preview":"Recorded";
  return `<button class="job ${editor||row.open?"working":"ready"}" ${attr}="${index}">
    <span class="symbol"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/>${editor?`<path d="M12 8v5"/>`:""}</svg></span>
    <span class="jobBody"><strong>${e(title)}</strong><span>${e(note)}</span></span>
    <span class="jobState"><span>${e(stamp)}</span><small>${timeOf(row.at)}</small></span></button>`;
}
export function decisionsView(s,query,filter){
  const bag=s.decisions||{live:[],history:[]};
  const q=query.toLowerCase();
  const match=row=>[row.project,row.editor,row.preferredHost,row.selected,row.host,row.thinking,row.explanation,
    ...(row.fallbacks||[])].join(" ").toLowerCase().includes(q);
  const live=bag.live.map((row,i)=>({row,i})).filter(({row})=>match(row));
  const history=bag.history.map((row,i)=>({row,i})).filter(({row})=>match(row)&&(
    filter==="all"||filter==="model"&&row.source==="model"&&!row.rulesOnly||
    filter==="rules"&&row.rulesOnly||filter==="open"&&row.open));
  const none=!bag.history.length&&!query&&filter==="all";
  return `<div class="group" aria-live="polite"><h2>Right now<small>Refreshes with the fleet</small></h2>${
    live.map(({row,i})=>decisionButton(row,s,"data-live",i)).join("")||
    empty("Nothing is thinking or deciding right now.")}</div><div class="group"><h2>${
    seq(history.length,"decision")}<small>Newest first</small></h2>${
    history.map(({row,i})=>decisionButton(row,s,"data-decision",i)).join("")||
    empty(none?"No decisions yet. A plan preview or a placed job stays here.":"No decisions match.")}</div>`;
}
export function decisionDetail(item,s){
  if(item.kind==="editor"){
    const thinking=item.activity==="thinking";
    return chip(thinking?"Thinking":"Working","working")+
      diag(thinking?"This editor is thinking. Conductor does not read the prompt or the reply.":
        "This editor is working. Conductor does not read the prompt or the reply.")+
      row("Editor",item.editor)+row("Project",item.project)+row("Machine",label(s,item.host))+row("Seen",timeOf(item.at));
  }
  const asked=item.inference;
  const thought=item.thinking?`<h3>Thinking</h3><p class="thought">${e(item.thinking)}</p>`:
    `<h3>Thinking</h3>`+diag(item.planner==="waiting"?"The model did not answer. Nothing was placed.":
      item.rulesOnly?"No thinking was recorded. rules-only fallback.":
      item.source==="model"?"No thinking was recorded for this decision.":
      "No model was asked. The broker used its own rules.");
  const askedLine=!asked?"":asked.reason==="policy refused"?diag("Policy refused. The model was not asked."):
    row("Asked the model",asked.attempted?"Yes":"No")+row("Model answered",asked.succeeded?"Yes":"No")+
    (asked.reason==="rules-only fallback"?diag("rules-only fallback"):asked.reason?row("Note",asked.reason):"");
  const steps=(item.steps||[]).map(step=>`<div class="step"><strong>${e(step.name)}</strong><p>${e(
    step.host?label(s,step.host):"No machine yet")}${step.explanation?" · "+e(step.explanation):""}</p></div>`).join("");
  return chip(item.open?"Open":item.kind==="plan"?"Preview":"Recorded",item.open?"working":"ready")+
    row("Source",item.rulesOnly?"rules-only fallback":item.source==="model"?"Model":"Broker rules")+thought+askedLine+
    (item.preferredHost?row("Preferred",label(s,item.preferredHost)):"")+
    (item.fallbacks?.length?row("Fallbacks",item.fallbacks.map(h=>label(s,h)).join(", ")):"")+
    (item.selected?row("Admitted",label(s,item.selected)):"")+
    (item.ifBlocked?row("If blocked",item.ifBlocked==="wait"?"Wait":"Return to the planner"):"")+
    (item.explanation&&item.explanation!==item.thinking?diag(item.explanation):"")+
    ((item.considered||[]).length?`<h3>Considered</h3>`+item.considered.map(entry=>row(label(s,entry.host),
      [entry.result,entry.reason].filter(Boolean).join(" · "))).join(""):"")+steps;
}
