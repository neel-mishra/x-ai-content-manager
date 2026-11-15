"""Private content operations workspace, backed by existing admin-authenticated APIs."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Content Operations | Neel</title>
<style>
:root{font-family:Inter,ui-sans-serif,system-ui,sans-serif;color-scheme:dark;background:#0b1018;color:#edf3fa}
*{box-sizing:border-box}body{margin:0}header{border-bottom:1px solid #2a3749;padding:24px max(20px,calc((100vw - 1100px)/2))}
h1{font-size:23px;margin:8px 0}.muted{font-size:13px;color:#a0aec0}.eyebrow{font-size:12px;letter-spacing:.1em;color:#aab8c9}
main{max-width:1100px;margin:28px auto;padding:0 20px}.bar,.actions,.tabs{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:12px 0}
input,select,button{font:inherit;border-radius:8px;padding:10px 12px}
input,select{background:#111a26;border:1px solid #43536a;color:#eaf1fa}
input[type=password]{min-width:300px}button{border:0;background:#dceaff;color:#152133;font-weight:650;cursor:pointer}
button:disabled{opacity:.45;cursor:not-allowed}.secondary{background:#263449;color:#ebf1fa}
.danger{background:#50303a;color:#ffcbd4}.tab.selected{background:#aacbff;color:#101b2a}
.panel{border:1px solid #2c394b;background:#141d29;border-radius:12px;padding:19px;margin:14px 0}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.item{padding:14px 0;border-bottom:1px solid #344055}
.item:last-child{border-bottom:0}a{color:#a7c9ff}.tag{display:inline-block;background:#2a3a50;color:#d2e3f5;border-radius:6px;font-size:12px;padding:4px 8px}
.warn{color:#ffc19c}#notice{min-height:22px;color:#e9d7a9;margin:12px 0}
small{color:#a0aec0}textarea{width:100%;background:#0e1520;color:#ecf3fa;padding:12px;border:1px solid #3d4b61;border-radius:8px;min-height:70px}
.check{display:flex;align-items:start;gap:8px;margin:7px 0;font-size:13px}
@media(max-width:720px){.grid{grid-template-columns:1fr}input[type=password]{min-width:0;width:100%}}
</style></head><body>
<header><div class="eyebrow">AI TWITTER CONTENT MANAGER / @neelmishh</div>
<h1>Content operations</h1><p class="muted">Ideation, batch review, and staging. Publishing disabled.</p>
<a href="/dashboard">Open individual draft editor</a></header>
<main>
<div class="bar"><input type="password" id="key" placeholder="X_ADMIN_KEY (not saved)" autocomplete="off">
<button id="unlock">Unlock workspace</button><button class="secondary" id="lock">Lock</button></div>
<div id="notice" role="status" aria-live="polite"></div>
<div class="tabs"><button id="ideas-tab" class="tab selected">Ideas</button>
<button id="batch-tab" class="tab secondary">Batch review</button>
<button id="schedule-tab" class="tab secondary">Staging queue</button></div>
<section id="workspace" class="panel"><p class="muted">Enter your admin key to load the workspace.</p></section>
</main><script>
"use strict";
let admin="",tab="ideas",ideas=[],drafts=[],queue=[],choices=new Map();
const $=id=>document.getElementById(id);
const say=x=>{$("notice").textContent=x;};
const e=(tag,text,cls)=>{const x=document.createElement(tag);if(text!==undefined)x.textContent=String(text);if(cls)x.className=cls;return x;};
const put=(p,...children)=>{children.forEach(c=>p.appendChild(c));return p;};
async function api(url,method="GET",body){
  const res=await fetch(url,{method,headers:{"x-admin-key":admin,...(body?{"Content-Type":"application/json"}:{})},
    body:body?JSON.stringify(body):undefined,cache:"no-store",credentials:"omit"});
  let payload={};try{payload=await res.json();}catch(_){}
  if(!res.ok)throw Error(typeof payload.detail==="string"?payload.detail:JSON.stringify(payload.detail||res.status));
  return payload;
}
async function refresh(){
  const data=await Promise.all([api("/api/ops/ideas"),api("/api/dashboard/drafts"),api("/api/ops/schedule")]);
  ideas=data[0].ideas;drafts=data[1].drafts;queue=data[2].scheduled_posts;render();
}
function link(url,caption){const a=e("a",caption);a.href=url;a.target="_blank";a.rel="noopener noreferrer";return a;}
function row(text,cls){return e("div",text,cls||"muted");}
function chooseTab(next){
  tab=next;
  for(const t of ["ideas","batch","schedule"])$(t+"-tab").className="tab "+(t===tab?"selected":"secondary");
  render();
}
function render(){
  const root=$("workspace");root.replaceChildren();
  if(!admin){root.appendChild(row("Unlock to load content operations."));return;}
  if(tab==="ideas")renderIdeas(root);
  if(tab==="batch")renderBatch(root);
  if(tab==="schedule")renderSchedule(root);
}
function renderIdeas(root){
  put(root,e("h2","Editorial idea queue"),row("Select a research-backed idea for drafting. Approving an idea is not approval to publish."));
  if(!ideas.length)root.appendChild(row("No editorial ideas yet."));
  for(const idea of ideas){
    const block=e("div",undefined,"item"),top=e("div");
    put(top,e("strong",idea.title),e("span"," "+idea.status+" · evidence: "+idea.evidence_status,"tag"));
    put(block,top,e("p",idea.angle),row("AI generation: "+idea.generation_state+" · "+(idea.author||"unknown")));
    if(idea.source_url)block.appendChild(link(idea.source_url,"Open research source"));
    const actions=e("div",undefined,"actions");
    const approve=e("button","Prioritize idea","secondary"),reject=e("button","Reject idea","danger");
    approve.disabled=idea.status==="approved";reject.disabled=idea.status==="rejected";
    approve.onclick=()=>updateIdea(idea.id,"approved");
    reject.onclick=()=>updateIdea(idea.id,"rejected");
    put(actions,approve,reject);
    if(idea.draft_id)actions.appendChild(row("Draft already generated. Open the individual editor to inspect."));
    else if(idea.generation_state!=="not_started")actions.appendChild(row("Previous generation attempt exists. No automatic retry."));
    else{
      const gen=e("button","Generate one draft");
      gen.disabled=idea.status!=="approved"||idea.evidence_status==="rejected";
      if(gen.disabled)actions.appendChild(row("Prioritize this idea before generating."));
      gen.onclick=async()=>{
        if(!confirm("Generate one unapproved draft with OpenCode Go? This uses model inference allowance."))return;
        gen.disabled=true;
        try{const r=await api("/api/editorial/generate","POST",{idea_id:idea.id});say("Saved a draft for review: "+r.draft_id);await refresh();}
        catch(err){say("Generation failed: "+err.message);gen.disabled=false;}
      };
      actions.appendChild(gen);
    }
    block.appendChild(actions);root.appendChild(block);
  }
}
async function updateIdea(id,decision){
  if(!confirm("Set editorial idea "+id+" to "+decision+"? This does not publish."))return;
  try{await api("/api/ops/ideas/"+id,"PATCH",{decision});say("Idea "+id+" updated.");await refresh();}
  catch(err){say("Update failed: "+err.message);}
}
function boxCheck(p,label){const outer=e("label",undefined,"check"),input=document.createElement("input");input.type="checkbox";put(outer,input,e("span",label));p.appendChild(outer);return input;}
function renderBatch(root){
  put(root,e("h2","Batch draft review"),row("Each draft needs separate evidence, privacy, and originality confirmations. The whole batch is atomic."));
  const review=drafts.filter(d=>["draft","review"].includes(d.status));
  if(!review.length){root.appendChild(row("No drafts awaiting review."));return;}
  const controls=e("div",undefined,"actions");
  const diagnostics=e("button","Check approval system","secondary");
  diagnostics.onclick=async()=>{
    try{
      const status=await api("/api/ops/batch-diagnostics");
      say(status.schema_ready?"Approval database schema is ready.":"Database setup incomplete: "+JSON.stringify(status.missing_columns));
    }catch(err){say("Diagnostic failed: "+err.message);}
  };
  controls.appendChild(diagnostics);
  const clear=e("button","Clear selections","secondary");
  clear.onclick=()=>{choices.clear();render();};controls.appendChild(clear);root.appendChild(controls);
  for(const d of review){
    const block=e("div",undefined,"item"),top=e("div"),select=document.createElement("input");
    select.type="checkbox";select.checked=choices.has(d.id);
    const data=choices.get(d.id)||{draft_id:d.id,version:d.version,decision:"approved",evidence_reviewed:false,privacy_reviewed:false,originality_reviewed:false};
    select.onchange=()=>{if(select.checked)choices.set(d.id,data);else choices.delete(d.id);render();};
    const label=e("label",undefined,"check");put(label,select,e("strong",d.title||"Draft"));
    put(block,label,row("Version "+d.version+" · "+d.character_count+" characters · "+d.status),e("p",d.body));
    if(d.source_url)block.appendChild(link(d.source_url,"Source"));
    const lint=d.style_check||{};
    if((lint.blocking||[]).length){
      block.appendChild(row("Blocked: "+lint.blocking.join("; "),"warn"));
      block.appendChild(link("/dashboard","Open draft editor to fix this post"));
    }
    if(select.checked){
      const decision=document.createElement("select");
      for(const val of ["approved","rejected"]){const op=document.createElement("option");op.value=val;op.textContent=val;decision.appendChild(op);}
      decision.value=data.decision;
      decision.onchange=()=>{data.decision=decision.value;choices.set(d.id,data);};
      block.appendChild(decision);
      for(const [field,labelText] of [
        ["evidence_reviewed","I checked the claims and evidence for this exact draft."],
        ["privacy_reviewed","I checked employer and personal confidentiality."],
        ["originality_reviewed","I checked originality and Neel's voice."]]){
        const c=boxCheck(block,labelText);c.checked=data[field];
        c.onchange=()=>{data[field]=c.checked;choices.set(d.id,data);};
      }
    }
    root.appendChild(block);
  }
  const summary=e("div",undefined,"panel");
  const selectedCount=e("strong");
  const feedback=e("p","", "muted");
  const submit=e("button","Record selected decisions");
  const updateSummary=()=>{
    selectedCount.textContent=choices.size+" draft"+(choices.size===1?"":"s")+" selected";
    submit.disabled=choices.size===0;
  };
  updateSummary();
  submit.onclick=async()=>{
    const items=[...choices.values()].map(x=>({...x}));
    const show=text=>{feedback.textContent=text;say(text);};
    if(!items.length){show("Select the checkbox beside a draft title first.");return;}
    const failing=items.filter(x=>x.decision==="approved" && !(x.evidence_reviewed&&x.privacy_reviewed&&x.originality_reviewed));
    if(failing.length){show("Every approval requires all three confirmations. Missing for "+failing.length+" draft(s).");return;}
    const blocked=items.filter(x=>x.decision==="approved"&&
      (drafts.find(d=>d.id===x.draft_id)?.style_check?.blocking||[]).length);
    if(blocked.length){
      show("Cannot approve: "+blocked.length+" selected draft(s) violate writing rules. Open the individual editor to fix character limits or prohibited punctuation.");
      return;
    }
    if(!confirm("Record "+items.length+" draft decisions? No posts will publish.")){
      show("Submission cancelled.");return;
    }
    submit.disabled=true;show("Submitting "+items.length+" decision(s)...");
    try{
      const result=await api("/api/ops/batch-decisions","POST",{items});
      choices.clear();
      await refresh();
      show(result.count+" decisions recorded successfully. Nothing published.");
    }catch(err){
      show("Batch rejected; no decisions committed: "+err.message);
      submit.disabled=false;
    }
  };
  put(summary,selectedCount,feedback,submit);
  root.appendChild(summary);
}
function renderSchedule(root){
  put(root,e("h2","Approved-post staging"),row("This creates a future-dated queue entry only. No scheduler, worker or X publishing API has been enabled."));
  const approved=drafts.filter(d=>d.status==="approved"&&d.kind==="post");
  if(approved.length){
    const selector=document.createElement("select");
    for(const d of approved){const opt=document.createElement("option");opt.value=d.id;opt.textContent=(d.title||"Draft")+" (v"+d.version+")";selector.appendChild(opt);}
    const date=document.createElement("input");date.type="datetime-local";
    const offset=e("input");offset.type="text";offset.placeholder="UTC offset e.g. +08:00";offset.value="+08:00";offset.maxLength=6;
    const add=e("button","Stage approved post");
    add.onclick=async()=>{
      if(!date.value||!/^[-+]\d{2}:\d{2}$/.test(offset.value)){say("Choose date/time and a valid explicit UTC offset.");return;}
      const when=date.value+":00"+offset.value;
      if(!confirm("Stage this approved post for "+when+"? This will not publish."))return;
      add.disabled=true;
      try{await api("/api/ops/schedule","POST",{draft_id:selector.value,scheduled_at:when});say("Approved post added to staging queue. Publishing remains off.");await refresh();}
      catch(err){say("Could not stage post: "+err.message);add.disabled=false;}
    };
    put(root,e("h3","Add to queue"),put(e("div",undefined,"actions"),selector,date,offset,add));
  }else root.appendChild(row("No approved, unstaged original posts yet."));
  put(root,e("h3","Current staging queue"));
  if(!queue.length)root.appendChild(row("Queue is empty."));
  for(const item of queue){
    const block=e("div",undefined,"item");
    put(block,e("strong",item.status+" · "+item.scheduled_at),e("p",item.body),row("Approved version "+item.approved_version+" · unchanged: "+item.approved_text_matches));
    if(item.status==="queued"){
      const cancel=e("button","Cancel entry","danger");
      cancel.onclick=async()=>{
        if(!confirm("Cancel this staging entry?"))return;
        cancel.disabled=true;
        try{await api("/api/ops/schedule/"+item.id+"/cancel","POST");say("Staging entry cancelled.");await refresh();}
        catch(err){say("Cancellation failed: "+err.message);cancel.disabled=false;}
      };block.appendChild(cancel);
    }root.appendChild(block);
  }
}
$("ideas-tab").onclick=()=>chooseTab("ideas");
$("batch-tab").onclick=()=>chooseTab("batch");
$("schedule-tab").onclick=()=>chooseTab("schedule");
$("unlock").onclick=async()=>{
  const k=$("key").value.trim();if(!k){say("Enter X_ADMIN_KEY.");return;}
  admin=k;$("key").value="";
  try{say("Loading...");await refresh();say("Workspace unlocked. Publishing is disabled.");}
  catch(err){admin="";say("Unlock failed: "+err.message);}
};
$("lock").onclick=()=>{admin="";ideas=[];drafts=[];queue=[];choices.clear();$("key").value="";render();say("Locked.");};
</script></body></html>"""


@router.get("/operations",response_class=HTMLResponse)
def operations():
    response=HTMLResponse(PAGE)
    response.headers["Cache-Control"]="no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["X-Frame-Options"]="DENY"
    response.headers["Content-Security-Policy"]=(
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'none'; form-action 'none'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    return response
