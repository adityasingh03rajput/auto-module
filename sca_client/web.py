"""HTTP server: /send client page, /console relay page, action + cloud API."""

import html as _html
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from . import state
from .state import BridgeError, VERSION
from .util import log
from .crypto import cloud_make, norm_code, ses_display
from .cloud import (BROKERS, cloud_ask, cloud_cancel_job, publish_frame, pair_with_code, create_new_code,
                    session_login, session_logout, session_ping, drain_ui, drain_results,
                    start_keepalive)
from .desktop import dispatch_call, do_status


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


def send_result_page(sent, reply, error):
    if error:
        mid = "<h2 style='color:#fca5a5'>Could not send</h2><p>" + _esc(error) + "</p>"
    else:
        mid = "<h2 style='color:#5eead4'>Chloe replied</h2><div class='reply'>" + _esc(reply) + "</div>"
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Sent to Chloe</title><style>body{margin:0;font-family:system-ui,sans-serif;background:#0b0f14;color:#e6eaf0;padding:20px}"
            ".box{max-width:760px;margin:0 auto}h1{font-size:20px}"
            ".sent{white-space:pre-wrap;background:#101720;border:1px solid #28334a;border-radius:10px;padding:12px 14px;margin:12px 0}"
            ".reply{white-space:pre-wrap;background:#0d1f1a;border:1px solid #24503f;border-radius:10px;padding:12px 14px;font-size:16px;line-height:1.55}"
            "a.btn{display:inline-block;margin-top:14px;background:#0f766e;color:#fff;text-decoration:none;font-weight:700;border-radius:10px;padding:10px 18px}</style></head><body><div class='box'>"
            "<h1>You sent to Chloe</h1><div class='sent'>" + _esc(sent) + "</div>" + mid +
            "<p><a class='btn' href='/send'>Write another message</a></p></div></body></html>")


def origin_allowed(origin):
    if not origin:
        return True  # local tools / curl without an Origin header
    if origin in ("https://perchance.org", "http://perchance.org", "null"):
        return True
    if origin.endswith(".perchance.org"):
        return True
    return origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")


