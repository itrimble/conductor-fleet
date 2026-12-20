import {e,icon,row,empty,label,size,seq} from "./views.js";

export function editorsFor(s,project){
  return s.editors.filter(x=>!project||x.name===project);
}

export function connections(s){
  if(s.privacy)return empty("Hidden in presentation mode.");
  const list=s.editors.map(x=>`<button class="connection" data-open-editor="${e(x.name)}">
      <strong>${e(x.name)}</strong><span>${e(x.editor)} · ${e(label(s,x.host))}</span>
      <small>${x.source==="connected"?"Connected":"Observed"}</small></button>`).join("");
  return (list||empty("No active editor connections."))+
    `<p class="explain">To connect an editor, add a local stdio MCP server. Start it inside the project with your editor’s name.</p>
    <code class="sample">conductor mcp --editor codex --project .</code>
    <p class="explain">The editor can check capacity and read receipts. It can’t run commands over MCP.</p>`;
}

export function taskList(s,project){
  if(s.privacy)return "";
  const tasks=(s.saved||[]).filter(x=>x.project===project);
  return `<div class="approved"><h3>Saved tasks</h3>${tasks.length?tasks.map(t=>
    `<button type="button" class="connection" data-review-task="${e(t.id)}"><strong>${e(t.title)}</strong>
    <span>${e(t.program)} · ${e(size(t.memory))} RAM</span><small>Review ${icon("out")}</small></button>`).join(""):
    `<details><summary>Save a command from your editor</summary>
    <p class="explain">In this project’s terminal, add a name to a trusted command. Saving it doesn’t start the task.</p>
    <code class="sample">conductor run --save-as "Unit tests" --requires python3 -- python3 -m unittest</code>
    <p class="explain">The command stays on this device. Keep credentials out of arguments.</p></details>`}</div>`;
}

export function review(t,s){
  const project=s.projects.find(p=>p.id===t.project);
  if(!project||s.privacy)return empty("This task is unavailable.");
  return row("Project",project.name)+row("Saved task",t.title)+row("Executable",t.program)+
    row("Platform",t.os==="any"?"Any compatible system":t.os)+row("Memory",size(t.memory))+
    row("Working space",size(t.disk))+row("Expected outputs",seq(t.outputs,"item"))+
    (t.requires.length?row("Tools",t.requires.join(", ")):"")+
    `<p class="explain">Conductor will check file conflicts and submit the current project snapshot to ${e(s.backend)}.
    If every eligible machine is busy, it will wait in the queue.</p>
    <button class="primary" id="submit-task" ${s.connected?"":"disabled"}>Queue saved task</button>
    <p class="explain" role="status" id="task-note">${s.connected?"":"Reconnect to the scheduler to submit work."}</p>`;
}

export async function submit(t,api,refresh){
  const button=document.getElementById("submit-task"),status=document.getElementById("task-note");
  if(!button||button.disabled)return;
  button.disabled=true;
  const request=Array.from(crypto.getRandomValues(new Uint8Array(8)),v=>v.toString(16).padStart(2,"0")).join("");
  status.textContent="Checking the project and reserving a place in the queue…";
  try{
    const receipt=await api("submit",{project:t.project,id:t.id,request});
    status.textContent=receipt.state==="check receipt"?"Check receipt "+receipt.id+" before submitting again.":
        "Request "+receipt.id+" · "+receipt.state+". Follow it in Activity.";
    await refresh();
  }catch{
    status.textContent="Submission unconfirmed. Check Activity, sync and request "+request+" before trying again.";
  }
}
