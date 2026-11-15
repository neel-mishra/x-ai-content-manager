"""One page for ideas and editable drafts. No batch controls or publishing."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse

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
@media(max-width:720px){.layout{grid-template-columns:1fr}input[type=password]{min-width:0;width:100%}}
</style></head><body>
<header><div class="muted">AI TWITTER CONTENT MANAGER / @neelmishh</div><h1>Content Studio</h1>
<div class="muted">One workspace. Write, save, approve. Nothing is published automatically.</div></header>
<main>
<div class="bar"><input id="key" type="password" placeholder="X_ADMIN_KEY" autocomplete="off">
<button id="open">Open studio</button><button id="lock" class="secondary">Lock</button></div>
<div id="message" role="status" aria-live="polite"></div>
<div class="panel"><details id="ideas"><summary>Ideas <span id="ideaCount" class="muted"></span></summary><div id="ideaList"></div></details></div>
<div class="layout">
<section class="panel"><h2>Posts <span id="postCount" class="muted"></span></h2><div id="draftList"><p class="muted">Unlock to see your drafts.</p></div></section>
<section class="panel"><h2 id="title">Select a post</h2><div id="editor"><p class="muted">Edit and approve in this same workspace.</p></div></section>
</div>
</main><script>
"use strict";
let admin="",drafts=[],ideas=[],currentId=null,dirty=false;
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
 const results=await Promise.all([api("/api/dashboard/drafts"),api("/api/ops/ideas")]);
 drafts=results[0].drafts||[];ideas=results[1].ideas||[];
 currentId=preferId||currentId;
 if(!drafts.some(x=>x.id===currentId))currentId=drafts[0]?.id||null;
 dirty=false;render();
}
function render(){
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
 if(!d)return;
 const input=e("textarea");input.value=d.body;input.maxLength=4000;
 const canEdit=["review","draft"].includes(d.status);input.disabled=!canEdit;
 const count=e("div",undefined,"muted"),inline=e("div","","muted");
 inline.id="inline";
 const update=()=>{
    const v=input.value.trim(),countValue=v.length;
    const issues=[];
    if(countValue>280)issues.push((countValue-280)+" characters over limit");
    if(v.includes("\u2014"))issues.push("Remove em dash");
    count.textContent=countValue+" / 280 characters";
    inline.textContent=issues.join(" · ")||(canEdit?"Ready for your review":"");
    inline.className=issues.length?"error":"muted";
 };
 input.oninput=()=>{dirty=input.value.trim()!==d.body;update();};
 add(editor,input,count,inline);
 if(d.source_url){const a=e("a","Original research source");a.href=d.source_url;a.rel="noopener noreferrer";a.target="_blank";editor.appendChild(a);}
 const status=e("div","Status: "+d.status+" · version "+d.version,"muted");editor.appendChild(status);
 if(!canEdit){editor.appendChild(e("p",d.status==="approved"?"Approved and saved. Not published.":"This post is no longer editable.","good"));return;}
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
}
$("open").onclick=async()=>{
 const k=$("key").value.trim();if(!k){message("Enter your X_ADMIN_KEY.",true);return;}
 admin=k;$("key").value="";
 try{message("Loading...");await load();message("Studio ready.");}
 catch(err){admin="";message("Could not open studio: "+err.message,true);}
};
$("lock").onclick=()=>{admin="";drafts=[];ideas=[];currentId=null;dirty=false;$("key").value="";render();message("Locked.");};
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
