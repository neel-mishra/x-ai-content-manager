"""One page for ideas, editable drafts, and operator telemetry. No batch controls or publishing."""
from __future__ import annotations

import psycopg
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app import x_api_repo
from app.approval_api import require_admin
from app.x_oauth import URL_POST_COST_USD, estimate_post_cost_usd

router = APIRouter()

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Neel Content Studio</title>
<style>
:root{font-family:Inter,system-ui,-apple-system,sans-serif;color-scheme:dark;background:#0c111a;color:#eaf1fa}
*{box-sizing:border-box}body{margin:0}header{border-bottom:1px solid #293545;padding:26px max(20px,calc((100vw - 1060px)/2))}
h1{margin:6px 0;font-size:25px}h2{font-size:17px;margin:0 0 14px}h3{font-size:15px;margin:8px 0}
p{line-height:1.5}.muted{font-size:13px;color:#9daec3}main{max-width:1060px;margin:26px auto;padding:0 20px}
.bar,.actions{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:12px 0}
button,input,textarea{font:inherit}button{border:0;background:#bcd8ff;color:#0b192d;padding:11px 15px;font-weight:650;border-radius:8px;cursor:pointer}
button:disabled{opacity:.4;cursor:not-allowed}.secondary{background:#263448;color:#eaf1fa}.ghost{background:transparent;border:1px solid #506078;color:#eaf1fa}
input[type=password]{padding:11px;background:#121c29;border:1px solid #40516a;border-radius:8px;color:white;min-width:290px}
.panel{border:1px solid #2c394b;background:#141d29;border-radius:12px;padding:20px;margin-bottom:16px}
.layout{display:grid;grid-template-columns:300px 1fr;gap:16px}.item{border:1px solid #334359;background:#1b2736;color:#f3f6fa;border-radius:9px;padding:14px;text-align:left;width:100%;margin:7px 0}
.item.current{border-color:#a5c8ff}.item small{display:block;color:#adbed2;margin-top:7px;font-size:12px}
textarea{display:block;width:100%;min-height:225px;resize:vertical;background:#0e1621;border:1px solid #455873;color:#f1f6fd;border-radius:10px;padding:15px;line-height:1.65}
a{color:#a9cbff;overflow-wrap:anywhere}.error{color:#ffbfac}.good{color:#a6e6c5}
#message,#inline{min-height:22px;font-size:14px;margin:13px 0}.idea{padding:12px 0;border-top:1px solid #314053}
details summary{cursor:pointer;font-weight:650}.label{display:inline-block;padding:4px 8px;background:#2c3a4d;border-radius:6px;font-size:12px}
.meta-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin:10px 0 0}
.cost-badge{font-weight:600;border:1px solid #40516a}.cost-badge.surcharge{background:#3b2e1a;color:#ffd599;border-color:#6b4e23}
.cost-badge.standard{background:#1f332b;color:#a6e6c5;border-color:#2e5445}
.metrics-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:10px}
.metrics-head h2{margin:0}.metrics-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.metric-card{border:1px solid #2b384a;background:#101824;border-radius:9px;padding:10px 12px}
.metric-card span{display:block;font-size:12px}.metric-card strong{display:block;font-size:20px;margin-top:4px}
@media(max-width:720px){.layout{grid-template-columns:1fr}.metrics-grid{grid-template-columns:repeat(2,minmax(0,1fr))}input[type=password]{min-width:0;width:100%}}
</style></head><body>
<header><div class="muted">AI TWITTER CONTENT MANAGER / @neelmishh</div><h1>Content Studio</h1>
<div class="muted">One workspace. Write, save, approve. Nothing is published automatically.</div></header>
<main>
<div class="bar"><input id="key" type="password" placeholder="X_ADMIN_KEY" autocomplete="off">
<button id="open">Open studio</button><button id="lock" class="secondary">Lock</button></div>
<div id="message" role="status" aria-live="polite"></div>
<section class="panel" id="metricsPanel">
<div class="metrics-head"><h2>Critic vs. Approval</h2><span id="metricsNote" class="muted">Unlock to load summary metrics.</span></div>
<div id="metricsSummary" class="metrics-grid">
<div class="metric-card"><span class="muted">Critic passed</span><strong id="metricCriticPassed">-</strong></div>
<div class="metric-card"><span class="muted">Approved without edit</span><strong id="metricApprovedClean">-</strong></div>
<div class="metric-card"><span class="muted">Approved after edit</span><strong id="metricApprovedEdited">-</strong></div>
<div class="metric-card"><span class="muted">Rejected</span><strong id="metricRejected">-</strong></div>
</div>
</section>
<div class="panel"><details id="ideas"><summary>Ideas <span id="ideaCount" class="muted"></span></summary><div id="ideaList"></div></details></div>
<div class="layout">
<section class="panel"><h2>Posts <span id="postCount" class="muted"></span></h2><div id="draftList"><p class="muted">Unlock to see your drafts.</p></div></section>
<section class="panel"><h2 id="title">Select a post</h2><div id="editor"><p class="muted">Edit and approve in this same workspace.</p><p class="muted">Estimated cost: <span id="costBadge" class="label cost-badge">Select a post</span></p></div></section>
</div>
</main><script>
"use strict";
let admin="",drafts=[],ideas=[],metrics=null,currentId=null,dirty=false,costTimer=null,costSeq=0;
const $=id=>document.getElementById(id);
const message=(s,error=false)=>{$("message").textContent=s;$("message").className=error?"error":"good";};
const e=(tag,value,cls)=>{const n=document.createElement(tag);if(value!==undefined)n.textContent=String(value);if(cls)n.className=cls;return n;};
const add=(parent,...children)=>{children.forEach(n=>parent.appendChild(n));return parent;};
async function api(url,method="GET",data){
 const response=await fetch(url,{method,headers:{"x-admin-key":admin,...(data?{"Content-Type":"application/json"}:{})},
  body:data?JSON.stringify(data):undefined,cache:"no-store",credentials:"omit"});
 let payload={};try{payload=await response.json();}catch(_){}
 if(!response.ok){let reason=payload.detail||response.status;
   if(typeof reason==="object")reason=[reason.error||"Request failed",...(reason.issues||[]),reason.stage?"stage="+reason.stage:"",reason.code?"code="+reason.code:"",reason.error_type?"type="+reason.error_type:"",reason.incident?"incident="+reason.incident:""].filter(Boolean).join(" | ");
   throw Error(String(reason));}
 return payload;
}
async function load(preferId){
 const results=await Promise.all([api("/api/dashboard/drafts"),api("/api/ops/ideas"),api("/api/ops/metrics")]);
 drafts=results[0].drafts||[];ideas=results[1].ideas||[];metrics=results[2]||null;
 currentId=preferId||currentId;
 if(!drafts.some(x=>x.id===currentId))currentId=drafts[0]?.id||null;
 dirty=false;render();
}
function renderMetrics(){
 if(!metrics){
   $("metricCriticPassed").textContent="-";
   $("metricApprovedClean").textContent="-";
   $("metricApprovedEdited").textContent="-";
   $("metricRejected").textContent="-";
   $("metricsNote").textContent="Unlock to load summary metrics.";
   return;
 }
 $("metricCriticPassed").textContent=String(metrics.critic_passed??0);
 $("metricApprovedClean").textContent=String(metrics.approved_without_edit??0);
 $("metricApprovedEdited").textContent=String(metrics.approved_after_edit??0);
 $("metricRejected").textContent=String(metrics.rejected??0);
 $("metricsNote").textContent="Total drafts: "+String(metrics.total_drafts??0)+" (critic evaluated: "+String(metrics.critic_total??0)+")";
}
function render(){
 if(costTimer){clearTimeout(costTimer);costTimer=null;}
 costSeq++;
 renderMetrics();
 $("postCount").textContent="("+drafts.length+")";$("ideaCount").textContent="("+ideas.length+")";
 const list=$("draftList");list.replaceChildren();
 if(!drafts.length)list.appendChild(e("p","No posts yet. Open Ideas and generate your first draft.","muted"));
 for(const d of drafts){
   const item=e("button",undefined,"item"+(d.id===currentId?" current":""));
   add(item,e("strong",d.title||"Untitled post"),e("small",(d.status==="review"?"Needs review":d.status)+" · "+d.character_count+" characters"));
   item.onclick=()=>{if(dirty&&!confirm("Discard unsaved changes?"))return;currentId=d.id;dirty=false;render();};
   list.appendChild(item);
 }
 const ideasRoot=$("ideaList");ideasRoot.replaceChildren();
 for(const idea of ideas){
   const node=e("div",undefined,"idea");
   add(node,e("strong",idea.title),e("p",idea.angle),e("div",idea.generation_state==="completed"?"Draft created":idea.generation_state,"muted"));
   if(idea.source_url){const a=e("a","Research source");a.href=idea.source_url;a.target="_blank";a.rel="noopener noreferrer";node.appendChild(a);}
   if(idea.generation_state==="not_started"){
     const btn=e("button","Generate draft","secondary");
     btn.onclick=async()=>{
       if(!confirm("Generate one draft with OpenCode Go? No post will publish."))return;
       btn.disabled=true;message("Generating draft...");
       try{
         if(idea.status!=="approved")await api("/api/ops/ideas/"+idea.id,"PATCH",{decision:"approved"});
         const result=await api("/api/editorial/generate","POST",{idea_id:idea.id});
         $("ideas").open=false;
         await load(result.draft_id);message("Draft generated. Edit it below.");
       }catch(err){message("Could not generate: "+err.message,true);btn.disabled=false;}
     };
     node.appendChild(add(e("div",undefined,"actions"),btn));
   }
   ideasRoot.appendChild(node);
 }
 const d=drafts.find(x=>x.id===currentId);
 const editor=$("editor");editor.replaceChildren();$("title").textContent=d?.title||"Select a post";
 if(!d){
   editor.appendChild(e("p","Edit and approve in this same workspace.","muted"));
   return;
 }
 const input=e("textarea");input.value=d.body;input.maxLength=4000;
 const canEdit=["review","draft"].includes(d.status);input.disabled=!canEdit;
 const metaRow=e("div",undefined,"meta-row");
 const count=e("div",undefined,"muted");
 const costBadge=e("span","Estimating cost...","label cost-badge");
 costBadge.id="costBadge";
 add(metaRow,count,costBadge);
 const inline=e("div","","muted");
 inline.id="inline";
 const applyCost=(res)=>{
   if(!costBadge.isConnected)return;
   const surcharge=Boolean(res.has_url);
   costBadge.textContent=res.label||(surcharge?"$0.20 link surcharge":"$0.015 standard");
   costBadge.className="label cost-badge "+(surcharge?"surcharge":"standard");
 };
 const refreshCost=async(text,seq)=>{
   if(!admin)return;
   try{
     const res=await api("/api/ops/publish-cost","POST",{text});
     if(seq!==costSeq||currentId!==d.id)return;
     applyCost(res);
   }catch(_){
     if(seq!==costSeq||currentId!==d.id||!costBadge.isConnected)return;
     costBadge.textContent="Cost unavailable";
     costBadge.className="label cost-badge muted";
   }
 };
 const scheduleCost=(immediate=false)=>{
   if(costTimer){clearTimeout(costTimer);costTimer=null;}
   const seq=++costSeq;
   const text=input.value.trim();
   if(immediate){refreshCost(text,seq);return;}
   costTimer=setTimeout(()=>{costTimer=null;refreshCost(text,seq);},250);
 };
 const update=()=>{
    const v=input.value.trim(),countValue=v.length;
    const issues=[];
    if(countValue>280)issues.push((countValue-280)+" characters over limit");
    if(v.includes("\u2014"))issues.push("Remove em dash");
    count.textContent=countValue+" / 280 characters";
    inline.textContent=issues.join(" · ")||(canEdit?"Ready for your review":"");
    inline.className=issues.length?"error":"muted";
 };
 input.oninput=()=>{dirty=input.value.trim()!==d.body;update();scheduleCost(false);};
 add(editor,input,metaRow,inline);
 if(d.source_url){const a=e("a","Original research source");a.href=d.source_url;a.rel="noopener noreferrer";a.target="_blank";editor.appendChild(a);}
 const status=e("div","Status: "+d.status+" · version "+d.version,"muted");editor.appendChild(status);
 if(!canEdit){
   editor.appendChild(e("p",d.status==="approved"?"Approved and saved. Not published.":"This post is no longer editable.","good"));
   update();scheduleCost(true);
   return;
 }
 const row=e("div",undefined,"actions");
 const save=e("button","Save draft","secondary"),approve=e("button","Approve post");
 const busy=b=>{save.disabled=b;approve.disabled=b;};
 async function submit(action){
   const value=input.value.trim();
   if(!value){inline.textContent="Post cannot be empty.";inline.className="error";return;}
   if(action==="approve"){
     const issues=[];
     if(value.length>280)issues.push("shorten to 280 characters");
     if(value.includes("\u2014"))issues.push("remove em dash");
     if(issues.length){inline.textContent="Before approval: "+issues.join(", ");inline.className="error";return;}
     if(!confirm("Approve this exact post? Confirm you've checked its facts, originality, and privacy. This will NOT publish to X."))return;
   }
   busy(true);inline.textContent=action==="save"?"Saving...":"Approving...";
   try{
     const result=await api("/api/workspace/drafts/"+d.id,"POST",{
       version:d.version,body:value,action,owner_confirmed:action==="approve"
     });
     // The write has succeeded at this point. Never label a failed screen
     // refresh as a failed database save.
     message(action==="save"?"Saved to Neon, version "+result.version+".":"Post approved. Nothing published.");
     dirty=false;
     try{await load(d.id);}
     catch(refreshError){
       inline.textContent="Saved successfully, but could not refresh this view: "+refreshError.message;
       inline.className="error";
       busy(false);
     }
   }catch(err){
     inline.textContent="Could not "+action+": "+err.message;
     inline.className="error";busy(false);
     message("Could not "+action+": "+err.message,true);
   }
 }
 save.onclick=()=>submit("save");approve.onclick=()=>submit("approve");
 add(row,save,approve);editor.appendChild(row);
 editor.appendChild(e("p","The writing rules run automatically. You don't need another dashboard or batch approval.","muted"));
 update();
 scheduleCost(true);
}
$("open").onclick=async()=>{
 const k=$("key").value.trim();if(!k){message("Enter your X_ADMIN_KEY.",true);return;}
 admin=k;$("key").value="";
 try{message("Loading...");await load();message("Studio ready.");}
 catch(err){admin="";message("Could not open studio: "+err.message,true);}
};
$("lock").onclick=()=>{if(costTimer){clearTimeout(costTimer);costTimer=null;}costSeq++;admin="";drafts=[];ideas=[];metrics=null;currentId=null;dirty=false;$("key").value="";render();message("Locked.");};
</script></body></html>"""


class PublishCostRequest(BaseModel):
    text: str = Field(default="", max_length=4000)


def _publish_cost_payload(text: str | None) -> dict:
    cost = estimate_post_cost_usd(text)
    has_url = cost >= URL_POST_COST_USD
    return {
        "estimated_cost_usd": cost,
        "has_url": has_url,
        "label": "$0.20 link surcharge" if has_url else "$0.015 standard",
        "published": False,
    }


@router.get("/operations", response_class=HTMLResponse)
def operations():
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


@router.get("/api/ops/publish-cost")
def publish_cost_get(
    text: str = Query(default="", max_length=4000),
    x_admin_key: str | None = Header(default=None),
):
    """Read-only publish cost estimate from query text; never publishes."""
    require_admin(x_admin_key)
    return _publish_cost_payload(text)


@router.post("/api/ops/publish-cost")
def publish_cost_post(
    payload: PublishCostRequest,
    x_admin_key: str | None = Header(default=None),
):
    """Read-only publish cost estimate from submitted draft text; never publishes."""
    require_admin(x_admin_key)
    return _publish_cost_payload(payload.text)


@router.get("/api/ops/metrics")
def operations_metrics(x_admin_key: str | None = Header(default=None)):
    """Read-only summary of voice critic outcomes vs. human approval decisions."""
    require_admin(x_admin_key)
    try:
        with x_api_repo.transaction() as conn:
            summary = conn.execute(
                "WITH combined AS ("
                "  SELECT "
                "    COALESCE(cf.draft_id, a.draft_id) AS draft_id, "
                "    cf.critic_passed, "
                "    COALESCE("
                "      cf.human_decision, "
                "      CASE "
                "        WHEN a.decision = 'rejected' THEN 'rejected' "
                "        WHEN a.decision = 'approved' AND a.draft_version > 1 THEN 'edited' "
                "        WHEN a.decision = 'approved' THEN 'approved' "
                "      END"
                "    ) AS effective_decision "
                "  FROM critic_feedback cf "
                "  FULL OUTER JOIN approvals a "
                "    ON a.draft_id = cf.draft_id AND a.draft_version = cf.draft_version"
                ") "
                "SELECT "
                "  COUNT(DISTINCT draft_id) FILTER (WHERE critic_passed IS TRUE) AS critic_passed, "
                "  COUNT(DISTINCT draft_id) FILTER (WHERE critic_passed IS NOT NULL) AS critic_total, "
                "  COUNT(DISTINCT draft_id) FILTER (WHERE effective_decision = 'approved') AS approved_without_edit, "
                "  COUNT(DISTINCT draft_id) FILTER (WHERE effective_decision = 'edited') AS approved_after_edit, "
                "  COUNT(DISTINCT draft_id) FILTER (WHERE effective_decision = 'rejected') AS rejected "
                "FROM combined"
            ).fetchone()
            draft_counts = conn.execute(
                "SELECT COUNT(*) AS total_drafts FROM drafts"
            ).fetchone()
    except (psycopg.Error, RuntimeError):
        raise HTTPException(
            status_code=503,
            detail="Operations metrics unavailable; apply migrations 009 and 012",
        )
    return {
        "critic_passed": int(summary["critic_passed"]),
        "critic_total": int(summary["critic_total"]),
        "approved_without_edit": int(summary["approved_without_edit"]),
        "approved_after_edit": int(summary["approved_after_edit"]),
        "rejected": int(summary["rejected"]),
        "total_drafts": int(draft_counts["total_drafts"]),
        "published": False,
    }
