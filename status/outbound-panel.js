/* HELM Outbound panel (HELM-365). One file, two modes:
     OutboundPanel.mount(el, {mode:'summary'})  -> index.html card
     OutboundPanel.mount(el, {mode:'detail'})   -> manage.html card
   Reads outbound.json (written every 30 s by outbound_snapshot.py), polls every 15 s.
   State is computed in Python; this file only paints, plus ONE check of its own:
   WRITER_DEAD (generated_at older than 180 s), because a dead timer cannot report itself.
   Nothing here is green unless the snapshot says FRESH and the OLB says green. */
(function(){
'use strict';
var POLL_MS=15000, WRITER_DEAD_S=180;
var css='.ob{font-size:13px}.ob .obh{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-bottom:6px}'
+'.ob .pill{display:inline-block;padding:1px 8px;border-radius:10px;border:1px solid var(--bd,#30363d);font-size:12px}'
+'.ob .c-green{color:var(--grn,#3fb950);border-color:rgba(63,185,80,.5);background:rgba(63,185,80,.14)}'
+'.ob .c-yellow{color:var(--org,#d29922);border-color:rgba(210,153,34,.55);background:rgba(210,153,34,.14)}'
+'.ob .c-red{color:var(--red,#f85149);border-color:rgba(248,81,73,.55);background:rgba(248,81,73,.16)}'
+'.ob .c-grey{color:var(--mut,#8b949e);background:repeating-linear-gradient(135deg,rgba(139,148,158,.16) 0 4px,transparent 4px 8px)}'
+'.ob .c-nodata{color:var(--mut,#8b949e);background:none}'
+'.ob .c-err{color:#ff7b72;border:2px solid #8b1a1a;background:rgba(139,26,26,.18)}'
+'.ob .stale{opacity:.55}.ob .mut{color:var(--mut,#8b949e)}'
+'.ob table{width:100%;border-collapse:collapse;font-size:12px}.ob th{text-align:left;color:var(--mut,#8b949e);font-weight:normal}'
+'.ob td,.ob th{padding:2px 6px;border-top:1px solid var(--bd,#30363d)}.ob .chips{display:flex;gap:4px;flex-wrap:wrap}';
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function dash(v){return (v==null||v==='')?'-':esc(v)}
function hhmm(iso){if(!iso)return '-';var d=new Date(iso);return isNaN(d)?'-':d.toTimeString().slice(0,5)}
function ageTxt(s){if(s==null)return '-';if(s<90)return s+' s';if(s<5400)return Math.round(s/60)+' min';return (s/3600).toFixed(1)+' h'}
function stateCls(c){
  switch(c.panel_state){
    case 'SOURCE_ERROR': case 'WRITER_DEAD': return 'c-err';
    case 'NO_DATA': return 'c-nodata';
    case 'STALE': case 'IDLE': return 'c-grey';
    case 'FRESH': return 'c-'+({green:'green',yellow:'yellow',red:'red'}[c.worst_state]||'grey');
  } return 'c-grey';
}
function stateText(c){
  switch(c.panel_state){
    case 'FRESH': return 'fresh '+hhmm(c.newest_row_at);
    case 'STALE': return 'stale since '+hhmm(c.newest_row_at)+' ('+ageTxt(c.age_s)+')';
    case 'IDLE': return 'no run reporting since '+hhmm(c.newest_row_at);
    case 'NO_DATA': return 'no data: OLB has never reported';
    case 'SOURCE_ERROR': return 'source error: '+esc(c.error||'unknown');
    case 'WRITER_DEAD': return 'snapshot writer stopped; last data '+hhmm(c.newest_row_at)+' is unverified';
  } return esc(c.panel_state);
}
function headline(c){
  /* grey states never show the OLB colour as the headline; they are dimmed history */
  var w=(c.panel_state==='FRESH'&&c.worst_state)?c.worst_state.toUpperCase():(c.panel_state==='SOURCE_ERROR'?'ERROR':c.panel_state==='NO_DATA'?'NO DATA':c.panel_state==='WRITER_DEAD'?'WRITER DEAD':c.panel_state);
  return '<span class="pill '+stateCls(c)+'">'+esc(w)+'</span>';
}
function chip(d,dim){
  var cls='c-'+({green:'green',yellow:'yellow',red:'red'}[d.state]||'grey');
  var b=(d.breaker&&String(d.breaker).toLowerCase()!=='closed')?' '+esc(String(d.breaker).toUpperCase()):'';
  return '<span class="pill '+(dim?'c-grey':cls)+'" title="'+esc(d.reason||'')+'">'+esc(d.dest)+b+'</span>';
}
function qsum(c){return c.queued_sum?c.queued_sum.reduce(function(a,b){return a+(b||0)},0):null}
function dimmed(c){return c.panel_state==='STALE'||c.panel_state==='IDLE'||c.panel_state==='WRITER_DEAD'}

function summary(c){
  var h='<div class="obh">'+headline(c)+' <b>'+esc(c.label||c.client)+'</b> <span class="mut">'+stateText(c)+'</span>'
       +(qsum(c)!=null?' <span class="mut">queued '+qsum(c)+'</span>':'')+'</div>';
  if(c.dests){
    var ds=c.dests.slice(), bad=ds.filter(function(d){return d.state!=='green'}), ok=ds.filter(function(d){return d.state==='green'}).slice(0,4);
    h+='<div class="chips'+(dimmed(c)?' stale':'')+'">'+bad.concat(ok).map(function(d){return chip(d,dimmed(c))}).join('')+'</div>';
  }
  return h;
}
function detail(c){
  var h='<div class="obh">'+headline(c)+' <b>'+esc(c.label||c.client)+'</b> <span class="mut">job '+dash(c.job_id)+(c.job_label?' ('+esc(c.job_label)+')':'')
       +' - '+stateText(c)+'</span>'
       +(c.paid_usd_total!=null?' <span class="mut">paid $'+Number(c.paid_usd_total).toFixed(2)+'</span>':'')+'</div>';
  if(!c.dests) return h;
  var groups={};c.dests.forEach(function(d){var p=String(d.dest).split(':')[0];if(p===d.dest)p='global';(groups[p]=groups[p]||[]).push(d)});
  var order=['global','class','svc','engine','prov','paid'];
  Object.keys(groups).forEach(function(k){if(order.indexOf(k)<0)order.push(k)});
  var rows='';
  order.forEach(function(k){(groups[k]||[]).forEach(function(d){
    var q=(d.queued||[]).map(function(x){return x==null?'-':x}).join('/');
    var hp=d.http||{};
    rows+='<tr'+(dimmed(c)?' class="stale"':'')+'><td>'+esc(d.dest)+'</td><td>'+chip({dest:d.state.toUpperCase(),state:d.state,breaker:null},dimmed(c))+'</td>'
     +'<td>'+q+'</td><td>'+dash(d.inflight)+'/'+dash(d.concurrency)+'</td><td>'+dash(d.wait_p50_ms)+'/'+dash(d.wait_p95_ms)+'</td>'
     +'<td title="2xx/403/429/5xx/transport/challenge">'+[hp['2xx'],hp['403'],hp['429'],hp['5xx'],hp.transport_err,hp.challenge].map(dash).join('/')+'</td>'
     +'<td>'+dash(d.gap_s)+'</td><td>'+dash(d.breaker)+'</td><td>'+(d.hold_until?'until '+hhmm(d.hold_until):'-')+'</td>'
     +'<td>'+(k==='paid'&&d.paid_usd!=null?'$'+Number(d.paid_usd).toFixed(2):'-')+'</td><td class="mut">'+dash(d.reason)+'</td></tr>';
  })});
  return h+'<table><thead><tr><th>dest</th><th>state</th><th title="queued P1/P2/P3/P4">Q</th><th>infl/conc</th><th>wait p50/p95 ms</th><th>http</th><th>gap s</th><th>breaker</th><th>hold</th><th>paid</th><th>reason</th></tr></thead><tbody>'+rows+'</tbody></table>';
}
function paint(el,mode,snap,fetchErr){
  var body;
  if(fetchErr){
    body='<div class="obh"><span class="pill c-err">WRITER DEAD</span> <span class="mut">outbound.json unreadable: '+esc(fetchErr)+'</span></div>';
  } else if(snap.enabled===false){
    body='<div class="mut">Outbound panel: off</div>';
  } else {
    var age=snap.generated_at?Math.round((Date.now()-new Date(snap.generated_at).getTime())/1000):null;
    var dead=(age==null||isNaN(age)||age>WRITER_DEAD_S);
    var hdr=dead?'<div class="obh"><span class="pill c-err">WRITER DEAD</span> <span class="mut">snapshot writer stopped at '+hhmm(snap.generated_at)+'</span></div>':'';
    var cs=snap.clients;
    /* F-3 (review): a dead writer means every client row is unverified history. Repaint
       them as WRITER_DEAD (red outline, dimmed chips) so no green survives under the banner. */
    if(dead&&Array.isArray(cs))cs=cs.map(function(c){var d={};for(var k in c)d[k]=c[k];d.panel_state='WRITER_DEAD';return d});
    if(!Array.isArray(cs)||!cs.length){
      body=hdr+'<div class="mut">'+esc(snap.reason||'no sources')+'</div>';
    } else {
      body=hdr+cs.map(mode==='detail'?detail:summary).join(mode==='detail'?'<hr style="border:0;border-top:1px solid var(--bd,#30363d)">':'');
    }
    if(mode==='summary')body+='<div style="margin-top:6px"><a href="manage.html#outbound">details</a></div>';
  }
  el.innerHTML='<div class="ob">'+body+'</div>';
}
function mount(el,opts){
  if(!el)return;
  var mode=(opts&&opts.mode)||'summary';
  if(!document.getElementById('ob-css')){var s=document.createElement('style');s.id='ob-css';s.textContent=css;document.head.appendChild(s)}
  var box=document.createElement('div');box.className='ob mut';box.textContent='loading...';
  el.innerHTML='<h2>Outbound</h2>';el.appendChild(box);
  function tick(){
    fetch('outbound.json?t='+Date.now(),{cache:'no-store'}).then(function(r){
      if(!r.ok)throw new Error('HTTP '+r.status);return r.json()
    }).then(function(j){paint(box,mode,j,null)}).catch(function(e){
      try{paint(box,mode,null,e.message)}catch(_){}   /* a paint fault must not break the page */
    });
  }
  tick();setInterval(tick,POLL_MS);
}
window.OutboundPanel={mount:mount,_paint:paint};
})();
