#!/usr/bin/env python3
"""
ft_ticker.py — party top-band message ticker for FlaschenTaschen

A dead-simple, self-contained HTTP server + animator that puts text across the
TOP rows of the FlaschenTaschen display. Keep the web page open on your phone
and fire messages at will — they scroll automatically if too wide to fit.

It draws on a high overlay layer (default 4), leaving the rest of the display
(e.g. the KNOB now-playing art on layer 0) showing through underneath.

Run it on any machine that can reach the FT on the NB LAN:
    python3 ft_ticker.py
Then open http://<this-host>:8899/ on your phone.

At NB it runs as ft-ticker.service on beyla, exposed on the LAN at
http://beyla:8899/ and publicly at https://ft.nthmost.net/ (Apache reverse
proxy on zephyr -> beyla over WireGuard).

Endpoints:
  GET  /           Mobile message console
  GET  /status     Current message state (JSON)
  POST /msg        {"text": "...", "r":0,"g":255,"b":200, "speed":2}
  POST /hearts     {"r":255,"g":60,"b":120, "speed":1.5}
  POST /stars      {"r":255,"g":215,"b":0, "speed":1.5}
  POST /speed      {"speed": 4}   (live, no scroll reset)
  POST /clear      Stop the ticker and clear the band

The write endpoints (/msg, /hearts) are lightly rate-limited per client IP
(honoring X-Forwarded-For behind the proxy) so a runaway script can't flood
the display. /speed and /clear are not limited.
"""

import argparse
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw, ImageFont

FT_HOST = '10.21.1.201'
FT_PORT = 1337
FT_W    = 45
FT_H    = 35

LAYER     = 4    # high overlay layer; black (0,0,0) pixels are transparent, so
                 # the rest of the display (now-playing pattern) shows through
BAND_TOP  = 0    # y of the top band
POST_MIN_INTERVAL = 0.5  # seconds between /msg|/hearts posts per client IP
# Opaque "black" backing for the band: FT treats ONLY exact (0,0,0) as
# transparent, so (1,1,1) reads as black but hides the pattern underneath.
# This is what blanks the pattern behind the text/hearts the instant you send,
# while leaving the rest of the display untouched.
BAND_BG   = (1, 1, 1)
BAND_H    = 11   # height of the band in pixels (fits one ~8px line)
SPEED     = 2    # default scroll pixels per frame
FPS       = 20   # animation frames per second
GAP       = FT_W # blank gap after the message before it loops

# A short list of font candidates; first that loads wins. The PIL bitmap
# default is the crispest at this size but the TTFs scroll fine too.
FONT_CANDIDATES = [
    ('/System/Library/Fonts/Monaco.ttf', 9),
    ('/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf', 8),
    ('/System/Library/Fonts/Menlo.ttc', 9),
]

# ---- shared state -----------------------------------------------------------
_lock = threading.Lock()
_state = {
    'mode':  'text',   # 'text' or 'hearts'
    'text':  '',
    'color': (0, 255, 200),
    'speed': SPEED,
    'gen':   0,        # bumps on every new message; animator restarts scroll
    'active': False,
}
_last_post = {}        # client_ip -> last /msg|/hearts timestamp (rate limit)

# 7x6 pixel heart
HEART = [
    "0110110",
    "1111111",
    "1111111",
    "0111110",
    "0011100",
    "0001000",
]

# 7x6 pixel star (5-point)
STAR = [
    "0001000",
    "0011100",
    "1111111",
    "0111110",
    "0011100",
    "0110110",
]

# scrolling glyph patterns, keyed by mode name
PATTERNS = {'hearts': HEART, 'stars': STAR}


def _load_font():
    for path, size in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


FONT = _load_font()


def _send(img, layer=None):
    """Send a 45x35 RGB frame to FT on the given layer (default: overlay LAYER)."""
    lyr = LAYER if layer is None else layer
    header = f'P6\n{FT_W} {FT_H}\n#FT: 0 0 {lyr}\n255\n'.encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(header + img.tobytes(), (FT_HOST, FT_PORT))
    finally:
        s.close()


