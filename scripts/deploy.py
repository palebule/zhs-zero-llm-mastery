#!/usr/bin/env python3
"""把 userscripts/ 下的脚本一键安装/更新到 ScriptCat（经 Chrome CDP 自动点「安装/更新」）。

用法: python3 scripts/deploy.py [脚本文件名 ...]      默认两个脚本都部署
环境变量:
  ZHS_CDP_PORT         Chrome 调试端口（默认 9222）
  ZHS_SCRIPTCAT_ID     ScriptCat 扩展 ID（默认 Chrome 商店版 ID）
  ZHS_DEPLOY_PORT      临时静态服务端口（默认 5211）
若自动点击失败，直接在浏览器里打开 userscripts/*.user.js 的 raw 文件，ScriptCat 会弹出安装页。
"""
import functools, http.server, json, os, sys, threading, time, urllib.parse, urllib.request

import websocket

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC = os.path.join(ROOT, "userscripts")
CDP = int(os.environ.get("ZHS_CDP_PORT", "9222"))
EXT = os.environ.get("ZHS_SCRIPTCAT_ID", "ndcooeababalnlpkfedmmbbbgkljhpjf")
DPORT = int(os.environ.get("ZHS_DEPLOY_PORT", "5211"))
files = sys.argv[1:] or ["zhs_mastery_v2.user.js", "zhs_official_bank_collector.user.js"]


def api(path, method="GET"):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (CDP, path), method=method)
    return json.load(urllib.request.urlopen(req))


handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=SRC)
handler.log_message = lambda *a, **k: None
srv = http.server.ThreadingHTTPServer(("127.0.0.1", DPORT), handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

for fname in files:
    url = "http://127.0.0.1:%d/%s" % (DPORT, fname)
    page = "chrome-extension://%s/src/install.html?url=%s" % (EXT, url)
    t = api("/json/new?" + urllib.parse.quote(page, safe=":/?=&"), "PUT")
    time.sleep(4)
    tab = [x for x in api("/json/list") if x["id"] == t["id"]]
    if not tab:
        print(fname, ": tab gone"); continue
    ws = websocket.create_connection(tab[0]["webSocketDebuggerUrl"], timeout=30, suppress_origin=True)
    n = [0]

    def js(e):
        n[0] += 1
        ws.send(json.dumps({"id": n[0], "method": "Runtime.evaluate",
                            "params": {"expression": e, "returnByValue": True, "awaitPromise": True}}))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == n[0]:
                return (r.get("result", {}).get("result", {}) or {}).get("value")

    click = ("(function(){var b=Array.from(document.querySelectorAll('button')).find(x=>"
             "/^(安装|更新|Install|Update)$/.test((x.innerText||'').trim()));"
             "if(b){b.click();return b.innerText}return 'nobtn'})()")
    print(fname, "clicked:", js(click))
    time.sleep(3)
    try:
        api("/json/close/" + t["id"])
    except Exception:
        pass
    ws.close()
srv.shutdown()