CONSOLE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Desktop Bridge Console</title>
<style>body{margin:0;font-family:system-ui,sans-serif;background:#0b0f14;color:#e6eaf0;display:flex;flex-direction:column;height:100vh}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:10px;background:#101720;border-bottom:1px solid #24503f}
.bar input{background:#1c2431;color:#e6eaf0;border:1px solid #2b3648;border-radius:8px;padding:8px 10px;font-size:13px}
.bar button{background:#1c2431;color:#e6eaf0;border:1px solid #2b3648;border-radius:8px;padding:8px 12px;cursor:pointer}
.bar button:hover{background:#243044} h1{font-size:15px;margin:0 6px 0 0}
#log{font-size:12px;color:#9fb4c8;padding:6px 10px;max-height:120px;overflow:auto}
#frame{flex:1;width:100%;border:0;background:#fff} #shot{max-width:240px;border:1px solid #2b3648;border-radius:8px}</style></head>
<body>
<div class="bar"><h1>Desktop Bridge Console</h1>
<input id="tok" type="password" placeholder="Bridge token" size="26">
<input id="gen" type="text" placeholder="Generator name (perchance.org/NAME)" size="30">
<button id="loadBtn" type="button">Load Chloe</button>
<button id="shotBtn" type="button">Test: desktop screenshot</button>
<button id="aiBtn" type="button">Test AI backend</button>
<img id="shot" hidden alt="Desktop screenshot test">
</div>
<div id="log"></div>
<iframe id="frame" title="Chloe (embedded generator)"></iframe>
<script>
var tok=document.getElementById('tok'), gen=document.getElementById('gen'), logEl=document.getElementById('log'), frame=document.getElementById('frame');
function log(m){ var d=document.createElement('div'); d.textContent=new Date().toLocaleTimeString()+'  '+m; logEl.prepend(d); }
try{ tok.value=localStorage.getItem('bridgeToken')||''; }catch(e){}
gen.value=new URLSearchParams(location.search).get('gen')||localStorage.getItem('bridgeGen')||'__GEN__';
tok.addEventListener('change',function(){ try{ localStorage.setItem('bridgeToken',tok.value); }catch(e){} });
function embed(){ var n=gen.value.trim(); if(!n){ log('Enter the generator name first (the NAME in perchance.org/NAME).'); return; } try{ localStorage.setItem('bridgeGen',n); localStorage.setItem('bridgeToken',tok.value); }catch(e){} frame.src='https://null.perchance.org/'+encodeURIComponent(n); log('Loading Chloe ('+n+') in the frame below...'); }
document.getElementById('loadBtn').addEventListener('click',embed);
document.getElementById('aiBtn').addEventListener('click',function(){ try{ frame.contentWindow.postMessage({type:'screenAgent:ai-test'},'*'); log('Asking embedded Chloe to test the AI backend...'); }catch(e){ log('No Chloe frame yet - click Load Chloe first.'); } });
window.addEventListener('message',function(ev){
  var o=String(ev.origin||'');
  if(o.indexOf('.perchance.org')<0&&o!=='https://perchance.org') return;
  var d=ev.data||{};
  if(d.type==='screenAgent:bridge-hello'){ try{ ev.source.postMessage({type:'screenAgent:bridge-hello-ack'},o); }catch(e){} log('Chloe is embedded - bridge relay ready. Ask her to screenshot/click your desktop. Testing AI backend...'); try{ ev.source.postMessage({type:'screenAgent:ai-test'},o); }catch(e){} return; }
  if(d.type==='screenAgent:ai-result'){ log(d.ok?('AI backend OK -> '+d.text):('AI backend FAILED -> '+d.error)); return; }
  if(d.type!=='screenAgent:bridge-request') return;
  var id=d.id, path=String(d.path||'/status').replace(/^\//,'');
  function reply(ok,data,error){ try{ ev.source.postMessage({type:'screenAgent:bridge-result',id:id,ok:ok,data:data||null,error:error||null},o); }catch(e){} }
  fetch('/'+path,{method:d.body?'POST':'GET',headers:{'Content-Type':'application/json','Authorization':'Bearer '+tok.value.trim()},body:d.body?JSON.stringify(d.body):undefined})
    .then(function(r){ return r.json().catch(function(){return null;}).then(function(data){ log(path+' -> HTTP '+r.status); reply(r.ok&&!!data&&data.ok!==false,data,(data&&(data.error||data.detail))||('HTTP '+r.status)); }); })
    .catch(function(e){ log(path+' -> FAILED '+e.message); reply(false,null,String(e.message||e)); });
});
document.getElementById('shotBtn').addEventListener('click',function(){
  fetch('/screenshot',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+tok.value.trim()},body:'{}'})
    .then(function(r){ return r.json(); })
    .then(function(data){ if(data&&data.image){ var im=document.getElementById('shot'); im.src=data.image; im.hidden=false; log('Screenshot OK: '+data.width+'x'+data.height); } else log('Screenshot failed: '+((data&&data.error)||'no image')); })
    .catch(function(e){ log('Screenshot failed: '+e.message); });
});
frame.src='/send'; log('Client UI (/send) loaded below. Enter a generator name + Load Chloe to embed the controller instead.');
</script>
</body></html>
"""


# Type-and-send page (served at /send): license login + chat + screen share +
# talk. The client pairs with one license key; the controller page is the
# brain (Perchance AI). Everything here talks to the local bridge, which
# relays over MQTT.
SEND_HTML = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chloe — PC client</title>
<style>
:root{--bg:#0a0e15;--panel:#111827;--panel2:#0d1420;--line:#1f2c42;--line2:#182438;--text:#e8edf5;--mut:#8b9bb4;--dim:#5d6f8a;--teal:#14b8a6;--teal2:#0f766e;--green:#34d399;--red:#f87171;--amber:#fbbf24}
*{box-sizing:border-box}
body{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:radial-gradient(1200px 600px at 70% -10%,#10233a 0%,var(--bg) 55%);color:var(--text);min-height:100vh}
button{font-family:inherit}
/* ---------- login gate ---------- */
#cliLogin{position:fixed;inset:0;z-index:50;background:radial-gradient(900px 500px at 50% -10%,#123047 0%,#0a0e15 60%);display:flex;align-items:center;justify-content:center;padding:20px}
#cliLogin[hidden]{display:none}
#cliLogin .card{background:rgba(17,24,39,.92);border:1px solid #1f4a44;border-radius:20px;padding:34px 30px;width:min(400px,94vw);box-shadow:0 24px 80px rgba(0,0,0,.55);backdrop-filter:blur(6px)}
#cliLogin .brand{display:flex;align-items:center;gap:12px;margin-bottom:6px}
#cliLogin .logo{width:40px;height:40px;border-radius:12px;background:linear-gradient(135deg,#14b8a6,#0f766e);display:flex;align-items:center;justify-content:center;font-size:20px;box-shadow:0 4px 18px rgba(20,184,166,.35)}
#cliLogin h2{margin:0;font-size:21px;letter-spacing:-.01em}
#cliLogin p{color:var(--mut);font-size:13.5px;line-height:1.55;margin:6px 0 4px}
#cliLogin label{display:block;font-size:11px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);margin:16px 0 6px}
#cliLogin input{width:100%;background:#0a0f18;color:var(--text);border:1px solid var(--line);border-radius:11px;padding:13px 15px;font-size:16px;letter-spacing:.08em;font-family:ui-monospace,monospace}
#cliLogin input:focus{outline:2px solid var(--teal);outline-offset:-1px;border-color:var(--teal)}
#cliLogin button{width:100%;margin-top:20px;background:linear-gradient(135deg,#14b8a6,#0f766e);color:#fff;border:0;border-radius:11px;padding:13px;font-size:15px;font-weight:800;cursor:pointer;letter-spacing:.02em;transition:filter .15s,transform .05s}
#cliLogin button:hover{filter:brightness(1.12)}
#cliLogin button:active{transform:scale(.985)}
#cliLogin button:disabled{opacity:.55;cursor:wait}
#cliLogin .err{color:#fca5a5;font-size:12.5px;margin-top:10px;min-height:16px}
#cliLogin .fine{color:var(--dim);font-size:11.5px;margin-top:14px;text-align:center;line-height:1.5}
/* ---------- app ---------- */
.wrap{max-width:840px;margin:0 auto;padding:26px 18px 60px}
header.top{display:flex;align-items:center;gap:14px;margin-bottom:18px}
header.top .logo{width:44px;height:44px;border-radius:13px;background:linear-gradient(135deg,#14b8a6,#0f766e);display:flex;align-items:center;justify-content:center;font-size:22px;flex-shrink:0;box-shadow:0 6px 20px rgba(20,184,166,.3)}
header.top h1{margin:0;font-size:21px;letter-spacing:-.01em}
header.top p{margin:2px 0 0;color:var(--mut);font-size:13px}
.sessbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;background:var(--panel);border:1px solid #14453d;border-radius:13px;padding:10px 15px;margin-bottom:14px;font-size:13px}
.sessbar[hidden]{display:none}
.sessbar .pill{background:#0d2b22;color:#6ee7b7;border:1px solid #134e4a;border-radius:999px;padding:3px 11px;font-weight:800;font-size:11px;letter-spacing:.04em}
.sessbar .pill.off{background:#2a1215;color:#fca5a5;border-color:#4a1d24}
.sessbar .hint{color:var(--mut)}
.sessbar .tbtn{margin-left:auto}
.note{border-radius:12px;padding:11px 14px;font-size:13px;line-height:1.5;margin-bottom:12px}
.note.warn{background:#2a1215;border:1px solid #4a1d24;color:#fecaca}
.note.ok{background:#0d2b22;border:1px solid #134e4a;color:#a7f3d0}
.created{background:var(--panel);border:1.5px solid var(--teal2);border-radius:13px;padding:16px;text-align:center;font-size:14px;margin-bottom:12px;line-height:1.6}
.created b{font-size:26px;letter-spacing:.1em;font-family:ui-monospace,monospace;color:#5eead4;display:block;margin:4px 0}
.pairbox{background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:14px 16px;margin-bottom:12px}
.pairbox label{color:#c3cede;font-size:13.5px;display:block;margin-bottom:8px;line-height:1.5}
.pairbox input{width:100%;background:#0a0f18;color:var(--text);border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-size:16px;letter-spacing:.08em;font-family:ui-monospace,monospace}
.pairbox button{margin-top:10px}
/* ---------- sdui ---------- */
#sdui .card{background:var(--panel);border:1.5px solid var(--teal2);border-radius:14px;padding:14px 16px;margin:12px 0;box-shadow:0 8px 30px rgba(15,118,110,.12)}
#sdui .ttl{font-weight:800;margin-bottom:8px;font-size:14.5px}
#sdui button{margin:6px 8px 0 0}
#sdui input{width:100%;background:#0a0f18;color:var(--text);border:1px solid var(--line);border-radius:9px;padding:11px 13px;font-size:15px;margin-top:8px}
#sdui p{margin:4px 0;color:#c3cede;font-size:14px;line-height:1.5}
/* ---------- toolbar ---------- */
.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin:4px 0 12px;align-items:center}
.tbtn{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:10px;padding:9px 15px;font-size:13.5px;font-weight:650;cursor:pointer;display:inline-flex;gap:7px;align-items:center;transition:border-color .15s,background .15s}
.tbtn:hover{border-color:#31456b;background:#16203a}
.tbtn.on{background:var(--teal2);border-color:var(--teal2);color:#fff}
.tbtn labelchk{display:inline-flex;gap:6px;align-items:center}
.tbtn input[type=checkbox]{accent-color:var(--teal);width:15px;height:15px}
#vid{width:100%;max-height:320px;background:#000;border-radius:13px;border:1px solid var(--line);display:block}
#vid[hidden]{display:none}
/* ---------- chat ---------- */
#chatlog{display:flex;flex-direction:column;gap:10px;margin:6px 0 14px;max-height:52vh;min-height:220px;overflow-y:auto;padding:6px 4px}
.msg{max-width:88%;border-radius:15px;padding:11px 14px;font-size:14.5px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere;box-shadow:0 2px 10px rgba(0,0,0,.25)}
.msg .who{font-size:10px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;opacity:.7;margin-bottom:4px;display:flex;justify-content:space-between;gap:12px}
.msg .who .tm{opacity:.65;font-weight:600;letter-spacing:0;text-transform:none}
.msg.user{align-self:flex-end;background:linear-gradient(135deg,#0f766e,#115e59);color:#fff;border-bottom-right-radius:5px}
.msg.user .who{color:#99f6e4}
.msg.agent{align-self:flex-start;background:var(--panel);border:1px solid var(--line);border-bottom-left-radius:5px}
.msg.agent .who{color:#5eead4}
.msg.sys{align-self:center;background:transparent;border:1px dashed var(--line);color:var(--mut);font-size:12px;padding:7px 13px;border-radius:999px;box-shadow:none}
.msg.sys .who{display:none}
/* ---------- composer ---------- */
.composer{display:flex;gap:10px;align-items:flex-end;background:var(--panel);border:1px solid var(--line);border-radius:15px;padding:10px}
.composer:focus-within{border-color:var(--teal)}
.composer textarea{flex:1;min-width:0;background:transparent;border:0;color:var(--text);resize:none;font-size:15px;line-height:1.5;font-family:inherit;padding:8px 6px;max-height:160px}
.composer textarea:focus{outline:none}
.composer textarea::placeholder{color:var(--dim)}
.composer button{background:linear-gradient(135deg,#14b8a6,#0f766e);color:#fff;border:0;border-radius:11px;padding:12px 22px;font-size:14.5px;font-weight:800;cursor:pointer;flex-shrink:0}
.composer button:hover{filter:brightness(1.12)}
.composer button:disabled{opacity:.5;cursor:wait}
#statusLine{color:var(--mut);font-size:12.5px;display:block;margin-top:8px;min-height:16px}
footer.fine{color:var(--dim);font-size:11.5px;line-height:1.6;margin-top:16px}
@media(max-width:640px){.wrap{padding:16px 12px 48px}.msg{max-width:96%}header.top h1{font-size:18px}}
</style>
<noscript><style>#cliLogin{display:none!important}#mainBox{display:block!important}</style></noscript>
</head>
<body>
<div id="cliLogin">
  <div class="card">
    <div class="brand"><div class="logo">◉</div><h2>Chloe — PC client</h2></div>
    <p>Paste the license key and the server URL from your controller dashboard to start a session on this PC.</p>
    <form id="cliLoginForm" method="post" action="/login">
      <label for="cliLicense">License key</label>
      <input id="cliLicense" name="license" type="text" placeholder="XXXX-XXXX-XXXX" autocomplete="off" required>
      <label for="cliServer">Server URL</label>
      <input id="cliServer" name="server" type="text" placeholder="mqtts://broker.emqx.io:8883" value="mqtts://broker.emqx.io:8883" autocomplete="off" spellcheck="false" style="letter-spacing:0;font-size:13.5px;padding:11px 13px">
      <button type="submit" id="cliLoginBtn">Log in</button>
      <div class="err" id="cliLoginErr"></div>
    </form>
    <div class="fine">Copy the license key and the server URL from the controller dashboard.<br>Traffic is signed but travels over a public broker — don't type secrets.</div>
  </div>
</div>
<div class="wrap" id="mainBox" hidden>
<header class="top">
  <div class="logo">◉</div>
  <div><h1>Chloe — PC client</h1><p>Chat, share your screen, talk — and let Chloe run desktop tasks on this PC.</p></div>
</header>
__CLOUD_NOTE__
__PAIR_NOTE__
__CREATED_NOTE__
<div class="sessbar" id="sessBar" hidden>
  <span class="hint">Session</span><b id="sessCode" style="font-family:ui-monospace,monospace">—</b>
  <span class="pill off" id="sessState">offline</span>
  <span class="hint" id="sessMeta"></span>
  <button class="tbtn" id="logoutBtn" type="button">Log out</button>
</div>
<div id="legacyAuth">
<form method="post" action="/login" class="pairbox" id="loginForm">
<label for="license"><b>Log in with your license key</b> — format XXXX-XXXX-XXXX:</label>
<input name="license" id="license" type="text" placeholder="XXXX-XXXX-XXXX" autocomplete="off">
<button type="submit">Log in</button>
</form>
<form method="post" action="/create-code" class="pairbox">
<label><b>No license yet?</b> Create a code here (only works if the controller accepts legacy codes — otherwise ask the controller owner for a license):</label>
<button type="submit">Create code</button>
</form>
</div>
<div id="sdui"></div>
<div class="toolbar">
  <button class="tbtn" id="shareBtn" type="button">⧉ Share screen</button>
  <button class="tbtn" id="talkBtn" type="button">🎙 Talk</button>
  <button class="tbtn" id="desktopBtn" type="button" title="Ask Chloe to screenshot this PC's desktop via the local bridge">▣ Desktop: screenshot</button>
  <button class="tbtn" id="speakChkWrap" type="button" title="Speak replies aloud">🔊 Speak</button>
  <button class="tbtn" id="attachChkWrap" type="button" title="Attach a fresh screen frame to each message">🖼 Attach screen</button>
  <button class="tbtn" id="agentBtn" type="button" title="Let Chloe take multi-step actions on this PC (slower; off for fast chat)">🤖 Agent mode</button>
  <button class="tbtn" id="watchBtn" type="button" title="Watch: when your screen changes, a frame is sent to Chloe (via the controller/AI like a normal message) and she briefly says what changed">👀 Watch</button>
  <button class="tbtn" id="stopBtn" type="button" title="Stop the current task" hidden>■ Stop</button>
</div>
<video id="vid" autoplay muted playsinline hidden></video>
<div id="chatlog"></div>
<form class="composer" id="chatForm">
  <textarea name="text" id="msgBox" rows="1" placeholder="Write anything here… e.g. hello Chloe, what can you do?" autofocus required></textarea>
  <button type="submit" id="sendBtn">Send</button>
</form>
<span id="statusLine"></span>
<footer class="fine">What you type travels from this PC over a public MQTT broker (signed with your license-derived key, but not encrypted) to the controller page, then to the AI service. Keep this client running while you use the page. <b>Enter</b> to send, <b>Shift+Enter</b> for a new line. Your license is saved in <b>screen-share-state.json</b> beside the client so restarts keep you signed in - delete that file to sign out on this PC.</footer>
<script>
var loginGate=document.getElementById('cliLogin'),mainBox=document.getElementById('mainBox'),legacyAuth=document.getElementById('legacyAuth');
function applyGate(st){var on=!!(st&&st.logged_in);if(loginGate)loginGate.hidden=on;if(mainBox)mainBox.hidden=!on;if(legacyAuth)legacyAuth.hidden=on;}
function parseLicenseInput(v){var s=String(v||'').trim();var m=s.match(/[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}/);return (m?m[0]:s).toUpperCase();}
document.getElementById('cliLoginForm').addEventListener('submit',async function(ev){ev.preventDefault();var inp=document.getElementById('cliLicense'),srv=document.getElementById('cliServer'),err=document.getElementById('cliLoginErr'),btn=document.getElementById('cliLoginBtn');err.textContent='';btn.disabled=true;btn.textContent='Signing in…';var key=parseLicenseInput(inp.value),server=String((srv&&srv.value)||'').trim();try{var res=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({license:key,server:server})});if(res.ok){location.reload();}else{var t=await res.text();var m=t.match(/<p[^>]*>([\s\S]*?)<\/p>/);err.textContent='Login failed: '+((m&&m[1].replace(/<[^>]+>/g,'').trim())||('HTTP '+res.status));}}catch(e){err.textContent='Login request failed: '+e.message;}btn.disabled=false;btn.textContent='Log in';});
(function(){var s=document.getElementById('cliServer');if(s&&!s.value)s.value='mqtts://broker.emqx.io:8883';})();
var logEl=document.getElementById('chatlog'),form=document.getElementById('chatForm'),box=document.getElementById('msgBox'),statusEl=document.getElementById('statusLine'),vid=document.getElementById('vid'),shareBtn=document.getElementById('shareBtn'),talkBtn=document.getElementById('talkBtn');
var speakChkWrap=document.getElementById('speakChkWrap'),attachChkWrap=document.getElementById('attachChkWrap'),agentBtn=document.getElementById('agentBtn'),stopBtn=document.getElementById('stopBtn'),watchBtn=document.getElementById('watchBtn');
var speakChk={checked:true},attachChk={checked:true};
speakChkWrap.classList.add('on');attachChkWrap.classList.add('on');
speakChkWrap.addEventListener('click',function(){speakChk.checked=!speakChk.checked;speakChkWrap.classList.toggle('on',speakChk.checked);});
attachChkWrap.addEventListener('click',function(){attachChk.checked=!attachChk.checked;attachChkWrap.classList.toggle('on',attachChk.checked);});
if(agentBtn)agentBtn.addEventListener('click',function(){agentBtn.classList.toggle('on');});
var BRIDGE_TOKEN='__BRIDGE_TOKEN__';var stream=null,rec=null,talkOn=false,chatHistory=[];
try{chatHistory=JSON.parse(localStorage.getItem('clientChatLog')||'[]');}catch(e){} if(!Array.isArray(chatHistory))chatHistory=[];
function addMsg(who,text,cls,save){var d=document.createElement('div');d.className='msg '+(cls||'agent');var h=document.createElement('div');h.className='who';var wn=document.createElement('span');wn.textContent=who;var tm=document.createElement('span');tm.className='tm';tm.textContent=new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});h.appendChild(wn);h.appendChild(tm);var b=document.createElement('div');b.textContent=text;d.appendChild(h);d.appendChild(b);logEl.appendChild(d);logEl.scrollTop=logEl.scrollHeight;if(save!==false){chatHistory.push({who:who,text:text,cls:cls||'agent'});if(chatHistory.length>60)chatHistory=chatHistory.slice(-60);try{localStorage.setItem('clientChatLog',JSON.stringify(chatHistory));}catch(e){}}return b;}
chatHistory.forEach(function(m){addMsg(m.who,m.text,m.cls,false);});
function stripTokens(t){var acts=[];var clean=String(t||'').replace(/\[\[action:([^\]:]+)(?::([^\]]*))?\]\]/g,function(m,n,a){acts.push({name:n.trim(),arg:(a||'').trim()});return '';}).replace(/\[\[[^\]]*$/,'').trim();return{clean:clean,acts:acts};}
function stripNarration(t){var s=String(t||'').replace(/\*[^*\n]*\*/g,' ').replace(/\*[^*\n]*$/,' ').replace(/[ \t]+/g,' ').replace(/ *\n */g,'\n').replace(/\n{3,}/g,'\n\n').trim();var q=(s.match(/"/g)||[]).length;if(q===2&&s.charAt(0)==='"'&&s.charAt(s.length-1)==='"')s=s.slice(1,-1).trim();return s;}
function cleanReply(t){return stripNarration(t).replace(/[*`#_>]/g,'').trim();}
var voiceSpeaking=false;var tts={active:false,pending:0,done:true};
function ttsCheck(){if(tts.active&&tts.done&&tts.pending<=0){tts.active=false;voiceSpeaking=false;if(window.__voiceResume)window.__voiceResume();}}
function ttsBegin(){try{window.speechSynthesis.cancel();}catch(e){}tts.active=true;tts.done=false;tts.pending=0;voiceSpeaking=true;try{if(window.__voicePause)window.__voicePause();}catch(e){}}
function ttsSay(t){t=String(t||'').trim();if(!t)return;try{var u=new SpeechSynthesisUtterance(t);tts.pending++;var _done=function(){tts.pending--;ttsCheck();};u.onend=_done;u.onerror=_done;window.speechSynthesis.speak(u);}catch(e){}}
function ttsEnd(){tts.done=true;ttsCheck();}
function speak(t){try{ttsBegin();ttsSay(t);ttsEnd();}catch(e){voiceSpeaking=false;}}
async function captureFrame(){if(!stream||!vid.videoWidth)return null;var scale=Math.min(1,1280/vid.videoWidth),c=document.createElement('canvas');c.width=Math.round(vid.videoWidth*scale);c.height=Math.round(vid.videoHeight*scale);c.getContext('2d').drawImage(vid,0,0,c.width,c.height);var b64=c.toDataURL('image/jpeg',0.6).split(',')[1];var fid='f'+Date.now().toString(36)+Math.floor(Math.random()*1e6).toString(36);await fetch('/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fid:fid,seq:0,data:b64,done:true})});return fid;}
async function sendChat(text,forceFrameId,forceMode){
addMsg('You',text,'user');statusEl.textContent='Sending…';var frameId=forceFrameId||'';if(!frameId&&stream&&attachChk.checked){try{frameId=(await captureFrame())||'';}catch(e){}}
var body={instruction:text,mode:(forceMode||((agentBtn&&agentBtn.classList.contains('on'))?'agent':'direct')),timeout:600};if(frameId)body.frameId=frameId;
var jobId=null;for(var att=0;att<40&&!jobId;att++){try{var jr=await(await fetch('/ask-async',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:JSON.stringify(body)})).json();if(jr&&jr.id)jobId=jr.id;}catch(e){}if(!jobId){statusEl.textContent='Server not reachable — retrying…';await new Promise(function(r){setTimeout(r,1500);});}}
if(!jobId){statusEl.textContent='';addMsg('Chloe','Could not send after retries — is the client server (EXE) running? Your message was NOT sent; press Send to try again.','agent');return;}
statusEl.textContent='Chloe is thinking…';currentJobId=jobId;if(stopBtn)stopBtn.hidden=false;var liveBubble=addMsg('Chloe','…','agent',false);var spokenUpTo=0,streamed=false;if(speakChk.checked)ttsBegin();
function pumpSpeech(clean){if(!speakChk.checked)return;var re=/[.!?…]+(?=\s|$)[\s]*|\n+/g,m,last=0;while((m=re.exec(clean))!==null){last=m.index+m[0].length;}if(last>spokenUpTo){var add=clean.slice(spokenUpTo,last).trim();spokenUpTo=last;if(add)ttsSay(add);}}
while(true){var st=null;try{st=await(await fetch('/ask-status?id='+encodeURIComponent(jobId),{headers:{'Authorization':'Bearer '+BRIDGE_TOKEN}})).json();}catch(e){statusEl.textContent='Connection lost — still waiting for Chloe…';await new Promise(function(r){setTimeout(r,1000);});continue;}
if(st&&st.partial){var pp=stripTokens(st.partial);var live=stripNarration(pp.clean||'');if(live){liveBubble.textContent=live;streamed=true;logEl.scrollTop=logEl.scrollHeight;pumpSpeech(cleanReply(live));}}
if(st&&st.done){statusEl.textContent='';currentJobId=null;if(stopBtn)stopBtn.hidden=true;if(st.ok){var p=stripTokens(st.text||'(empty reply)');var finalText=stripNarration(p.clean||'')||'(empty reply)';liveBubble.textContent=finalText;chatHistory.push({who:'Chloe',text:finalText,cls:'agent'});if(chatHistory.length>60)chatHistory=chatHistory.slice(-60);try{localStorage.setItem('clientChatLog',JSON.stringify(chatHistory));}catch(e){}logEl.scrollTop=logEl.scrollHeight;if(p.acts.length)addMsg('Chloe is doing',p.acts.map(function(a){return a.name+(a.arg?': '+a.arg:'');}).join('\n'),'sys');drawMarkers(st.acts&&st.acts.length?st.acts:p.acts);if(speakChk.checked){var fc=cleanReply(finalText);var rest=fc.slice(Math.min(spokenUpTo,fc.length)).trim();if(rest)ttsSay(rest);ttsEnd();}}else{if(!streamed)liveBubble.textContent=st.error==='cancelled by user'?'Stopped.':('Could not send: '+(st.error||'no reply — is the controller page open and is this license active?'));else addMsg('Chloe','Could not send: '+(st.error||'no reply — is the controller page open and is this license active?'),'agent');if(speakChk.checked)ttsEnd();}break;}
await new Promise(function(r){setTimeout(r,250);});}
}
form.addEventListener('submit',function(ev){ev.preventDefault();var t=box.value.trim();if(!t)return;box.value='';box.style.height='auto';sendChat(t);});
box.addEventListener('input',function(){box.style.height='auto';box.style.height=Math.min(box.scrollHeight,160)+'px';});
box.addEventListener('keydown',function(ev){if(ev.key==='Enter'&&!ev.shiftKey){ev.preventDefault();form.requestSubmit?form.requestSubmit():form.dispatchEvent(new Event('submit'));}});
shareBtn.addEventListener('click',async function(){if(stream){stream.getTracks().forEach(function(t){t.stop();});stream=null;vid.hidden=true;shareBtn.textContent='⧉ Share screen';shareBtn.classList.remove('on');return;}try{stream=await navigator.mediaDevices.getDisplayMedia({video:true,audio:false});vid.srcObject=stream;vid.hidden=false;shareBtn.textContent='■ Stop sharing';shareBtn.classList.add('on');addMsg('System','Screen sharing on — a fresh frame attaches to each message.','sys',false);stream.getVideoTracks()[0].addEventListener('ended',function(){stream=null;vid.hidden=true;shareBtn.textContent='⧉ Share screen';shareBtn.classList.remove('on');});}catch(e){addMsg('System','Screen share failed: '+e.message,'sys',false);}});
talkBtn.addEventListener('click',function(){var SR=window.SpeechRecognition||window.webkitSpeechRecognition;if(!SR){addMsg('System','Voice talk needs Chrome or Edge speech recognition - type instead.','sys',false);return;}if(voiceOn){voiceStop();return;}voiceOn=true;biInit();talkBtn.dataset.talkLabel=talkBtn.textContent;talkBtn.textContent='Listening... tap to stop';talkBtn.classList.add('on');voiceStart();});
var voiceOn=false,voiceRec=null,voiceTimer=null,voicePending='',voiceInterim='';
function voiceShow(){var s=(voicePending+' '+voiceInterim).trim();if(s)box.value=s;}
function voiceSendSoon(){if(voiceTimer)clearTimeout(voiceTimer);voiceTimer=setTimeout(function(){var t=voicePending.trim();voicePending='';voiceInterim='';if(t){box.value='';sendChat(t);}},650);}
function voiceStart(){if(!voiceOn||voiceSpeaking)return;var SR=window.SpeechRecognition||window.webkitSpeechRecognition;if(!SR)return;try{if(!voiceRec){voiceRec=new SR();voiceRec.lang='en-US';voiceRec.continuous=true;voiceRec.interimResults=true;voiceRec.onresult=function(ev){var interim='',fin='';for(var i=ev.resultIndex;i<ev.results.length;i++){var r=ev.results[i];if(r.isFinal)fin+=r[0].transcript;else interim+=r[0].transcript;}if(fin){voicePending=(voicePending+' '+fin).trim();voiceSendSoon();}voiceInterim=interim;voiceShow();};voiceRec.onend=function(){if(voiceOn&&!voiceSpeaking)setTimeout(voiceStart,200);};voiceRec.onerror=function(ev){if(ev&&(ev.error==='not-allowed'||ev.error==='audio-capture')){voiceStop();addMsg('System','Microphone stopped: '+(ev.error||'error'),'sys',false);}};}voiceRec.start();}catch(e){}}
function voiceStop(){voiceOn=false;if(voiceTimer){clearTimeout(voiceTimer);voiceTimer=null;}var t=voicePending.trim();voicePending='';voiceInterim='';try{if(voiceRec)voiceRec.stop();}catch(e){}talkBtn.textContent=talkBtn.dataset.talkLabel||'Talk';talkBtn.classList.remove('on');if(t){box.value='';sendChat(t);}}
window.__voicePause=function(){try{if(voiceRec)voiceRec.stop();}catch(e){}};
window.__voiceResume=function(){if(voiceOn)setTimeout(voiceStart,150);};
var biStream=null,biAnalyser=null,biBuf=null,biHit=0;
async function biInit(){if(biStream)return;try{biStream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}});var AC=window.AudioContext||window.webkitAudioContext;var actx=new AC();var bsrc=actx.createMediaStreamSource(biStream);biAnalyser=actx.createAnalyser();biAnalyser.fftSize=512;bsrc.connect(biAnalyser);biBuf=new Uint8Array(biAnalyser.fftSize);}catch(e){biStream=null;}}
setInterval(function(){if(!voiceOn||!voiceSpeaking||!biAnalyser||!biBuf){biHit=0;return;}biAnalyser.getByteTimeDomainData(biBuf);var s=0;for(var i=0;i<biBuf.length;i++){var v=(biBuf[i]-128)/128;s+=v*v;}var rms=Math.sqrt(s/biBuf.length);if(rms>0.09){biHit++;if(biHit>=3){biHit=0;try{window.speechSynthesis.cancel();}catch(e){}tts.pending=0;ttsEnd();if(currentJobId){var bjid=currentJobId;fetch('/cancel',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:JSON.stringify({id:bjid})}).catch(function(){});}addMsg('System','You talked over Chloe - stopped and listening.','sys',false);}}else{biHit=0;}},120);
document.getElementById('desktopBtn').addEventListener('click',async function(){statusEl.textContent='Taking a desktop screenshot…';try{var r=await(await fetch('/desktop/screenshot',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:'{}'})).json();if(r&&r.ok){addMsg('System','Desktop screenshot taken ('+((r.width||'?')+'x'+(r.height||'?'))+'). Ask Chloe about it or say "look at my desktop".','sys',false);if(r.image){var wrap=document.createElement('div');wrap.className='shotWrap';wrap.style.cssText='position:relative;display:inline-block;max-width:100%';var im=new Image();im.className='shotImg';im.style.cssText='max-width:100%;border-radius:10px;margin-top:6px;display:block';im.src=r.image;wrap.appendChild(im);logEl.appendChild(wrap);logEl.scrollTop=logEl.scrollHeight;}}else{addMsg('System','Desktop screenshot failed: '+((r&&r.error)||'bridge not running'),'sys',false);}}catch(e){addMsg('System','Desktop screenshot failed: '+e.message,'sys',false);}statusEl.textContent='';});
var currentJobId=null;
function drawMarkers(acts){try{var wraps=logEl.querySelectorAll('.shotWrap');if(!wraps||!wraps.length||!acts||!acts.length)return;var wrap=wraps[wraps.length-1];var img=wrap.querySelector('img');acts.forEach(function(a){if(!a||(a.name!=='bridge_click'&&a.name!=='click'))return;var m=String(a.arg||'').match(/(\d+)\s*,\s*(\d+)/);if(!m)return;var x=+m[1],y=+m[2];var L=(x>1000&&img&&img.naturalWidth)?(x/img.naturalWidth*100):(x/10),T=(y>1000&&img&&img.naturalHeight)?(y/img.naturalHeight*100):(y/10);var d=document.createElement('div');d.className='clickmark';d.style.cssText='position:absolute;width:20px;height:20px;border:3px solid #e33;border-radius:50%;transform:translate(-50%,-50%);pointer-events:none;left:'+L+'%;top:'+T+'%';wrap.appendChild(d);setTimeout(function(){d.style.opacity='0.25';},3500);});}catch(e){}}
if(stopBtn)stopBtn.addEventListener('click',async function(){if(!currentJobId)return;try{await fetch('/cancel',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:JSON.stringify({id:currentJobId})});}catch(e){}try{window.speechSynthesis.cancel();}catch(e){}tts.pending=0;ttsEnd();statusEl.textContent='Stopping…';});
var watchOn=false,watchTimer=null,watchLast='',watchBusy=false;
function shotSample(dataUrl){return new Promise(function(res){var im=new Image();im.onload=function(){try{var c=document.createElement('canvas');c.width=32;c.height=18;var g=c.getContext('2d');g.drawImage(im,0,0,32,18);var d=g.getImageData(0,0,32,18).data;var s='';for(var i=0;i<d.length;i+=4){var lum=(d[i]+d[i+1]+d[i+2])/3;s+='0123456789abcdef'.charAt(Math.min(15,lum>>4));}res(s);}catch(e){res('');}};im.onerror=function(){res('');};im.src=dataUrl;});}
async function watchTick(){if(!watchOn||watchBusy||currentJobId)return;watchBusy=true;try{var r=await(await fetch('/desktop/screenshot',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:'{}'})).json();if(r&&r.ok&&r.image){var h=await shotSample(r.image);if(h){if(!watchLast){watchLast=h;}else{var diff=0;for(var i=0;i<Math.min(h.length,watchLast.length);i++)if(h[i]!==watchLast[i])diff++;if(watchLast.length&&diff/watchLast.length>0.06){watchLast=h;var fid='w'+Date.now().toString(36)+Math.floor(Math.random()*1e6).toString(36);await fetch('/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fid:fid,seq:0,data:String(r.image).split(',')[1]||'',done:true})});addMsg('System','Screen changed — asking Chloe to check…','sys',false);sendChat('The screen just changed. Briefly say what changed and whether anything needs attention.',fid,'direct');}}}}}catch(e){}watchBusy=false;}
if(watchBtn)watchBtn.addEventListener('click',function(){watchOn=!watchOn;watchBtn.classList.toggle('on',watchOn);if(watchOn){watchLast='';watchTimer=setInterval(watchTick,3000);addMsg('System','Watch on — when your screen changes, a frame is sent to Chloe via the controller/AI like a normal message (usage counts). Tap Watch again to stop.','sys',false);}else{if(watchTimer)clearInterval(watchTimer);watchTimer=null;addMsg('System','Watch off.','sys',false);}});
function renderUI(ui){var hostEl=document.getElementById('sdui');hostEl.innerHTML='';if(!ui||!ui.type)return;var card=document.createElement('div');card.className='card';var ttl=document.createElement('div');ttl.className='ttl';ttl.textContent=ui.title||'Chloe asks';card.appendChild(ttl);function submit(value){fetch('/ui-result',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:JSON.stringify({id:ui.id||'',title:ui.title||'Client UI',value:String(value),ask:true})}).then(function(){addMsg('You (UI answer)',String(value),'user');hostEl.innerHTML='';}).catch(function(){});}if(ui.type==='text'){var p=document.createElement('p');p.textContent=ui.text||'';card.appendChild(p);}else if(ui.type==='choices'||ui.type==='confirm'){(ui.options||[]).forEach(function(opt){var b=document.createElement('button');b.type='button';b.className='tbtn';b.textContent=opt;b.onclick=function(){submit(opt);};card.appendChild(b);});}else if(ui.type==='form'){var inputs=[];(ui.fields||[]).forEach(function(f){var lab=document.createElement('label');lab.textContent=(f&&f.label)||String(f||'');var inp=document.createElement('input');inp.type='text';inp.placeholder=(f&&f.placeholder)||'';lab.appendChild(inp);card.appendChild(lab);inputs.push({label:(f&&f.label)||String(f||''),inp:inp});});var sb=document.createElement('button');sb.type='button';sb.className='tbtn on';sb.textContent='Submit';sb.onclick=function(){submit(inputs.map(function(x){return x.label+': '+x.inp.value;}).join('\n'));};card.appendChild(sb);}else{var p2=document.createElement('p');p2.textContent=ui.text||ui.title||'';card.appendChild(p2);}hostEl.appendChild(card);}
function sessBar(st){var bar=document.getElementById('sessBar');if(!bar)return;if(!st||!st.session){bar.hidden=true;return;}bar.hidden=false;document.getElementById('sessCode').textContent=st.session||'—';var pill=document.getElementById('sessState');pill.textContent=st.logged_in?'online':'offline';pill.className='pill'+(st.logged_in?'':' off');var meta=[];if(st.agent)meta.push(st.agent);if(st.persona)meta.push(st.persona);if(st.expires)meta.push('expires '+new Date(st.expires).toLocaleDateString());document.getElementById('sessMeta').textContent=meta.join(' · ');}
document.getElementById('logoutBtn').addEventListener('click',async function(){try{await fetch('/logout',{method:'POST',headers:{'Authorization':'Bearer '+BRIDGE_TOKEN}});}catch(e){}location.reload();});
async function poll(){try{var st=await(await fetch('/client-state')).json();applyGate(st);sessBar(st);if(st&&st.ui)st.ui.forEach(renderUI);if(st&&st.results)st.results.forEach(function(r){if(r&&r.text){var p=stripTokens(r.text);var pt=stripNarration(p.clean||r.text);addMsg('Chloe',pt||r.text,'agent');if(speakChk.checked)speak(cleanReply(pt||r.text));}});if(statusEl&&!statusEl.textContent)statusEl.textContent=st.paired?(st.logged_in?'Logged in — '+(st.agent||'agent'):'Paired, logging in...'):'Not logged in yet';}catch(e){}}
setInterval(poll,1000);poll();
</script>
</div></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log("%s - %s" % (self.address_string(), fmt % args))

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin_allowed(origin) and origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Bridge-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            # Chrome Private Network Access: an https public page (perchance.org)
            # may only talk to loopback/private servers if the preflight (and
            # responses) explicitly allow it — without this the fetch simply
            # fails with "Failed to fetch" even though the bridge is up.
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code, html_text):
        body = html_text.encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_raw(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return b""
        return self.rfile.read(n)

    def _authed(self):
        hdr = self.headers.get("Authorization", "")
        tok = ""
        if hdr.lower().startswith("bearer "):
            tok = hdr[7:].strip()
        if not tok:
            tok = self.headers.get("X-Bridge-Token", "").strip()
        import hmac as _hmac
        return bool(tok) and _hmac.compare_digest(tok, state.TOKEN)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _origin_blocked(self):
        origin = self.headers.get("Origin", "")
        return bool(origin) and not origin_allowed(origin)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/console":
            body = CONSOLE_HTML.replace("__GEN__", state.GENERATOR_NAME or "").encode("utf-8")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/send":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            paired = bool(state.CLOUD_KEY and state.CLOUD_MQ)
            note = "" if paired else "<p class='warn'>Not logged in yet. Paste your license key below and press Log in.</p>"
            pair_note = "<p class='ok'>Logged in — type below and press Send.</p>" if (paired and state.SESSION.get("logged_in")) else ""
            created_note = ("<div class='created'>Your code / license:<br><b>" + _esc(state.CREATED_CODE) + "</b><br>This PC paired with it — if the controller issued it as a license, you're already logged in.</div>") if state.CREATED_CODE else ""
            body = (SEND_HTML.replace("__CLOUD_NOTE__", note)
                            .replace("__PAIR_NOTE__", pair_note)
                            .replace("__CREATED_NOTE__", created_note).replace("__BRIDGE_TOKEN__", _esc(state.TOKEN or ""))).encode("utf-8")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/client-state":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            sess = dict(state.SESSION)
            sess.update({"paired": bool(state.CLOUD_KEY and state.CLOUD_MQ),
                         "derived": bool(state.CLOUD_DERIVED),
                         "createdCode": state.CREATED_CODE or None,
                         "version": VERSION,
                         "ui": drain_ui(), "results": drain_results()})
            return self._send(200, sess)
        if path == "/ask-status":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            _qs = parse_qs(urlparse(self.path).query)
            _jid = (_qs.get("id") or [""])[0]
            _job = state.ASK_JOBS.get(_jid)
            if not _job:
                return self._send(404, {"ok": False, "error": "unknown job"})
            return self._send(200, dict(_job))
        if path == "/status":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            try:
                return self._send(200, do_status())
            except BridgeError as e:
                return self._send(500, {"ok": False, "error": str(e)})
        if path == "/cloud/status":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            if not state.CLOUD_KEY or not state.CLOUD_MQ:
                return self._send(503, {"ok": False, "cloud": False, "error": "not paired — log in with a license at /send first"})
            return self._send(200, {"ok": True, "cloud": True, "version": VERSION, "code": state.CLOUD_CODE,
                                    "session": dict(state.SESSION),
                                    "topics": {"task": state.CLOUD_TASK_TOPIC, "reply": state.CLOUD_REPLY_TOPIC},
                                    "pending": len(state.CLOUD_PENDING)})
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/send")
            self.end_headers()
            return
        if path == "/health":
            return self._send(200, {"ok": True, "service": "desktop-bridge", "version": VERSION,
                                    "cloud": bool(state.CLOUD_KEY and state.CLOUD_MQ),
                                    "session": dict(state.SESSION),
                                    "note": "Token required for action endpoints. GET /send client page, POST /login {license}, POST /send, POST /cloud/ask, POST /desktop/* actions, GET /status /cloud/status"})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if self._origin_blocked():
            return self._send(403, {"ok": False, "error": "origin not allowed (bridge only serves perchance.org and localhost pages)"})
        if path == "/send":
            raw = self._read_raw()
            ctype = (self.headers.get("Content-Type") or "").lower()
            instruction = ""
            if "application/json" in ctype:
                try:
                    _b = json.loads(raw.decode("utf-8") or "{}")
                    instruction = _b.get("instruction") or _b.get("prompt") or _b.get("task") or _b.get("text") or _b.get("message") or ""
                except Exception:
                    instruction = ""
            else:
                try:
                    _qs = parse_qs(raw.decode("utf-8", "replace"))
                except Exception:
                    _qs = {}
                for _k in ("text", "message", "instruction", "prompt"):
                    if _qs.get(_k):
                        instruction = _qs[_k][0]
                        break
            if not isinstance(instruction, str) or not instruction.strip():
                return self._send_html(400, send_result_page("", "", "Type something first, then press Send."))
            if len(instruction) > 24000:
                return self._send_html(400, send_result_page(instruction[:500], "", "Too long (max 24000 characters)."))
            try:
                res = cloud_ask(instruction, "", [], "direct" if state.CLOUD_DERIVED else "ticket", 300)
                log("POST /send -> ok=%s" % res.get("ok"))
                if res.get("ok"):
                    return self._send_html(200, send_result_page(instruction, res.get("text") or "", ""))
                return self._send_html(502, send_result_page(instruction, "", res.get("error") or "the reply came back empty"))
            except BridgeError as e:
                log("POST /send -> error %s" % e)
                return self._send_html(503, send_result_page(instruction, "", str(e)))
            except Exception as e:
                log("POST /send -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page(instruction, "", "unexpected: %s" % e))
        if path == "/login":
            raw = self._read_raw()
            ctype = (self.headers.get("Content-Type") or "").lower()
            lic_raw = ""
            server_raw = ""
            if "application/json" in ctype:
                try:
                    _b = json.loads(raw.decode("utf-8") or "{}")
                    lic_raw = _b.get("license") or _b.get("code") or ""
                    server_raw = str(_b.get("server") or _b.get("broker") or _b.get("url") or "")
                except Exception:
                    lic_raw = ""
            else:
                try:
                    _qs = parse_qs(raw.decode("utf-8", "replace"))
                    lic_raw = (_qs.get("license") or _qs.get("code") or [""])[0]
                    server_raw = (_qs.get("server") or _qs.get("broker") or _qs.get("url") or [""])[0]
                except Exception:
                    lic_raw = ""
            code_norm = norm_code(lic_raw)
            if len(code_norm) < 8:
                return self._send_html(400, send_result_page("That does not look like a license key.", "", "Paste the full key from the controller dashboard (XXXX-XXXX-XXXX)."))
            try:
                pair_with_code(code_norm, server_raw or None)
                info = session_login(label="web-client", version=VERSION)
                start_keepalive()
                log("POST /login -> ok session=%s persona=%s" % (info.get("session"), info.get("persona")))
                return self._send_html(200, send_result_page("Logged in with " + ses_display(code_norm) + ".",
                    "Welcome" + ((" — " + info.get("agent")) if info.get("agent") else "") + "! Your session is live on the controller. Type below and press Send.", ""))
            except BridgeError as e:
                log("POST /login -> error %s" % e)
                return self._send_html(403, send_result_page("Login failed for " + ses_display(code_norm) + ".", "", str(e)))
            except Exception as e:
                log("POST /login -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page("Login failed.", "", "unexpected: %s" % e))
        if path == "/logout":
            session_logout()
            return self._send(200, {"ok": True})
        if path == "/ping":
            session_ping()
            return self._send(200, {"ok": True})
        if path == "/create-code":
            try:
                disp = create_new_code()
                log("POST /create-code -> created and paired")
                return self._send_html(200, send_result_page("Your new code / license: " + disp, "This PC paired with it. If the controller issued this as a license you're logged in — otherwise the controller must know this code.", ""))
            except BridgeError as e:
                log("POST /create-code -> error %s" % e)
                return self._send_html(503, send_result_page("Could not create a code.", "", str(e)))
            except Exception as e:
                log("POST /create-code -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page("Could not create a code.", "", "unexpected: %s" % e))
        if path == "/pair":
            raw = self._read_raw()
            ctype = (self.headers.get("Content-Type") or "").lower()
            code_raw = ""
            if "application/json" in ctype:
                try:
                    _b = json.loads(raw.decode("utf-8") or "{}")
                    code_raw = _b.get("code") or _b.get("license") or ""
                except Exception:
                    code_raw = ""
            else:
                try:
                    _qs = parse_qs(raw.decode("utf-8", "replace"))
                    code_raw = (_qs.get("code") or _qs.get("license") or [""])[0]
                except Exception:
                    code_raw = ""
            try:
                code_norm = norm_code(code_raw)
                pair_with_code(code_norm)
                info = session_login(label="web-client", version=VERSION)
                start_keepalive()
                log("POST /pair -> ok session=%s" % info.get("session"))
                return self._send_html(200, send_result_page("Logged in with " + ses_display(code_norm) + ".", "Connected — type below and press Send.", ""))
            except BridgeError as e:
                log("POST /pair -> error %s" % e)
                return self._send_html(400, send_result_page("That license did not work.", "", str(e)))
            except Exception as e:
                log("POST /pair -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page("That license did not work.", "", "unexpected: %s" % e))
        if path == "/frame":
            try:
                _b = json.loads(self._read_raw().decode("utf-8") or "{}")
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            fid = str(_b.get("fid") or "")[:80]
            if not fid:
                return self._send(400, {"ok": False, "error": "missing fid"})
            entry = state.FRAME_STORE.setdefault(fid, {"chunks": {}})
            try:
                seq = int(_b.get("seq") or 0)
            except Exception:
                seq = 0
            data = _b.get("data") or ""
            if not isinstance(data, str) or len(data) > 6000000:
                return self._send(400, {"ok": False, "error": "bad chunk"})
            if len(entry["chunks"]) < 40:
                entry["chunks"][seq] = data
            if _b.get("done"):
                entry["done"] = True
            return self._send(200, {"ok": True, "fid": fid, "chunks": len(entry["chunks"])})
        if path == "/ui-result":
            try:
                _b = json.loads(self._read_raw().decode("utf-8") or "{}")
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            if not state.CLOUD_MQ:
                return self._send(503, {"ok": False, "error": "not paired — log in with a license first"})
            _val = str(_b.get("value") or "")[:4000]
            _title = str(_b.get("title") or "Client UI")[:120]
            _id = str(_b.get("id") or "")[:80] or ("ui" + secrets.token_hex(6))
            state.CLOUD_MQ.publish(state.CLOUD_TASK_TOPIC,
                                   json.dumps(cloud_make("ui-result", _val,
                                                         {"value": _val, "title": _title,
                                                          "ask": bool(_b.get("ask", True))}, _id)))
            log("POST /ui-result -> published (%s)" % _title)
            return self._send(200, {"ok": True})
        if path == "/cancel":
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            try:
                body = self._read_json()
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            _jid = str(body.get("id") or "")
            _hit = cloud_cancel_job(_jid)
            _job = state.ASK_JOBS.get(_jid)
            if _job is not None:
                _job.update({"done": True, "ok": False, "error": "cancelled by user"})
            return self._send(200, {"ok": True, "matched": bool(_hit)})
        if path == "/ask-async":
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            try:
                body = self._read_json()
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            instruction = body.get("instruction") or body.get("prompt") or body.get("task")
            if not isinstance(instruction, str) or not instruction.strip():
                return self._send(400, {"ok": False, "error": "missing instruction"})
            if len(instruction) > 24000:
                return self._send(400, {"ok": False, "error": "instruction too long (max 24000 chars)"})
            mode = body.get("mode") if body.get("mode") in ("ticket", "direct", "agent") else "ticket"
            try:
                timeout = int(body.get("timeout") or 300)
            except Exception:
                timeout = 300
            timeout = max(5, min(600, timeout))
            frame_id = body.get("frameId") or ""
            if not isinstance(frame_id, str):
                frame_id = ""
            job_id = "job" + secrets.token_hex(6)
            _now = time.time()
            for _old in [k for k, v in state.ASK_JOBS.items() if _now - (v.get("ts") or 0) > 600]:
                state.ASK_JOBS.pop(_old, None)
            _job = {"done": False, "ok": False, "text": "", "error": "", "partial": "", "acts": [], "ts": _now}
            state.ASK_JOBS[job_id] = _job
            def _run():
                try:
                    if frame_id:
                        publish_frame(frame_id[:80])
                    def _chunk(t):
                        _job["partial"] = ((_job.get("partial") or "") + t)[-8000:]
                    res = cloud_ask(instruction, "", [], mode, timeout, frame_id, on_chunk=_chunk, cancel_id=job_id)
                    _job.update({"done": True, "ok": bool(res.get("ok")), "text": res.get("text") or "", "error": res.get("error") or "", "acts": res.get("actions") or []})
                except Exception as e:
                    _job.update({"done": True, "ok": False, "text": "", "error": str(e)})
                log("ask-async %s done" % job_id)
            threading.Thread(target=_run, daemon=True).start()
            return self._send(200, {"ok": True, "id": job_id})
        if path in ("/cloud/ask", "/ai"):
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            try:
                body = self._read_json()
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            instruction = body.get("instruction") or body.get("prompt") or body.get("task")
            if not isinstance(instruction, str) or not instruction.strip():
                return self._send(400, {"ok": False, "error": "missing instruction"})
            if len(instruction) > 24000:
                return self._send(400, {"ok": False, "error": "instruction too long (max 24000 chars)"})
            start_with = body.get("startWith") or ""
            if not isinstance(start_with, str) or len(start_with) > 500:
                return self._send(400, {"ok": False, "error": "bad startWith"})
            stops = body.get("stopSequences") or []
            if not isinstance(stops, list) or len(stops) > 20 or any(not isinstance(s, str) or len(s) > 100 for s in stops):
                return self._send(400, {"ok": False, "error": "bad stopSequences"})
            mode = body.get("mode") if body.get("mode") in ("ticket", "direct", "agent") else "ticket"
            try:
                timeout = int(body.get("timeout") or 300)
            except Exception:
                timeout = 300
            timeout = max(5, min(600, timeout))
            frame_id = body.get("frameId") or ""
            if not isinstance(frame_id, str):
                frame_id = ""
            try:
                if frame_id:
                    publish_frame(frame_id[:80])
                res = cloud_ask(instruction, start_with, stops, mode, timeout, frame_id)
                log("POST /cloud/ask -> ok=%s" % res.get("ok"))
                return self._send(200 if res.get("ok") else 502, res)
            except BridgeError as e:
                log("POST /cloud/ask -> error %s" % e)
                return self._send(503, {"ok": False, "error": str(e)})
            except Exception as e:
                log("POST /cloud/ask -> unexpected error %r" % (e,))
                return self._send(500, {"ok": False, "error": "unexpected: %s" % e})
        if path.startswith("/desktop/"):
            # Local desktop actions for the /send page's own buttons (loopback
            # UI only — origin already enforced above).
            body = {}
            try:
                body = json.loads(self._read_raw().decode("utf-8") or "{}")
            except Exception:
                body = {}
            dpath = "/" + path.split("/", 2)[2]
            try:
                result = dispatch_call(dpath, body)
                return self._send(200, result)
            except BridgeError as e:
                return self._send(500, {"ok": False, "error": str(e)})
        if path in ("/screenshot", "/click", "/move", "/type", "/key", "/scroll", "/status", "/uia", "/llm"):
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            try:
                body = self._read_json()
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            try:
                result = dispatch_call(path, body)
                log("POST %s -> ok %s" % (path, str({k: v for k, v in result.items() if k != "image"})[:160]))
                return self._send(200, result)
            except BridgeError as e:
                log("POST %s -> error %s" % (path, e))
                return self._send(500, {"ok": False, "error": str(e)})
            except Exception as e:
                log("POST %s -> unexpected error %r" % (path, e))
                return self._send(500, {"ok": False, "error": "unexpected: %s" % e})
        return self._send(404, {"ok": False, "error": "not found"})


def make_server(host, port):
    return ThreadingHTTPServer((host, port), Handler)
