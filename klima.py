#!/usr/bin/env python3
"""Klima: control a Vivax ACP-12CH35AEX from any phone on your home Wi-Fi.

Runs in Termux on an Android phone with an IR blaster. Needs:
  pkg install python termux-api      (plus the Termux:API app)
Start it with:  python klima.py      Stop it with Ctrl+C.

Signal formats follow the open-source IRremoteESP8266 project.
Font: Sofia Sans (SIL Open Font License).
"""
import base64, json, os, shutil, socket, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8080
FILE = os.path.join(os.path.expanduser("~"), ".klima.json")
MODES = ["cool", "dry", "auto", "heat", "fan"]
FANS = ["auto", "low", "med", "high"]
LATE = 600  # a timer missed by more than 10 minutes is dropped, not fired

# ---------- infrared signals ----------

# Signal A: 24-bit ("Coolix"), every byte followed by its inverse
A_TEMP = dict(zip(range(17, 31), [0, 1, 3, 2, 6, 7, 5, 4, 12, 13, 9, 8, 10, 11]))
A_FAN = {"auto": 5, "low": 4, "med": 2, "high": 1}
A_OFF = 0xB27BE0
A_ACTION = {"swing": 0xB26BE0, "direct": 0xB20FE0, "turbo": 0xB5F5A2,
            "sleep": 0xB2E003, "display": 0xB5F5A5}
# Signal B: 48-bit ("Midea"), whole message followed by its inverse
B_ACTION = {"swing": 0xA202FFFFFF7E, "direct": 0xA201FFFFFF7C,
            "turbo": 0xA209FFFFFF74, "display": 0xA208FFFFFF75}


def bits(value, n, mark, one, zero):
    out = []
    for i in range(n - 1, -1, -1):
        out += [mark, one if value >> i & 1 else zero]
    return out


def code_a(st):
    if not st["power"]:
        return A_OFF
    mode, fan = MODES.index(st["mode"]), A_FAN[st["fan"]]
    temp = A_TEMP[st["temp"]]
    if st["mode"] in ("dry", "auto"):
        fan = 0
    if st["mode"] == "fan":
        mode, temp = 1, 14
    return 0xB2 << 16 | (fan << 5 | 0x1F) << 8 | temp << 4 | mode << 2


def pattern_a(code, copies=2):
    out = []
    for _ in range(copies):
        out += [4692, 4416]
        for shift in (16, 8, 0):
            b = code >> shift & 0xFF
            out += bits(b, 8, 552, 1656, 552) + bits(b ^ 0xFF, 8, 552, 1656, 552)
        out += [552, 5244]
    return out


def code_b(st, sleep=False):
    fan = 0 if st["mode"] in ("dry", "auto") else FANS.index(st["fan"])
    b4 = MODES.index(st["mode"]) | fan << 3 | (0x40 if sleep else 0) | (0x80 if st["power"] else 0)
    b3 = 0x40 | (st["temp"] - 17)
    body = [0xA1, b4, b3, 0xFF, 0xFF]
    rev = lambda b: int(f"{b:08b}"[::-1], 2)
    body.append(rev((256 - sum(map(rev, body))) & 0xFF))
    return int.from_bytes(bytes(body), "big")


def pattern_b(code):
    out = []
    for c in (code, code ^ 0xFFFFFFFFFFFF):
        out += [4480, 4480] + bits(c, 48, 560, 1680, 560) + [560, 5600]
    return out


def signal_for(st, action=None):
    if st["signal"] == "midea":
        if action == "sleep":
            return pattern_b(code_b(st, sleep=True))
        return pattern_b(B_ACTION[action] if action else code_b(st))
    if action:
        return pattern_a(A_ACTION[action], 1 if action == "direct" else 2)
    return pattern_a(code_a(st))


