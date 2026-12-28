"""The review page: one HTML document, no build step, no external requests. Text is always set
with textContent or .value, never innerHTML, so nothing a script or title says can run as markup."""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clipper review</title>
<style>
:root{--bg:#f6f5f2;--panel:#fff;--ink:#1c1b19;--mute:#6b6963;--line:#e3e1db;--accent:#1f6feb;--ok:#1a7f4b;--bad:#b42318;--warn:#9a6700;--warnbg:#fff4d6}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#141412;--panel:#1e1d1b;--ink:#ecebe7;--mute:#9d9a92;--line:#33312d;--accent:#6ea8fe;--ok:#4cc38a;--bad:#ff7b72;--warn:#e3b341;--warnbg:#3a3116}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;gap:16px;align-items:baseline;padding:14px 20px;border-bottom:1px solid var(--line);background:var(--panel)}
header h1{font-size:17px;margin:0}header span{color:var(--mute);font-size:13px}
main{display:grid;grid-template-columns:300px 1fr;gap:0;min-height:calc(100vh - 52px)}
aside{border-right:1px solid var(--line);background:var(--panel);overflow:auto}
.tabs{display:flex;border-bottom:1px solid var(--line)}
.tabs button{flex:1;padding:10px 4px;border:0;background:none;color:var(--mute);font:inherit;cursor:pointer;border-bottom:2px solid transparent}
.tabs button[aria-selected="true"]{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
.row{display:block;width:100%;text-align:left;padding:10px 14px;border:0;border-bottom:1px solid var(--line);background:none;color:inherit;font:inherit;cursor:pointer}
.row:hover,.row[aria-current="true"]{background:var(--bg)}.row small{display:block;color:var(--mute)}
.empty{padding:20px;color:var(--mute)}
section{padding:20px;display:grid;grid-template-columns:minmax(220px,300px) 1fr;gap:24px;align-items:start}
video{width:100%;aspect-ratio:9/16;background:#000;border-radius:10px}
label{display:block;font-size:12px;color:var(--mute);margin:12px 0 4px}
input,textarea{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--ink);font:inherit}
textarea{min-height:64px;resize:vertical}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}
button.act{padding:9px 16px;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--ink);font:inherit;cursor:pointer}
button.act:disabled{opacity:.5;cursor:wait}
button.ok{background:var(--ok);border-color:var(--ok);color:#fff}button.bad{background:var(--bad);border-color:var(--bad);color:#fff}button.pri{background:var(--accent);border-color:var(--accent);color:#fff}
.flag{background:var(--warnbg);color:var(--warn);padding:8px 10px;border-radius:8px;margin:6px 0;font-size:13px}
.credit{font-size:13px;color:var(--mute);margin:3px 0}
.msg{margin-top:12px;font-size:13px}.msg.err{color:var(--bad)}.msg.good{color:var(--ok)}
.pub{margin-top:20px;padding:14px;border:1px solid var(--line);border-radius:10px;background:var(--panel)}.pub select{padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--ink);font:inherit}
.chk{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--ink)}.chk input{width:auto}
.preview{white-space:pre-wrap;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;font:13px/1.4 ui-monospace,monospace;margin:10px 0 0}
h2{font-size:16px;margin:0 0 4px}.meta{color:var(--mute);font-size:13px}
@media (max-width:820px){main{grid-template-columns:1fr}aside{border-right:0;border-bottom:1px solid var(--line);max-height:220px}section{grid-template-columns:1fr;padding:16px}video{max-width:300px}}
</style>
</head>
<body>
<header><h1>Clipper review</h1><span id="counts"></span><span>Nothing leaves this computer until you click Upload on a clip you approved.</span></header>
<main>
<aside><div class="tabs" role="tablist" id="tabs"></div><div id="list"></div></aside>
<div id="detail"><div class="empty">Pick a clip.</div></div>
</main>
<script>
(function(){
var state={status:"pending",selected:null,clips:[]};
var $=function(id){return document.getElementById(id)};
function el(tag,props,kids){var e=document.createElement(tag);for(var k in (props||{})){if(k==="text")e.textContent=props[k];else if(k==="class")e.className=props[k];else e.setAttribute(k,props[k]);}(kids||[]).forEach(function(c){e.appendChild(c)});return e}
function api(path,opts){return fetch(path,opts).then(function(r){return r.json().then(function(b){if(!r.ok)throw new Error(b.detail||r.statusText);return b})})}
function post(path,body){return api(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})}

function renderTabs(counts){
  var tabs=$("tabs");tabs.textContent="";
  ["pending","approved","rejected"].forEach(function(s){
    var b=el("button",{role:"tab","aria-selected":String(state.status===s),text:s+" ("+(counts[s]||0)+")"});
    b.onclick=function(){state.status=s;state.selected=null;load()};tabs.appendChild(b)});
  $("counts").textContent=(counts.pending||0)+" waiting for you";
}
function load(){
  return api("/api/clips?status="+state.status).then(function(d){
    renderTabs(d.counts);state.clips=d.clips;var list=$("list");list.textContent="";
    if(!d.clips.length){list.appendChild(el("div",{class:"empty",text:"Nothing here."}));$("detail").textContent="";return}
    d.clips.forEach(function(c){
      var r=el("button",{class:"row","aria-current":String(c.id===state.selected)},[el("span",{text:c.title}),el("small",{text:"clip "+c.id+" · "+c.mode+" · "+c.duration+"s"})]);
      r.onclick=function(){state.selected=c.id;load()};list.appendChild(r)});
    if(state.selected===null||!d.clips.some(function(c){return c.id===state.selected}))state.selected=d.clips[0].id;
    return show(state.selected);
  });
}
function field(label,node){return el("div",{},[el("label",{text:label}),node])}
function visibilityBox(c,say,busy){
  var box=el("div",{class:"pub"},[el("h2",{text:"On YouTube"})]);
  var state=el("div",{class:"meta",text:"Checking visibility..."});box.appendChild(state);
  api("/api/clips/"+c.id+"/visibility").then(function(v){
    if(v.error){state.textContent=v.error;return}
    state.textContent="Visibility now: "+v.privacy;
    if(!v.can_manage){box.appendChild(el("div",{class:"flag",text:"To change it here, run `clipper auth youtube --manage` once (it asks Google for permission to edit your videos). Until then, change it in YouTube Studio."}));return}
    var sel=el("select",{});["private","unlisted","public"].forEach(function(p){sel.appendChild(el("option",{value:p,text:p}))});sel.value=v.privacy;
    var go=el("button",{class:"act pri",text:"Change visibility"});
    go.onclick=function(){if(sel.value===v.privacy){say("Already "+v.privacy+".");return}
      var ask=sel.value==="public"?"Make this video PUBLIC? Anyone can watch it right away.":"Change this video to "+sel.value+"?";
      if(!window.confirm(ask))return;busy(true);say("Changing...");
      post("/api/clips/"+c.id+"/visibility",{privacy:sel.value,confirm_public:sel.value==="public"}).then(function(){show(c.id).then(function(){var m=document.querySelector(".msg");if(m){m.textContent="Visibility is now "+sel.value;m.className="msg good"}})}).catch(function(e){say(e.message,"err");busy(false)})};
    box.appendChild(field("Change to",sel));box.appendChild(el("div",{class:"bar"},[go]));
  }).catch(function(e){state.textContent=e.message});
  return box;
}
function publishBox(c,say,busy){
  var box=el("div",{class:"pub"},[el("h2",{text:"Publish to YouTube"})]);
  var priv=el("select",{});["private","unlisted","public"].forEach(function(p){var o=el("option",{value:p,text:p});priv.appendChild(o)});priv.value=c.publish_privacy;
  var syn=el("input",{type:"checkbox"});syn.checked=c.publish_synthetic;
  var synRow=el("label",{class:"chk"},[syn,el("span",{text:" Mark as altered or synthetic content"})]);
  var preview=el("pre",{class:"preview"});preview.hidden=true;
  var go=el("button",{class:"act pri",text:"Upload to YouTube now"});go.hidden=true;
  var look=el("button",{class:"act",text:"Preview upload"});
  function body(dry){return {privacy:priv.value,synthetic:syn.checked,dry_run:dry,confirm_public:priv.value==="public"}}
  function reset(){preview.hidden=true;go.hidden=true}
  priv.onchange=reset;syn.onchange=reset;
  look.onclick=function(){busy(true);say("Checking...");post("/api/clips/"+c.id+"/publish",body(true)).then(function(r){
    var m=r.metadata,sn=m.snippet,st=m.status;
    preview.textContent="Title: "+sn.title+"\n\n"+sn.description+"\n\nVisibility: "+st.privacyStatus+"\nSynthetic flag: "+st.containsSyntheticMedia+"\nMade for kids: "+st.selfDeclaredMadeForKids;
    preview.hidden=false;go.hidden=false;say("Nothing has been sent yet. Read it, then upload if it is right.");busy(false)}).catch(function(e){say(e.message,"err");busy(false)})};
  go.onclick=function(){
    var ask=priv.value==="public"?"Upload this clip as PUBLIC? Anyone can watch it right away.":"Upload this clip to YouTube as "+priv.value+"?";
    if(!window.confirm(ask))return;
    busy(true);say("Uploading. This can take a minute, keep this tab open...");
    post("/api/clips/"+c.id+"/publish",body(false)).then(function(r){show(c.id).then(function(){var m=document.querySelector(".msg");if(m){m.textContent="Uploaded: "+r.url;m.className="msg good"}})}).catch(function(e){say(e.message,"err");busy(false)})};
  [el("div",{class:"meta",text:"Needs `clipper auth youtube` once. You see exactly what is sent before anything goes."}),field("Visibility",priv),synRow,el("div",{class:"bar"},[look,go]),preview].forEach(function(n){box.appendChild(n)});
  return box;
}
function show(id){
  return api("/api/clips/"+id).then(function(c){
    var d=$("detail");d.textContent="";
    var vid=el("video",{controls:"",src:"/media/"+c.id+".mp4#t=0.5",preload:"metadata",playsinline:""});
    var hook=el("textarea",{rows:"2"});hook.value=c.hook;
    var script=el("textarea",{rows:"4"});script.value=c.script;
    var title=el("input",{maxlength:"70"});title.value=c.title;
    var desc=el("textarea",{rows:"2"});desc.value=c.description;
    var tags=el("input");tags.value=c.hashtags.join(" ");
    var cards=el("textarea",{rows:"3"});cards.value=c.cards.join("\n");
    var note=el("input",{placeholder:"Optional note (why rejected, what to fix)"});note.value=c.note||"";
    var msg=el("div",{class:"msg"});
    function say(t,kind){msg.textContent=t;msg.className="msg "+(kind||"")}
    function busy(on){Array.prototype.forEach.call(d.querySelectorAll("button.act"),function(b){b.disabled=on})}
    function setStatus(s){busy(true);post("/api/clips/"+c.id+"/status",{status:s,note:note.value}).then(function(){load()}).catch(function(e){say(e.message,"err");busy(false)})}
    function save(){busy(true);say("Rendering again. This takes a little while...");
      post("/api/clips/"+c.id+"/edit",{hook:hook.value,script:script.value,title:title.value,description:desc.value,
        hashtags:tags.value.split(/[\s,]+/).filter(Boolean),cards:cards.value.split("\n").filter(function(x){return x.trim()})})
      .then(function(r){state.status="pending";state.selected=r.clip_id;load()}).catch(function(e){say(e.message,"err");busy(false)})}
    var ok=el("button",{class:"act ok",text:"Approve"});ok.onclick=function(){setStatus("approved")};
    var no=el("button",{class:"act bad",text:"Reject"});no.onclick=function(){setStatus("rejected")};
    var re=el("button",{class:"act pri",text:"Save edits and render again"});re.onclick=save;
    var back=el("button",{class:"act",text:"Back to pending"});back.onclick=function(){setStatus("pending")};
    var bar=el("div",{class:"bar"},[ok,no,re].concat(c.status==="pending"?[]:[back]));
    var info=el("div",{},[el("h2",{text:c.title}),el("div",{class:"meta",text:"clip "+c.id+" · "+c.status+" · "+c.mode+" · "+c.duration+"s · style "+(c.style_id||"default")+(c.topic?" · topic: "+c.topic:"")})]);
    if(c.uploaded){info.appendChild(el("div",{class:"meta",text:"uploaded: "+c.uploaded}))}
    c.flags.forEach(function(f){info.appendChild(el("div",{class:"flag",text:f}))});
    var left=el("div",{},[vid]);
    var pub=c.uploaded?visibilityBox(c,say,busy):(c.status==="approved"?publishBox(c,say,busy):null);
    var right=el("div",{},[info,field("Hook (first sentence, spoken)",hook),field("Script (the rest, one sentence per shot in montages)",script),
      field("Title",title),field("Description",desc),field("Hashtags",tags),field("On-screen cards, one per line (one per shot)",cards),
      field("Note",note),bar,msg].concat(pub?[pub]:[],[el("label",{text:"Footage and credits"})]));
    c.credits.forEach(function(k){right.appendChild(el("div",{class:"credit",text:k.kind+" "+k.asset_id+" · "+k.seconds+"s · "+k.credit+" · license "+k.license}))});
    d.appendChild(el("section",{},[left,right]));
  }).catch(function(e){$("detail").textContent="";$("detail").appendChild(el("div",{class:"empty",text:e.message}))});
}
load();
})();
</script>
</body>
</html>
"""