def _render_strip(text, color):
    """Render text to a (width, BAND_H) RGB strip on black. Width >= FT_W."""
    # measure
    tmp = Image.new('RGB', (1, 1))
    d = ImageDraw.Draw(tmp)
    try:
        box = d.textbbox((0, 0), text, font=FONT)
        tw = box[2] - box[0]
        th = box[3] - box[1]
        oy = box[1]
    except Exception:
        tw, th = d.textsize(text, font=FONT)
        oy = 0
    w = max(FT_W, tw)
    strip = Image.new('RGB', (w, BAND_H), BAND_BG)
    sd = ImageDraw.Draw(strip)
    y = max(0, (BAND_H - th) // 2) - oy
    sd.text((0, y), text, fill=color, font=FONT)
    return strip, tw


def _render_glyph_strip(glyph, color):
    """One seamlessly-tileable cell of a glyph (glyph + spacing), height BAND_H."""
    gw, gh = len(glyph[0]), len(glyph)
    spacing = 4                       # blank px between glyphs
    cell_w = gw + spacing
    strip = Image.new('RGB', (cell_w, BAND_H), BAND_BG)
    px = strip.load()
    y0 = max(0, (BAND_H - gh) // 2)
    for ry, row in enumerate(glyph):
        for rx, c in enumerate(row):
            if c == '1':
                px[rx, y0 + ry] = color
    return strip, cell_w             # period == cell_w (seamless tiling)


def _frame_from_strip(strip, x_off, gap=GAP):
    """Compose the visible 45-wide window of a strip into a full FT frame."""
    frame = Image.new('RGB', (FT_W, FT_H), (0, 0, 0))  # outside band = transparent
    window = Image.new('RGB', (FT_W, BAND_H), BAND_BG)  # band = opaque backing
    sw = strip.width
    # tile the strip (+gap) so it wraps seamlessly
    period = sw + gap
    x = x_off % period
    # paste enough repetitions to fill the 45px window (handles narrow cells too)
    start = -x
    while start < FT_W:
        window.paste(strip, (start, 0))
        start += period
    frame.paste(window, (0, BAND_TOP))
    return frame


def _clear():
    _send(Image.new('RGB', (FT_W, FT_H), (0, 0, 0)))


def animator():
    """Persistent loop: scrolls the current message, keeps the layer alive."""
    last_gen = -1
    strip = None
    text_w = 0
    x = 0
    last_static_send = 0.0
    period = 1.0 / FPS

    while True:
        with _lock:
            st = dict(_state)

        if not st['active'] or (st['mode'] == 'text' and not st['text']):
            time.sleep(0.1)
            continue

        if st['gen'] != last_gen:
            last_gen = st['gen']
            if st['mode'] in PATTERNS:
                strip, _ = _render_glyph_strip(PATTERNS[st['mode']], st['color'])
                text_w = FT_W + 1     # force the scrolling path
            else:
                strip, text_w = _render_strip(st['text'], st['color'])
            x = 0
            last_static_send = 0.0

        if st['mode'] in PATTERNS:
            frame = _frame_from_strip(strip, int(x), gap=0)  # seamless river
            _send(frame)
            x += float(st['speed'])
            time.sleep(period)
            continue

        scrolls = text_w > FT_W
        if scrolls:
            frame = _frame_from_strip(strip, int(x))
            _send(frame)
            x += float(st['speed'])   # sub-pixel accumulation -> fine slow speeds
            time.sleep(period)
        else:
            # fits: center it and just keep it alive (beat FT's layer GC)
            now = time.time()
            if now - last_static_send > 3.0:
                frame = Image.new('RGB', (FT_W, FT_H), (0, 0, 0))
                band = Image.new('RGB', (FT_W, BAND_H), BAND_BG)  # opaque backing
                fx = (FT_W - text_w) // 2
                band.paste(strip, (fx, 0))
                frame.paste(band, (0, BAND_TOP))
                _send(frame)
                last_static_send = now
            time.sleep(0.2)


# ---- web --------------------------------------------------------------------
PAGE = '''<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>FT Ticker</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
  body{font-family:system-ui,sans-serif;background:#0d0d14;color:#eee;
       padding:18px;max-width:520px;margin:0 auto}
  h1{font-size:1.1em;color:#0fe0b8;margin-bottom:12px;letter-spacing:.5px}
  textarea{width:100%;height:90px;font-size:1.3em;padding:12px;border-radius:10px;
       border:2px solid #333;background:#15151f;color:#fff;resize:none}
  textarea:focus{outline:none;border-color:#0fe0b8}
  .swatches{display:flex;gap:8px;margin:12px 0;flex-wrap:wrap}
  .sw{width:42px;height:42px;border-radius:50%;border:3px solid #222;cursor:pointer}
  .sw.active{border-color:#fff;box-shadow:0 0 10px #fff6}
  .row{display:flex;gap:10px;align-items:center;margin:12px 0}
  label{font-size:.85em;color:#999}
  input[type=range]{flex:1}
  .btns{display:flex;gap:10px;margin-top:14px}
  button{flex:1;padding:16px;border:none;border-radius:12px;font-size:1.15em;
       font-weight:700;cursor:pointer}
  .send{background:#0fe0b8;color:#08221d}
  .hearts{background:#ff3c78;color:#fff;flex:0 0 100px}
  .stars{background:#ffcf33;color:#2a2200;flex:0 0 100px}
  .clear{background:#3a2030;color:#ff8da3;flex:0 0 80px}
  .msg{margin-top:12px;min-height:1.3em;font-size:.9em;text-align:center}
  .ok{color:#0fe0b8}.err{color:#ff6b6b}
  .quick{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}
  .quick button{flex:1 1 30%;padding:10px;background:#1c1c28;color:#bbb;
       font-size:.9em;font-weight:600}
</style>
</head><body>
<h1>&#127881; FLASCHENTASCHEN TICKER</h1>
<textarea id="t" placeholder="Type a message for the top of the display..." autofocus></textarea>
<div class="swatches" id="sw"></div>
<div class="row"><label>Speed</label>
  <input type="range" id="spd" min="0.2" max="16" step="0.1" value="2">
  <span id="spdval" style="font-size:.85em;color:#0fe0b8;min-width:5.5em;text-align:right">2.0 px/f</span></div>
<div class="btns">
  <button class="send" id="send">Send &#9650;</button>
  <button class="hearts" id="hearts">&#9829; Hearts</button>
  <button class="stars" id="stars">&#9733; Stars</button>
  <button class="clear" id="clr">Clear</button>
</div>
<div class="quick" id="quick"></div>
<div class="msg" id="m"></div>
<script>
const COLORS=[[15,224,184],[255,255,255],[255,60,120],[255,180,0],
              [120,120,255],[120,255,80],[255,90,30]];
const PRESETS=["WELCOME!","BE EXCELLENT TO EACH OTHER",
               "MESS WITH THE BEST DIE LIKE THE REST","LOVE MAKES A FAMILY",
               "WHAT COULD GO RIGHT?","♥ NOISEBRIDGE ♥"];
let color=COLORS[0];
const swEl=document.getElementById('sw');
COLORS.forEach((c,i)=>{const d=document.createElement('div');d.className='sw'+(i==0?' active':'');
  d.style.background=`rgb(${c[0]},${c[1]},${c[2]})`;
  d.onclick=()=>{color=c;document.querySelectorAll('.sw').forEach(s=>s.classList.remove('active'));d.classList.add('active');};
  swEl.appendChild(d);});
const qEl=document.getElementById('quick');
PRESETS.forEach(p=>{const b=document.createElement('button');b.textContent=p;
  b.onclick=()=>{document.getElementById('t').value=p;};qEl.appendChild(b);});
const m=document.getElementById('m');
async function post(url,body){const r=await fetch(url,{method:'POST',
  headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return r.json();}
const spd=document.getElementById('spd'),spdval=document.getElementById('spdval');
function fmtSpeed(v){let lbl=v<1?'crawl':v<3?'slow':v<7?'medium':v<12?'fast':'zoom';
  return v.toFixed(1)+' px/f · '+lbl;}
spd.addEventListener('input',()=>{spdval.textContent=fmtSpeed(+spd.value);
  post('speed',{speed:+spd.value}).catch(()=>{});});  // live, no scroll reset
spdval.textContent=fmtSpeed(+spd.value);
document.getElementById('send').onclick=async()=>{
  const text=document.getElementById('t').value.trim();
  if(!text){m.className='msg err';m.textContent='Type something first';return;}
  m.className='msg';m.textContent='Sending...';
  try{await post('msg',{text,r:color[0],g:color[1],b:color[2],
    speed:+document.getElementById('spd').value});
    m.className='msg ok';m.textContent='✓ On the wall: '+text;}
  catch(e){m.className='msg err';m.textContent=e.message;}};
document.getElementById('hearts').onclick=async()=>{
  m.className='msg';m.textContent='Sending hearts...';
  try{await post('hearts',{r:color[0],g:color[1],b:color[2],
    speed:+document.getElementById('spd').value});
    m.className='msg ok';m.textContent='♥ hearts flowing';}
  catch(e){m.className='msg err';m.textContent=e.message;}};
document.getElementById('stars').onclick=async()=>{
  m.className='msg';m.textContent='Sending stars...';
  try{await post('stars',{r:color[0],g:color[1],b:color[2],
    speed:+document.getElementById('spd').value});
    m.className='msg ok';m.textContent='★ stars flowing';}
  catch(e){m.className='msg err';m.textContent=e.message;}};
document.getElementById('clr').onclick=async()=>{
  try{await post('clear',{});m.className='msg ok';m.textContent='Cleared';}
  catch(e){m.className='msg err';m.textContent=e.message;}};
</script>
</body></html>'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get('Content-Length', 0))
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return None

    def _client_ip(self):
        # behind the zephyr Apache proxy the real client is in X-Forwarded-For
        xff = self.headers.get('X-Forwarded-For')
        if xff:
            return xff.split(',')[0].strip()
        return self.client_address[0]

    def _throttled(self):
        """True (and sends 429) if this client posted too recently."""
        ip = self._client_ip()
        now = time.time()
        with _lock:
            last = _last_post.get(ip, 0.0)
            if now - last < POST_MIN_INTERVAL:
                self._json(429, {'error': 'slow down', 'retry_after': POST_MIN_INTERVAL})
                return True
            _last_post[ip] = now
        return False

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            b = PAGE.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path == '/status':
            with _lock:
                st = dict(_state)
                st['color'] = list(st['color'])
            self._json(200, st)
        else:
            self._json(404, {'error': 'not found'})

    def do_POST(self):
        body = self._body()
        if body is None:
            self._json(400, {'error': 'bad json'})
            return
        if self.path == '/msg':
            if self._throttled():
                return
            text = (body.get('text') or '').strip()
            if not text:
                self._json(400, {'error': 'text required'})
                return
            text = text[:200]  # cap length
            color = (int(body.get('r', 0)), int(body.get('g', 255)), int(body.get('b', 200)))
            speed = max(0.1, min(20.0, float(body.get('speed', SPEED))))
            with _lock:
                _state.update(mode='text', text=text, color=color, speed=speed,
                              gen=_state['gen'] + 1, active=True)
            print(f'[ticker] {color} spd={speed}: {text!r}')
            self._json(200, {'ok': True, 'text': text})
        elif self.path == '/hearts':
            if self._throttled():
                return
            color = (int(body.get('r', 255)), int(body.get('g', 60)), int(body.get('b', 120)))
            speed = max(0.1, min(20.0, float(body.get('speed', SPEED))))
            with _lock:
                _state.update(mode='hearts', color=color, speed=speed,
                              gen=_state['gen'] + 1, active=True)
            print(f'[ticker] hearts {color} spd={speed}')
            self._json(200, {'ok': True, 'mode': 'hearts'})
        elif self.path == '/stars':
            if self._throttled():
                return
            color = (int(body.get('r', 255)), int(body.get('g', 215)), int(body.get('b', 0)))
            speed = max(0.1, min(20.0, float(body.get('speed', SPEED))))
            with _lock:
                _state.update(mode='stars', color=color, speed=speed,
                              gen=_state['gen'] + 1, active=True)
            print(f'[ticker] stars {color} spd={speed}')
            self._json(200, {'ok': True, 'mode': 'stars'})
        elif self.path == '/speed':
            # adjust scroll speed live without restarting the scroll position
            speed = max(0.1, min(20.0, float(body.get('speed', SPEED))))
            with _lock:
                _state['speed'] = speed
            self._json(200, {'ok': True, 'speed': speed})
        elif self.path == '/clear':
            with _lock:
                _state['active'] = False
                _state['text'] = ''
            _clear()
            print('[ticker] cleared')
            self._json(200, {'ok': True})
        else:
            self._json(404, {'error': 'not found'})


def main():
    global LAYER, BAND_H, FT_HOST
    ap = argparse.ArgumentParser(description='FlaschenTaschen top-band party ticker')
    ap.add_argument('--port', type=int, default=8899)
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--ft', default=FT_HOST, help='FlaschenTaschen IP')
    ap.add_argument('--layer', type=int, default=LAYER)
    ap.add_argument('--rows', type=int, default=BAND_H, help='band height in px')
    args = ap.parse_args()

    FT_HOST = args.ft
    LAYER = args.layer
    BAND_H = args.rows

    threading.Thread(target=animator, daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f'ft_ticker: console at http://{args.host}:{args.port}/  ->  FT {FT_HOST}:{FT_PORT} layer {LAYER}')
    print(f'ft_ticker: open this on your phone and fire messages at will')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nbye')
        _clear()
        srv.server_close()


if __name__ == '__main__':
    main()