def transmit(pattern):
    """Send one signal. Returns None if it went out, or what to fix."""
    if not shutil.which("termux-infrared-transmit"):
        return "Nothing was sent. In Termux, run: pkg install termux-api"
    try:
        r = subprocess.run(["termux-infrared-transmit", "-f", "38000", ",".join(map(str, pattern))],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "The Redmi didn’t answer. Install the Termux:API app, open it once, then try again."
    except OSError as e:
        return f"Couldn’t send the signal: {e}"
    text = (r.stdout + r.stderr).strip()
    if r.returncode or "error" in text.lower():
        return "The Redmi couldn’t send the signal: " + (text[:160] or "unknown problem")
    return None


# ---------- state ----------

lock = threading.RLock()
state = {"power": False, "mode": "cool", "temp": 24, "fan": "auto",
         "signal": "coolix", "confirmed": False, "timer": None}
error = None


def valid(st):
    t = st.get("timer")
    return (isinstance(st.get("power"), bool) and st.get("mode") in MODES and st.get("fan") in FANS
            and type(st.get("temp")) is int and 17 <= st["temp"] <= 30
            and st.get("signal") in ("coolix", "midea") and isinstance(st.get("confirmed"), bool)
            and (t is None or (isinstance(t, dict) and isinstance(t.get("at"), (int, float))
                               and isinstance(t.get("power"), bool))))


def load():
    try:
        with open(FILE) as f:
            st = {**state, **json.load(f)}
        if valid(st):
            state.update({k: st[k] for k in state})
    except (OSError, ValueError, TypeError):
        pass


def save():
    try:
        with open(FILE + ".tmp", "w") as f:
            json.dump(state, f)
        os.replace(FILE + ".tmp", FILE)
    except OSError as e:
        print("Couldn't save settings:", e)


def apply(changes, action=None, send=True):
    """Send first, and only remember the change if the signal went out."""
    global error
    with lock:
        new = {**state, **changes}
        if not valid(new):
            raise ValueError("bad value")
        if send:
            error = transmit(signal_for(new, action))
            if error:
                print(time.strftime("%H:%M:%S"), error)
                return False
        else:
            error = None
        state.update(new)
        save()
        return send


def do(path, d):
    if path == "/api/set":
        ch = {k: d[k] for k in ("power", "mode", "temp", "fan") if k in d}
        with lock:
            was = state["power"]
            want = ch.get("power", was)
            t = state["timer"]
            if t and want != was and t["power"] == want:
                ch["timer"] = None  # already done by hand
            # while the AC stays off, changes are only remembered for next time
            return apply(ch, send=was or want is True)
    if path == "/api/action":
        if d.get("name") not in A_ACTION:
            raise ValueError("bad action")
        return apply({}, action=d["name"])
    if path == "/api/signal":
        ch = {"signal": d.get("signal"), "confirmed": d.get("confirmed", False)}
        return apply(ch, send=bool(d.get("resend")))
    if path == "/api/timer":
        if d.get("cancel"):
            return apply({"timer": None}, send=False)
        m = d.get("minutes")
        if type(m) is not int or not 1 <= m <= 1440:
            raise ValueError("bad time")
        return apply({"timer": {"at": time.time() + m * 60, "power": d.get("power")}}, send=False)
    raise KeyError(path)


def timers():
    while True:
        time.sleep(1)
        with lock:
            t = state["timer"]
            if not t or time.time() < t["at"]:
                continue
            if time.time() - t["at"] > LATE:
                apply({"timer": None}, send=False)
                continue
            ok = apply({"power": t["power"], "timer": None})
        if not ok:
            time.sleep(15)  # try again shortly


# ---------- web ----------

ICON = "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"
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Klima</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.png">
<meta name="theme-color" content="#CFE3F5">
<style>
@font-face{font-family:"Sofia Sans";font-weight:1 1000;src:url(data:font/woff2;base64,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) format("woff2")}
@font-face{font-family:"Sofia Sans Extra Condensed";font-weight:800;src:url(data:font/woff2;base64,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) format("woff2")}
:root{
  --deep:#0A5AAE; --pale:#CFE3F5; --paper:#fff; --ink:#10202E; --soft:#5B6B79; --line:#DCE3E9; --press:#EDF1F4; --alert:#B3261E;
  color-scheme:light dark;
}
[data-mode=heat]{--deep:#C93A12;--pale:#FCD9CB}
[data-mode=dry]{--deep:#0B726A;--pale:#C6E7E2}
[data-mode=auto]{--deep:#3B7030;--pale:#D6EACB}
[data-mode=fan]{--deep:#4B5F72;--pale:#D9E1E8}
@media (prefers-color-scheme:dark){
  :root{--paper:#16212B;--ink:#EDF3F7;--soft:#9DB0BF;--line:#2C3A46;--press:#22303C;--alert:#FF9C91;--pale:#0D2A47;--deep:#2F7FD6}
  [data-mode=heat]{--deep:#DB4E24;--pale:#431A0D}
  [data-mode=dry]{--deep:#148F85;--pale:#0A3632}
  [data-mode=auto]{--deep:#4F8C41;--pale:#1C351A}
  [data-mode=fan]{--deep:#647B91;--pale:#22303D}
}
.off{--deep:#8896A2;--pale:#DFE5EA}
@media (prefers-color-scheme:dark){.off{--deep:#445361;--pale:#1D2933}}
*{box-sizing:border-box;margin:0;-webkit-tap-highlight-color:transparent}
html,body{height:100%}
body{font:500 16px/1.3 "Sofia Sans",system-ui,sans-serif;color:var(--ink);background:var(--paper);user-select:none;-webkit-user-select:none}
button{font:inherit;color:inherit;background:none;border:0;padding:0;cursor:pointer;touch-action:manipulation}
:focus-visible{outline:3px solid var(--ink);outline-offset:-3px}
#app{min-height:100dvh;max-width:520px;margin:0 auto;display:flex;flex-direction:column}

/* the air column: fill height is the temperature */
#field{position:relative;flex:1 1 0;min-height:290px;overflow:hidden;background:var(--pale);transition:background-color .35s}
#drag{position:absolute;inset:0;touch-action:none;cursor:ns-resize}
.layer{position:absolute;inset:0;pointer-events:none}
#fill{background:var(--deep);color:#fff;clip-path:inset(calc(100% - var(--lvl)) 0 0 0);transition:clip-path .28s cubic-bezier(.2,.8,.2,1),background-color .35s}
#base{color:var(--deep)}
.dragging #fill{transition:background-color .35s}
.num{position:absolute;left:56px;right:76px;top:50%;transform:translateY(-46%);text-align:center;font:800 min(60vw,290px)/.8 "Sofia Sans Extra Condensed","Sofia Sans",sans-serif;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.num sup{font-size:.5em;line-height:0;vertical-align:.62em;margin-left:.02em}
.num.word{left:0;right:0;font-size:min(34vw,170px)}
.scale{position:absolute;left:0;top:0;bottom:0;width:60px}
.scale i{position:absolute;left:0;height:2px;width:10px;margin-bottom:-1px;background:currentColor;opacity:.55}
.scale i.big{width:18px;opacity:1}
.scale b{position:absolute;left:25px;transform:translateY(50%);font-weight:700;font-size:14px;line-height:1}
#top{position:absolute;left:0;right:0;top:0;padding:max(14px,env(safe-area-inset-top)) 8px 0 64px;display:flex;justify-content:space-between;align-items:flex-start;color:var(--ink);pointer-events:none}
#status{font-weight:700;font-size:18px;padding-top:9px}
#gear{pointer-events:auto;width:44px;height:44px;display:grid;place-items:center}
.step{position:absolute;right:12px;width:56px;height:56px;border-radius:50%;background:var(--paper);color:var(--ink);display:grid;place-items:center}
.step:active{background:var(--press)}
#up{top:calc(50% - 64px)}#down{top:calc(50% + 8px)}
.step:disabled{opacity:.45}
svg{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;display:block}

#note{padding:12px 16px;font-size:15px;display:flex;gap:12px;align-items:center;justify-content:space-between;border-bottom:1px solid var(--line)}
#note[hidden]{display:none}
#note.bad{color:var(--alert);font-weight:600}
#note div{display:flex;gap:8px;flex:none}
#note button{min-height:44px;padding:0 14px;border-radius:8px;font-weight:700;background:var(--press);color:var(--ink)}

#sheet{padding:10px 12px calc(12px + env(safe-area-inset-bottom))}
.modes{display:grid;grid-template-columns:repeat(5,1fr);gap:4px}
.modes button{height:62px;border-radius:12px;display:grid;justify-items:center;align-content:center;gap:4px;font-size:14px;font-weight:600;color:var(--soft)}
.modes [aria-pressed=true]{background:var(--deep);color:#fff}
.fan{display:grid;grid-template-columns:52px repeat(4,1fr);align-items:center;margin-top:8px;border-block:1px solid var(--line)}
.fan span{color:var(--soft);font-size:14px;padding-left:6px}
.fan button{height:48px;font-weight:600;color:var(--soft);position:relative}
.fan [aria-pressed=true]{color:var(--ink);font-weight:800}
.fan [aria-pressed=true]:after{content:"";position:absolute;left:22%;right:22%;bottom:-1px;height:4px;background:var(--deep)}
.fan button:disabled{opacity:.35}
.extra{display:grid;grid-template-columns:repeat(5,1fr)}
.extra button{height:48px;font-size:14px;font-weight:600;border-radius:8px}
.extra button:active{background:var(--press)}
.extra button:disabled{opacity:.35}
.foot{display:grid;grid-template-columns:1fr 1.5fr;gap:8px;margin-top:4px}
.foot button{height:58px;border-radius:12px;font-weight:700;font-size:17px;display:flex;align-items:center;justify-content:center;gap:9px}
#timer{background:var(--press)}
#power{background:var(--ink);color:var(--paper)}

dialog{border:0;padding:20px 16px calc(18px + env(safe-area-inset-bottom));width:100%;max-width:520px;margin:auto auto 0;background:var(--paper);color:var(--ink);border-radius:18px 18px 0 0}
dialog::backdrop{background:rgba(8,18,28,.5)}
dialog h2{font-size:21px;font-weight:800;margin-bottom:6px}
dialog p{color:var(--soft);font-size:15px;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.grid button,.wide{height:52px;border-radius:10px;background:var(--press);font-weight:700}
.wide{width:100%;margin-top:8px}
.plain{background:none}
.grid [aria-pressed=true]{background:var(--ink);color:var(--paper)}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<div id="app" data-mode="cool" class="off">
  <div id="field">
    <div class="layer" id="base"><div class="scale"></div><div class="num"></div></div>
    <div class="layer" id="fill"><div class="scale"></div><div class="num"></div></div>
    <div id="drag" role="slider" tabindex="0" aria-label="Temperature" aria-valuemin="17" aria-valuemax="30"></div>
    <div id="top"><span id="status" role="status">Connecting</span>
      <button id="gear" aria-label="Signal settings"><svg viewBox="0 0 24 24"><path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="3"/><circle cx="8" cy="17" r="3"/></svg></button></div>
    <button class="step" id="up" aria-label="Warmer"><svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg></button>
    <button class="step" id="down" aria-label="Cooler"><svg viewBox="0 0 24 24"><path d="M5 12h14"/></svg></button>
  </div>
  <div id="note" hidden></div>
  <div id="sheet">
    <div class="modes" role="group" aria-label="Mode">
      <button data-m="auto"><svg viewBox="0 0 24 24"><path d="M4 12a8 8 0 0 1 14-5.3L20 9M20 4v5h-5M20 12a8 8 0 0 1-14 5.3L4 15M4 20v-5h5"/></svg>Auto</button>
      <button data-m="cool"><svg viewBox="0 0 24 24"><path d="M12 3v18M4.2 7.5l15.6 9M19.8 7.5l-15.6 9M9.5 4.5 12 7l2.5-2.5M9.5 19.5 12 17l2.5 2.5"/></svg>Cool</button>
      <button data-m="dry"><svg viewBox="0 0 24 24"><path d="M12 3s6.5 7 6.5 11.5a6.5 6.5 0 0 1-13 0C5.500 10 12 3 12 3z"/></svg>Dry</button>
      <button data-m="heat"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.600 5.600 7 7M17 17l1.400 1.400M18.400 5.600 17 7M7 17l-1.400 1.400"/></svg>Heat</button>
      <button data-m="fan"><svg viewBox="0 0 24 24"><path d="M3 9h11a3 3 0 1 0-3-3M3 13h15a3 3 0 1 1-3 3M3 17h7a2 2 0 1 1-2 2"/></svg>Fan</button>
    </div>
    <div class="fan" role="group" aria-label="Fan speed"><span>Speed</span>
      <button data-f="auto">Auto</button><button data-f="low">Low</button><button data-f="med">Medium</button><button data-f="high">High</button></div>
    <div class="extra" role="group" aria-label="Remote buttons">
      <button data-a="swing">Swing</button><button data-a="direct">Louver</button><button data-a="turbo">Turbo</button><button data-a="sleep">Sleep</button><button data-a="display">Display</button></div>
    <div class="foot">
      <button id="timer"><svg viewBox="0 0 24 24"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.500 2M9.500 2h5"/></svg><span>Timer</span></button>
      <button id="power"><svg viewBox="0 0 24 24"><path d="M12 3v9M6.300 7.200a8 8 0 1 0 11.400 0"/></svg><span>Turn on</span></button>
    </div>
  </div>
</div>
<dialog id="dt" aria-labelledby="dth"><h2 id="dth"></h2><p id="dtp"></p>
  <div class="grid" id="dtg"></div><button class="wide" id="dtc">Cancel timer</button><button class="wide plain" data-close>Close</button></dialog>
<dialog id="ds" aria-labelledby="dsh"><h2 id="dsh">Signal type</h2>
  <p>Midea units use one of two signals. Keep the one your AC beeps for.</p>
  <div class="grid" style="grid-template-columns:1fr 1fr"><button data-p="coolix">Signal A</button><button data-p="midea">Signal B</button></div>
  <button class="wide plain" data-close>Close</button></dialog>
<script>
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
const LO=17,HI=30,NAME={auto:'Auto',cool:'Cooling',dry:'Drying',heat:'Heating',fan:'Fan only'},FAN={auto:'Auto',low:'Low',med:'Medium',high:'High'};
let s=null,srv=null,wait=null,busy=0,offline=false,sent=false,tried=0;
const app=$('#app');
const lvl=t=>10+(t-LO)/(HI-LO)*74;
$$('.scale').forEach(el=>{for(let t=LO;t<=HI;t++){const i=document.createElement('i');i.style.bottom=lvl(t)+'%';
  if(t%5==0||t==LO){i.className='big';const b=document.createElement('b');b.textContent=t;b.style.bottom=lvl(t)+'%';el.append(b)}el.append(i)}});
const clock=ts=>new Date(ts*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',hour12:false});

function draw(){
  if(!s)return;
  const fan=s.mode=='fan',fixed=s.mode=='auto'||s.mode=='dry';
  app.dataset.mode=s.mode;app.classList.toggle('off',!s.power);
  app.style.setProperty('--lvl',(fan?{auto:50,low:30,med:55,high:84}[s.fan]:lvl(s.temp))+'%');
  $$('.num').forEach(n=>{n.innerHTML=fan?FAN[s.fan]:s.temp+'<sup>°</sup>';n.classList.toggle('word',fan)});
  $$('.scale').forEach(e=>e.style.visibility=fan?'hidden':'');
  $('#status').textContent=offline?'Not connected':busy||wait?'Sending':s.power?NAME[s.mode]:'Off';
  const d=$('#drag');d.setAttribute('aria-valuenow',s.temp);d.setAttribute('aria-valuetext',s.temp+' degrees');d.setAttribute('aria-disabled',fan);
  $('#up').hidden=$('#down').hidden=fan;$('#up').style.display=$('#down').style.display=fan?'none':'';
  $('#up').disabled=s.temp>=HI;$('#down').disabled=s.temp<=LO;
  $$('[data-m]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.m==s.mode));
  $$('[data-f]').forEach(b=>{b.setAttribute('aria-pressed',b.dataset.f==(fixed?'auto':s.fan));b.disabled=fixed&&b.dataset.f!='auto'});
  $$('[data-a]').forEach(b=>b.disabled=!s.power);
  $$('[data-p]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.p==s.signal));
  $('#power span').textContent=s.power?'Turn off':'Turn on';
  $('#timer span').textContent=s.timer?(s.timer.power?'On ':'Off ')+clock(s.timer.at):'Timer';
  document.querySelector('meta[name=theme-color]').content=getComputedStyle(app).getPropertyValue('--pale').trim();
  note();
}
let noteKey='';
function note(){
  const n=$('#note');let key='',html='';
  if(offline){key='off';html='Can’t reach the Redmi. Check that Klima is running there and that both phones are on the same Wi-Fi.'}
  else if(s.error){key='err'+s.error;html=''}
  else if(!s.confirmed&&sent&&!busy&&!wait){
    if(tried>=2){key='aim';html='<span>Neither signal worked. Point the top edge of the Redmi at the AC, then try again.</span><div><button data-n="retry">Try again</button></div>'}
    else{key='ask'+tried;html='<span>Did the AC beep?</span><div><button data-n="yes">Yes</button><button data-n="no">No, try another signal</button></div>'}}
  if(key==noteKey)return;noteKey=key;
  n.hidden=!key;n.className=offline||key.startsWith('err')?'bad':'';
  if(key.startsWith('err'))n.textContent=s.error;else n.innerHTML=html;
}
async function call(path,body){
  busy++;draw();
  try{
    const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json();offline=false;srv=j;
    if(!wait)s={...j};else{s.error=j.error;s.timer=j.timer}
    if(j.sent)sent=true;
  }catch(e){offline=true;if(srv&&!wait)s={...srv}}
  busy--;draw();
}
const push=()=>{wait=null;return call('/api/set',{power:s.power,mode:s.mode,temp:s.temp,fan:s.fan})};
function change(p,delay=550){if(!s)return;Object.assign(s,p);clearTimeout(wait);wait=setTimeout(push,delay);draw()}
function temp(t){t=Math.max(LO,Math.min(HI,Math.round(t)));if(s&&t!=s.temp){navigator.vibrate&&navigator.vibrate(6);change({temp:t},700)}}

async function poll(){
  if(document.hidden||wait||busy||drag)return;
  try{const r=await fetch('/api/state',{cache:'no-store'});const j=await r.json();if(wait||busy||drag)return;offline=false;srv=j;s={...j}}
  catch(e){offline=true;s=s||{power:false,mode:'cool',temp:24,fan:'auto',signal:'coolix',confirmed:true}}
  draw();
}
let drag=null;const f=$('#drag');
f.onpointerdown=e=>{if(!s||s.mode=='fan')return;drag={y:e.clientY,t:s.temp};f.setPointerCapture(e.pointerId)};
f.onpointermove=e=>{if(!drag)return;const per=f.clientHeight*.74/(HI-LO);temp(drag.t+(drag.y-e.clientY)/per)};
f.onpointerup=f.onpointercancel=()=>drag=null;
f.onkeydown=e=>{if(!s||s.mode=='fan')return;const k={ArrowUp:1,ArrowRight:1,ArrowDown:-1,ArrowLeft:-1}[e.key];if(k){e.preventDefault();temp(s.temp+k)}};
$('#up').onclick=()=>s&&temp(s.temp+1);$('#down').onclick=()=>s&&temp(s.temp-1);
$$('[data-m]').forEach(b=>b.onclick=()=>change({mode:b.dataset.m}));
$$('[data-f]').forEach(b=>b.onclick=()=>change({fan:b.dataset.f}));
$$('[data-a]').forEach(b=>b.onclick=()=>call('/api/action',{name:b.dataset.a}));
$('#power').onclick=()=>s&&change({power:!s.power},0);
$('#gear').onclick=()=>$('#ds').showModal();
$$('[data-p]').forEach(b=>b.onclick=()=>{call('/api/signal',{signal:b.dataset.p,confirmed:true});$('#ds').close()});
$('#note').onclick=async e=>{const a=e.target.dataset.n;if(!a)return;
  if(a=='yes')return call('/api/signal',{signal:s.signal,confirmed:true});
  if(a=='retry')tried=0;else tried++;
  await call('/api/signal',{signal:s.signal=='coolix'?'midea':'coolix',confirmed:false,resend:true})};
$('#timer').onclick=()=>{if(!s)return;const t=s.timer,on=!s.power;
  $('#dth').textContent=t?(t.power?'Turns on at ':'Turns off at ')+clock(t.at):on?'Turn on in':'Turn off in';
  $('#dtp').textContent=t?'Pick a new time below to replace it.':on?'Starts with the mode and temperature you’ve set.':'';
  $('#dtp').hidden=!$('#dtp').textContent;$('#dtc').hidden=!t;
  $('#dtg').replaceChildren(...[[30,'30 min'],[60,'1 hour'],[120,'2 hours'],[240,'4 hours'],[480,'8 hours'],[720,'12 hours']].map(([m,l])=>{
    const b=document.createElement('button');b.textContent=l;b.onclick=()=>{call('/api/timer',{minutes:m,power:on});$('#dt').close()};return b}));
  $('#dt').showModal()};
$('#dtc').onclick=()=>{call('/api/timer',{cancel:true});$('#dt').close()};
$$('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
$$('dialog').forEach(d=>d.onclick=e=>{if(e.target==d)d.close()});
document.onvisibilitychange=poll;poll();setInterval(poll,4000);
</script>
</body>
</html>
"""
MANIFEST = json.dumps({"name": "Klima", "short_name": "Klima", "start_url": "/", "display": "standalone",
                       "background_color": "#CFE3F5", "theme_color": "#CFE3F5",
                       "icons": [{"src": "/icon.png", "sizes": "192x192", "type": "image/png"}]})


class Web(BaseHTTPRequestHandler):
    timeout = 20

    def reply(self, body, kind="application/json", code=200):
        body = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def status(self, sent=False):
        with lock:
            self.reply(json.dumps({**state, "error": error, "sent": sent}))

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/":
            self.reply(PAGE, "text/html; charset=utf-8")
        elif p == "/api/state":
            self.status()
        elif p == "/manifest.json":
            self.reply(MANIFEST, "application/manifest+json")
        elif p in ("/icon.png", "/favicon.ico"):
            self.reply(base64.b64decode(ICON), "image/png")
        else:
            self.reply("{}", code=404)

    def do_POST(self):
        # requiring JSON stops other websites from pressing buttons in the background
        if self.headers.get_content_type() != "application/json":
            return self.reply("{}", code=415)
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= 2000:
                raise ValueError("too long")
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                raise ValueError("not an object")
            sent = do(self.path, d)
        except KeyError:
            return self.reply("{}", code=404)
        except (ValueError, TypeError) as e:
            return self.reply(json.dumps({"problem": str(e)}), code=400)
        self.status(bool(sent))

    def log_message(self, *a):
        pass


def address():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 80))  # sends nothing, just asks which address is in use
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def main():
    load()
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Web)
    except OSError:
        sys.exit("Klima is already running, or something else is using port %d." % PORT)
    srv.daemon_threads = True
    if shutil.which("termux-wake-lock"):
        subprocess.Popen(["termux-wake-lock"], stdin=subprocess.DEVNULL)
    if not shutil.which("termux-infrared-transmit"):
        print("\nIR is not set up yet. Run: pkg install termux-api\n")
    threading.Thread(target=timers, daemon=True).start()
    ip = address()
    print("\nKlima is running.\n")
    print("On this phone:    http://localhost:%d" % PORT)
    print("On other phones:  http://%s:%d" % (ip, PORT) if ip else "Connect this phone to Wi-Fi, then restart Klima.")
    print("\nKeep Termux open. Press Ctrl+C to stop.\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
