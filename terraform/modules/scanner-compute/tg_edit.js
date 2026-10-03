// Shared talkgroup edit dialog for /archive and /archive/talkgroups.
// platform-managed — terraform re-apply rewrites it.
(function(){
'use strict';
var TAGS=['Law Dispatch','Law Tac','Law Talk','Fire Dispatch','Fire-Tac','Fire-Talk','EMS Dispatch',
 'EMS-Tac','EMS-Talk','Hospital','Interop','Emergency Ops','Multi-Dispatch','Multi-Tac','Multi-Talk',
 'Public Works','Transportation','Schools','Security','Utilities','Corrections','Data','Other'];
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function api(path,opts){return fetch(path,opts).then(function(r){return r.json().then(function(d){
 if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d})})}
var css='#tgedit{background:var(--panel,#141518);color:var(--text,#e6e7ea);border:1px solid var(--line,#26282d);border-radius:10px;width:min(460px,94vw);padding:1rem}'+
 '#tgedit form{display:flex;flex-direction:column;gap:.5rem}#tgedit label{display:flex;flex-direction:column;gap:.2rem;font-size:.85rem;color:var(--dim,#9a9ea6)}'+
 '#tgedit input,#tgedit select,#tgedit textarea{font:inherit;font-size:16px;color:var(--text,#e6e7ea);background:var(--bg,#0b0c0e);border:1px solid var(--line,#26282d);border-radius:6px;padding:.4rem}'+
 '#tgedit .rr{color:var(--amber,#ffae3a);font-size:.75rem}#tgedit .warn{color:var(--amber,#ffae3a)}#tgedit .row{display:flex;gap:.5rem;flex-wrap:wrap}'+
 '#tgedit .row>label{flex:1}#tgedit .acts{display:flex;gap:.5rem;justify-content:flex-end;flex-wrap:wrap}'+
 '#tgedit button{font:inherit;padding:.45rem .9rem;border-radius:6px;border:1px solid var(--line,#26282d);background:var(--panel,#141518);color:var(--text,#e6e7ea)}'+
 '#tgedit button.primary{border-color:var(--accent,#5aa9ff);color:var(--accent,#5aa9ff)}#tgedit .err{color:var(--red,#ff5a4f);min-height:1.2em}';
function ensure(){
 var d=document.getElementById('tgedit');if(d)return d;
 var st=document.createElement('style');st.textContent=css;document.head.appendChild(st);
 d=document.createElement('dialog');d.id='tgedit';document.body.appendChild(d);return d}
function rrNote(cur,rr){return rr&&rr!==cur?'<span class="rr">RR: '+esc(rr)+'</span>':''}
function open(tgid,onSaved){
 var d=ensure();d.innerHTML='<p>loading '+esc(tgid)+'&hellip;</p>';if(!d.open)d.showModal();
 api('/api/archive/talkgroups/'+encodeURIComponent(tgid)).then(function(t){render(d,t,onSaved)})
  .catch(function(e){d.innerHTML='<p class="err">'+esc(e.message)+'</p><div class="acts"><button onclick="this.closest(\'dialog\').close()">close</button></div>'})}
function render(d,t,onSaved){
 var user=t.source==='user',inf=t.inferred||{},pre={},conf=100;
 // confidence default follows the prefill source (accept() uses rr=100, inferred=60)
 if(user){conf=t.confidence;pre={alpha_tag:t.alpha_tag,description:t.description,category:t.category,tag:t.tag,mode:t.mode,notes:t.notes}}
 else if(t.rr_alpha_tag){pre={alpha_tag:t.rr_alpha_tag,description:t.rr_description,category:t.rr_category,tag:t.rr_tag,mode:t.rr_mode}}
 else if(inf.alpha_tag){conf=60;pre={alpha_tag:String(inf.alpha_tag).replace(/\?$/,''),description:String(inf.description||'').replace(/ \(inferred\)$/,''),category:inf.category,tag:inf.tag}}
 else if(t.source==='rr'){pre={alpha_tag:t.label}}
 var v=function(k){return pre[k]||''};
 var tagOpts='<option value=""></option>'+TAGS.map(function(x){return'<option'+(x===v('tag')?' selected':'')+'>'+esc(x)+'</option>'}).join('');
 if(v('tag')&&TAGS.indexOf(v('tag'))<0)tagOpts+='<option selected>'+esc(v('tag'))+'</option>';
 var modes=['','D','DE','A'].map(function(m){return'<option'+(m===v('mode')?' selected':'')+'>'+m+'</option>'}).join('');
 d.innerHTML='<form method="dialog">'+
  '<strong>TG '+esc(t.tgid)+' &middot; 0x'+Number(t.tgid).toString(16)+'</strong>'+
  '<span style="color:var(--dim,#9a9ea6);font-size:.85rem">now: '+esc(t.label)+' ['+esc(t.source)+' '+esc(t.confidence)+'%]'+
  (inf.alpha_tag?' &middot; inferred: '+esc(inf.alpha_tag):'')+'</span>'+
  '<label>Alpha tag <span id="te-n"></span><input id="te-alpha" maxlength="32" required value="'+esc(v('alpha_tag'))+'">'+rrNote(v('alpha_tag'),t.rr_alpha_tag)+'</label>'+
  '<label>Description<input id="te-desc" maxlength="200" value="'+esc(v('description'))+'">'+rrNote(v('description'),t.rr_description)+'</label>'+
  '<label>Category<input id="te-cat" maxlength="100" value="'+esc(v('category'))+'">'+rrNote(v('category'),t.rr_category)+'</label>'+
  '<div class="row"><label>Tag<select id="te-tag">'+tagOpts+'</select>'+rrNote(v('tag'),t.rr_tag)+'</label>'+
  '<label>Mode<select id="te-mode">'+modes+'</select></label>'+
  '<label>Confidence<input id="te-conf" type="number" min="0" max="100" value="'+esc(conf)+'"></label></div>'+
  '<label>Notes<textarea id="te-notes" rows="2" maxlength="2000">'+esc(v('notes'))+'</textarea></label>'+
  '<div class="err" id="te-err"></div>'+
  '<div class="acts">'+(user?'<button type="button" id="te-rev">revert to '+(t.rr_alpha_tag?'RR':'inferred')+'</button>':'')+
  '<button type="button" id="te-cancel">cancel</button><button type="submit" class="primary" id="te-save">save</button></div></form>';
 var a=d.querySelector('#te-alpha'),n=d.querySelector('#te-n');
 function count(){var l=a.value.length;n.textContent=l+'/16';n.className=l>16?'warn':''}
 a.addEventListener('input',count);count();
 d.querySelector('#te-cancel').onclick=function(){d.close()};
 var rev=d.querySelector('#te-rev');
 if(rev)rev.onclick=function(){api('/api/archive/talkgroups/'+t.tgid+'/override',{method:'DELETE'})
  .then(function(r){d.close();if(onSaved)onSaved(r)}).catch(function(e){d.querySelector('#te-err').textContent=e.message})};
 d.querySelector('form').onsubmit=function(ev){ev.preventDefault();
  var body={alpha_tag:a.value,description:d.querySelector('#te-desc').value,category:d.querySelector('#te-cat').value,
   tag:d.querySelector('#te-tag').value,mode:d.querySelector('#te-mode').value,confidence:d.querySelector('#te-conf').value,
   notes:d.querySelector('#te-notes').value};
  d.querySelector('#te-save').disabled=true;
  api('/api/archive/talkgroups/'+t.tgid,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
   .then(function(r){d.close();if(onSaved)onSaved(r)})
   .catch(function(e){d.querySelector('#te-err').textContent=e.message;d.querySelector('#te-save').disabled=false})};
 a.focus()}
window.TgEdit={open:open,TAGS:TAGS,api:api,esc:esc};
})();
