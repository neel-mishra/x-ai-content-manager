"""Minimal owner-only dashboard served by the existing API. No third-party JS."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Editorial Review | Neel</title>
<style>
:root{color-scheme:dark;font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;background:#0c0f14;color:#ecf0f4}
*{box-sizing:border-box}body{margin:0}header{padding:26px max(24px,calc((100vw - 1100px)/2));border-bottom:1px solid #28303d}
h1{font-size:23px;margin:5px 0 7px}.sub{color:#96a5b5;font-size:13px}main{max-width:1100px;margin:28px auto;padding:0 22px}
.top{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:24px}
input,textarea,button{font:inherit}input[type=password]{background:#171d27;color:white;border:1px solid #435066;padding:12px;border-radius:9px;min-width:300px}
button{background:#e8f0ff;color:#111927;border:0;border-radius:8px;padding:10px 14px;font-weight:650;cursor:pointer}
button:disabled{opacity:.4;cursor:not-allowed}.secondary{background:#253144;color:#e7eef8}.danger{background:#472c33;color:#ffbdc8}
.layout{display:grid;grid-template-columns:300px 1fr;gap:18px}.panel{border:1px solid #293647;background:#141b25;border-radius:13px;padding:19px}
.items{display:flex;flex-direction:column;gap:10px}.item{display:block;text-align:left;width:100%;background:#1b2532;color:#f2f5f8;border:1px solid #303d50;padding:14px;border-radius:10px}
.item.selected{border-color:#98b9ef}.muted{color:#a0afbe;font-size:13px}.pill{display:inline-block;border-radius:999px;font-size:11px;padding:3px 9px;background:#334156;margin:6px 0}
textarea{display:block;min-height:190px;width:100%;resize:vertical;background:#0f151d;color:#f3f6f9;border:1px solid #3b4c60;border-radius:10px;padding:14px;line-height:1.65}
.controls{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0 24px}
h2{font-size:17px;margin:0 0 14px}h3{font-size:14px;margin:22px 0 9px}
label.check{display:flex;gap:8px;align-items:flex-start;margin:10px 0;color:#dce5ef;font-size:14px}
a{color:#a6c8fc;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0f151d;padding:14px;border-radius:8px;color:#c8d5e4;font-size:13px}
#message{margin:10px 0;color:#ddcf9e;min-height:20px}.warn{color:#ffbd96}
@media(max-width:770px){.layout{grid-template-columns:1fr}input[type=password]{min-width:0;width:100%}}
</style>
</head>
<body>
<header><div class="sub">AI TWITTER CONTENT MANAGER / @neelmishh</div><h1>Editorial approval</h1><div class="sub">Private review workspace · No publishing controls</div><p><a href="/operations">Open Content Operations: ideas, batch review, staging</a></p></header>
<main>
<div class="top">
<input id="key" type="password" placeholder="Paste X_ADMIN_KEY (not saved)" autocomplete="off">
<button id="connect">Unlock drafts</button><button id="clear" class="secondary">Lock</button>
<span class="muted">Key stays in this tab's memory. Never paste it into chat.</span>
</div>
<div id="message" role="status" aria-live="polite"></div>
<div class="layout">
<section class="panel"><h2>Draft queue</h2><div id="queue" class="items"><p class="muted">Unlock to load drafts.</p></div></section>
<section class="panel" id="editor"><h2>Select a draft</h2><p class="muted">Drafts remain private until you explicitly review them.</p></section>
</div>
</main>
<script>
"use strict";
let key = "", drafts = [], selected = null;
const $ = id => document.getElementById(id);
const message = value => { $("message").textContent = value; };
async function api(path, method="GET", data) {
  const response = await fetch(path, {
    method,
    headers: {"x-admin-key": key, ...(data ? {"Content-Type":"application/json"} : {})},
    body: data ? JSON.stringify(data) : undefined,
    cache:"no-store", credentials:"omit"
  });
  let payload = {};
  try {payload = await response.json();}catch(e){}
  if(!response.ok) {
    const detail = payload.detail;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail || response.status));
  }
  return payload;
}
function el(tag, text, className) {
  const n = document.createElement(tag);
  if(text !== undefined) n.textContent = String(text);
  if(className) n.className = className;
  return n;
}
function append(parent, ...nodes) { nodes.forEach(n => parent.appendChild(n));return parent; }
async function load() {
  const result = await api("/api/dashboard/drafts");
  drafts = result.drafts || [];
  renderQueue();
  if(selected) selected = drafts.find(d=>d.id === selected.id) || null;
  renderEditor();
}
function renderQueue() {
  const root = $("queue");root.replaceChildren();
  if(!drafts.length) {root.appendChild(el("p","No drafts yet.","muted"));return;}
  for(const d of drafts) {
    const item = el("button",undefined,"item"+(selected && selected.id===d.id?" selected":""));
    item.type="button";
    append(item, el("div",d.title || "Untitled idea"),el("span",d.status+" · v"+d.version+" · "+d.character_count+" chars","pill"));
    item.addEventListener("click",()=>{selected=d;renderQueue();renderEditor();});
    root.appendChild(item);
  }
}
function addReview(section, label, checked=false) {
  const row=el("label",undefined,"check"), check=document.createElement("input");
  check.type="checkbox";check.checked=checked;
  append(row,check,el("span",label));section.appendChild(row);
  return check;
}
function renderEditor() {
  const root=$("editor");root.replaceChildren();
  if(!selected){append(root,el("h2","Select a draft"),el("p","Choose an item from the queue.","muted"));return;}
  const d=selected;
  append(root,el("h2",d.title||"Draft"),el("div","Status: "+d.status+" · Version "+d.version,"muted"));
  if(d.source_url){const link=el("a","View original research source");link.href=d.source_url;link.target="_blank";link.rel="noopener noreferrer";root.appendChild(link);}
  const input=el("textarea");input.value=d.body;input.maxLength=4000;
  input.disabled=!["review","draft"].includes(d.status);
  const count=el("span","", "muted");
  const updateCount=()=>{const value=input.value.trim(),n=value.length,hasEmDash=value.includes("\u2014");count.textContent=n+" characters"+(n>280?" · above 280-character target":"")+(hasEmDash?" · BLOCKED: em dash prohibited":"");count.className=(n>280||hasEmDash)?"warn":"muted";};
  input.addEventListener("input",updateCount);
  append(root,el("h3","Draft text"),input);
  const editRow=el("div",undefined,"controls");
  const save=el("button","Save revision","secondary");save.disabled=input.disabled;
  save.addEventListener("click",async()=>{
    save.disabled=true;
    try{
      await api("/api/dashboard/drafts/"+d.id,"PATCH",{version:d.version,body:input.value});
      message("New revision saved. Review confirmations were reset.");
      await load();
    }catch(e){message("Edit failed: "+e.message);save.disabled=false;}
  });
  append(editRow,count,save);root.appendChild(editRow);updateCount();
  if(d.rationale){append(root,el("h3","Model rationale"),el("pre",d.rationale));}
  const notes=[...(d.factual_checks || []).map(x=>"Evidence: "+x),...(d.privacy_flags || []).map(x=>"Privacy: "+x)];
  if(d.evidence_status)notes.push("Idea evidence status: "+d.evidence_status);
  if(d.privacy_review_required)notes.push("Privacy approval required by source idea.");
  append(root,el("h3","Review notes"),el("pre",notes.length?notes.join("\n\n"):"No automatic flags. Human review is still required."));
  const lint = d.style_check;
  if(lint){
    const issues = [
      ...(lint.blocking || []).map(x=>"BLOCK: "+x),
      ...(lint.warnings || []).map(x=>"Review: "+x),
      ...(lint.manual_review_required || []).map(x=>"Human check: "+x)
    ];
    append(root,el("h3","Neel voice · style review"),
      el("div","Rules revision: "+lint.style_revision+" · "+(lint.passes_mechanical_checks?"Mechanical checks passed":"Editing required"),"muted"),
      el("pre",issues.join("\\n\\n") || "No automatic findings."));
  }
  if(["review","draft"].includes(d.status)){
    const gate=el("div");
    const evidence=addReview(gate,"I've checked every factual claim and its supporting evidence.");
    const privacy=addReview(gate,"I've checked privacy, confidentiality, and employer-sensitive details.");
    const originality=addReview(gate,"I've confirmed this is original wording and suitable for my X account.");
    root.appendChild(gate);
    const buttons=el("div",undefined,"controls");
    const approve=el("button","Approve version "+d.version);
    const reject=el("button","Reject draft","danger");
    const decide=async(decision)=>{
      if(input.value.trim()!==d.body){message("Save or discard unsaved edits before deciding.");return;}
      if(decision==="approved" && (!evidence.checked||!privacy.checked||!originality.checked)){
        message("Confirm all three reviews before approval.");return;
      }
      if(decision==="approved" && d.body.length>280){message("Edit draft to 280 characters or fewer first.");return;}
      if(!window.confirm("Record "+decision+" for this exact version? This does NOT publish to X."))return;
      approve.disabled=true;reject.disabled=true;
      try{
        await api("/api/dashboard/drafts/"+d.id+"/decision","POST",{
          version:d.version,decision,evidence_reviewed:evidence.checked,
          privacy_reviewed:privacy.checked,originality_reviewed:originality.checked
        });
        message("Decision saved: "+decision+". Nothing was published.");
        await load();
      }catch(e){message("Decision failed: "+e.message);approve.disabled=false;reject.disabled=false;}
    };
    approve.addEventListener("click",()=>decide("approved"));
    reject.addEventListener("click",()=>decide("rejected"));
    append(buttons,approve,reject);root.appendChild(buttons);
  }
  if(["review","draft"].includes(d.status) && d.kind==="post"){
    const section=el("div");
    append(section,el("h3","AI voice critic"),el("p","A separate OpenCode Go review of this exact version. Runs only on request; may consume inference allowance. Never edits automatically.","muted"));
    const run=el("button","Run AI voice critique","secondary");
    const report=el("div");
    const showCritique=(data)=>{
      report.replaceChildren();
      if(data.state==="not_run"){append(report,el("p","No AI critique for this version yet.","muted"));return;}
      if(data.state!=="completed"){
        append(report,el("p","Critique state: "+data.state+(data.failure_reason?" ("+data.failure_reason+")":""),"warn"));return;
      }
      const v=data.evaluation||{};
      append(report,el("p","Assessment: "+(v.verdict||"review"),"muted"));
      append(report,el("pre",
        "Strengths:\\n"+(v.strengths||[]).map(x=>"• "+x).join("\\n")
        +"\\n\\nIssues:\\n"+(v.issues||[]).map(x=>"• "+x).join("\\n")
        +"\\n\\nRationale:\\n"+(v.explanation||"")));
      append(report,el("h3","Suggested revision (not saved)"),el("pre",v.suggested_revision||""));
      if(v.suggestion_style_check){
        const findings=v.suggestion_style_check;
        append(report,el("p",findings.passes_mechanical_checks?
          "Suggested revision passes mechanical checks. Human review still required.":
          "Suggested revision needs edits: "+(findings.blocking||[]).join("; "),"muted"));
      }
      const use=el("button","Copy suggestion into editor","secondary");
      use.addEventListener("click",()=>{
        if(selected?.id!==d.id||selected?.version!==d.version){
          message("Draft changed. Reload before using this suggestion.");return;
        }
        input.value=v.suggested_revision||"";updateCount();
        message("Suggestion copied into editor but NOT saved. Review and click Save revision if you want to keep it.");
      });
      report.appendChild(use);
    };
    run.addEventListener("click",async()=>{
      if(!window.confirm("Run one paid OpenCode Go voice critique for version "+d.version+"? This will not publish or edit the draft."))return;
      run.disabled=true;
      try{
        const result=await api("/api/dashboard/drafts/"+d.id+"/voice-critique","POST");
        showCritique(result);message("AI critique saved for draft version "+d.version+". Nothing was published.");
      }catch(e){message("Critique failed: "+e.message);run.disabled=false;}
    });
    append(section,run,report);root.appendChild(section);
    api("/api/dashboard/drafts/"+d.id+"/voice-critique").then(data=>{
      if(selected?.id===d.id&&selected?.version===d.version){
        showCritique(data);
        if(data.state!=="not_run")run.disabled=true;
      }
    }).catch(e=>message("Critique history unavailable: "+e.message));
  }
  const history=el("button","Show revision history","secondary");
  history.addEventListener("click",async()=>{
    try{
      const result=await api("/api/dashboard/drafts/"+d.id+"/history");
      const panel=el("pre",(result.revisions||[]).map(r=>"Version "+r.version+" · "+r.recorded_at+"\n"+r.body).join("\n\n---\n\n")||"No revisions recorded");
      history.replaceWith(panel);
    }catch(e){message("History unavailable: "+e.message);}
  });
  root.appendChild(history);
}
$("connect").addEventListener("click",async()=>{
  const supplied=$("key").value.trim();
  if(!supplied){message("Enter the existing X_ADMIN_KEY.");return;}
  key=supplied;$("key").value="";
  try{message("Loading drafts…");await load();message("Drafts loaded. Nothing published.");}
  catch(e){key="";message("Unable to unlock: "+e.message);}
});
$("clear").addEventListener("click",()=>{
  key="";drafts=[];selected=null;$("key").value="";
  $("queue").replaceChildren(el("p","Locked.","muted"));renderEditor();message("Locked.");
});
</script></body></html>"""


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    response = HTMLResponse(PAGE)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'none'; form-action 'none'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    return response
