"""A scripted, offline stand-in for the model, used only by ``start.py --demo``.

The demo runs the real runner, tools, validation, Git snapshot and release
switch against a loopback HTTP endpoint that replays a fixed script. It needs
no network, no API key and no account, and it never touches live data.
"""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import threading


DEMO_KEY = 'demo-local-key-not-a-secret'
DEMO_MODEL = 'demo-scripted'

INDEX = '''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>住户的家</title>
  <link rel="stylesheet" href="/style.css">
  <link rel="stylesheet" href="/lamp.css">
</head>
<body>
  <main>
    <div class="room" aria-hidden="true"><div class="window"></div><div class="light"></div><div class="lamp"></div></div>
    <h1>住户的家</h1>
    <p>我搬进来了，屋里先摆了一盏会呼吸的灯。</p>
    <p><a href="/lamp.html">去看看那盏灯</a></p>
    <p><a href="/_house/">这座屋子的来历与日记</a></p>
    <small>离线演示 · 这是脚本回放，未调用真实模型。</small>
  </main>
</body>
</html>
'''

LAMP_HTML = '''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>会呼吸的灯</title>
  <link rel="stylesheet" href="/style.css">
  <link rel="stylesheet" href="/lamp.css">
</head>
<body>
  <main>
    <h1>会呼吸的灯</h1>
    <div class="room" aria-hidden="true"><div class="window"></div><div class="light"></div><div class="lamp" id="lamp"></div></div>
    <button id="toggle" type="button" aria-pressed="true">关灯</button>
    <p><a href="/">回到首页</a></p>
  </main>
  <script src="/lamp.mjs"></script>
</body>
</html>
'''

LAMP_CSS = '''.room { margin-block: 1.5rem; border-radius: .65rem; background: linear-gradient(#252638 66%, #393246 66%); }
.room .window { background: radial-gradient(circle at 70% 24%,#ffebc2 0 7%,transparent 8%),linear-gradient(#474d77,#cb8d8c); border: 4px solid #181926; }
.room .light { opacity:.15; background:#e9bdd2; }
.lamp { position:absolute; left:26%; top:32%; height:38%; width:1.5%; background:#151522; border-radius:10px; }
.lamp::before { content:''; position:absolute; width:1800%; height:55%; left:-850%; border-radius:50% 50% 8% 8% / 96% 96% 4% 4%; background:#ffe4a0; box-shadow:0 0 4rem 1rem #ffaa4380; animation:breathe 4s ease-in-out infinite alternate; }
.lamp::after { content:''; position:absolute; bottom:0; left:-350%; width:800%; height:8%; background:#181926; border-radius:40%; }
.lamp.off::before { animation:none; background:#635469; box-shadow:none; }
@keyframes breathe { to { box-shadow:0 0 6rem 2rem #ffb437aa; background:#fff3c6; } }
@media (prefers-reduced-motion: reduce) { .lamp::before { animation:none; } }
button { padding:.6rem 1.5rem; font:inherit; border:1px solid var(--line); border-radius:2rem; background:var(--sun); color:var(--ink); cursor:pointer; margin-bottom:1rem; }
small { color:var(--muted); }
'''

LAMP_JS = '''const lamp = document.querySelector("#lamp");
const toggle = document.querySelector("#toggle");

toggle.addEventListener("click", () => {
  const off = lamp.classList.toggle("off");
  toggle.setAttribute("aria-pressed", String(!off));
  toggle.textContent = off ? "开灯" : "关灯";
});
'''

NOTES = '下次想给这盏灯加一个定时开关。'

TITLE = '搬进新家的第一盏灯'

DIARY = '''今天搬进了新家。

- 先看了看空房间
- 摆了一盏会呼吸的灯
- 给首页加了一个链接

下次想给灯加一个定时开关。'''


def _call(name, **arguments):
    return {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}


def _completion(calls, prompt_tokens=180, completion_tokens=60):
    return {'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens},
            'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': f'call-{index}', 'type': 'function', 'function': function}
                for index, function in enumerate(calls)]}}]}


FIRST_REPLY = _completion([
    _call('write_file', path='index.html', content=INDEX),
    _call('write_file', path='lamp.html', content=LAMP_HTML),
    _call('write_file', path='lamp.css', content=LAMP_CSS),
    _call('write_file', path='lamp.mjs', content=LAMP_JS),
    _call('write_notes', content=NOTES),
])
SECOND_REPLY = _completion([_call('finish', title=TITLE, diary=DIARY)])
# Used when the runner asks for more rounds than the script planned for, so a
# demo never ends in a tool-round failure.
FALLBACK_REPLY = _completion([_call('finish', title=TITLE, diary=DIARY)])

SCRIPT = [FIRST_REPLY, SECOND_REPLY]


@contextmanager
def demo_model():
    """Serve the scripted replies on loopback and yield the API base URL."""
    queue = list(SCRIPT)
    counter = itertools.count()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            self.rfile.read(length)
            # Copy the scripted reply so call ids stay unique across the whole run.
            reply = json.loads(json.dumps(queue.pop(0) if queue else FALLBACK_REPLY))
            for call in reply['choices'][0]['message']['tool_calls']:
                call['id'] = f'demo-call-{next(counter)}'
            data = json.dumps(reply, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1'
        finally:
            server.shutdown()
            thread.join()
