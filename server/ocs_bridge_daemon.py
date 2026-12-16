#!/usr/bin/env python3
# OCS 本地动作桥守护：CDP Fetch 域拦截 /ocs-script-actions，在页面内真实派发点击/输入
import json, os, time, base64, threading, urllib.request, websocket, sys

# 用法: python ocs_bridge_daemon.py [CDP端口]   （默认取 ZHS_CDP_PORT，再默认 9222）
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("ZHS_CDP_PORT", "9222"))
_DATA = os.path.abspath(os.path.expanduser(os.environ.get("ZHS_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")))
os.makedirs(_DATA, exist_ok=True)
LOG = os.path.join(_DATA, "bridge%d.log" % PORT)
# 仅附着这些域名的页面（逗号分隔，可用 ZHS_BRIDGE_MATCH 覆盖）
MATCH = tuple(x.strip() for x in os.environ.get("ZHS_BRIDGE_MATCH", "zhihuishu.com").split(",") if x.strip())
_lock = threading.Lock()

def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    with _lock:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    print(line, flush=True)

def targets():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=4) as r:
            return [t for t in json.load(r) if t.get("type") == "page"]
    except Exception:
        return []

LOCAL_JS = r"""
(function(__d, __x, __y, __v){
  var fire=function(el,x,y){["pointerover","pointerenter","pointerdown","mousedown","pointerup","mouseup","click"].forEach(function(t){el.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:x,clientY:y,button:0}))})};
  var d=__d||{}, p=d.property, args=d.args||[];
  try{
    if(p==="mouse.click"||p==="click"){
      var x=args[0],y=args[1];
      if(typeof x!=="number"){
        var a=x;
        if(a&&a.getBoundingClientRect){var r=a.getBoundingClientRect();x=r.left+r.width/2;y=r.top+r.height/2;}
      }
      if(typeof x!=="number") return "no-pos";
      var el=document.elementFromPoint(x,y);
      if(!el) return "noel";
      fire(el,x,y);
      var inp = el.closest ? el.closest("input,textarea") : null;
      if(inp){ try{ inp.focus(); }catch(e){} window.__ZHS_LAST_INPUT__=inp; }
      return "click";
    }
    if(p==="mouse.move"||p==="mouse.down"||p==="mouse.up") return "mute";
    if(p==="keyboard.type"||p==="type"){
      var v=String(args[0]==null?"":args[0]);
      var a2=document.activeElement;
      if(!a2 || !("value" in a2) || a2===document.body || a2.tagName==="BODY"){ a2=window.__ZHS_LAST_INPUT__; }
      if(a2&&"value" in a2){
        try{
          var proto=(a2.tagName==="TEXTAREA")?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
          var setter=Object.getOwnPropertyDescriptor(proto,"value").set;
          setter.call(a2,(a2.value||"")+v);
        }catch(e){ a2.value=(a2.value||"")+v; }
        try{
          a2.dispatchEvent(new InputEvent("input",{bubbles:true,cancelable:true,inputType:"insertText",data:v}));
        }catch(e){ a2.dispatchEvent(new Event("input",{bubbles:true})); }
        a2.dispatchEvent(new Event("change",{bubbles:true}));
        try{ a2.dispatchEvent(new KeyboardEvent("keyup",{bubbles:true,key:"Unidentified"})); }catch(e){}
        return "type";
      }
      return "type-noel";
    }
    if(p==="press"||p==="keyboard.press"){
      var t2=document.activeElement||document.body,k=String(args[0]||"Enter");
      t2.dispatchEvent(new KeyboardEvent("keydown",{key:k,bubbles:true}));
      t2.dispatchEvent(new KeyboardEvent("keyup",{key:k,bubbles:true}));
      return "press";
    }
    if(p==="reload"){location.reload();return "reload";}
    return "skip:"+p;
  }catch(e){return "err:"+e.message}
})(%s)
"""

class PageBridge(threading.Thread):
    def __init__(self, tid, url):
        super().__init__(daemon=True)
        self.tid = tid; self.url = url; self.ws = None; self.id = 0

    def start_bridge(self):
        # 页面同页刷新/跳转后 ws 会断开；以前线程直接 return，页面就再也没人代派发点击了。
        while True:
            self.ws = None; self.id = 0
            self.run_once()
            time.sleep(3)

    def cmd(self, method, **params):
        self.id += 1; mid = self.id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(m["error"])
                return m.get("result", {})

    def run(self):
        self.start_bridge()

    def run_once(self):
        try:
            self.ws = websocket.create_connection(self.ws_url(), timeout=120, suppress_origin=True)
        except Exception as e:
            log("attach-fail", self.url[:50], e); return
        try:
            self.cmd("Fetch.enable", patterns=[{"urlPattern": "*ocs-script-actions*", "requestStage": "Request"}])
            log("attached", self.url[:70])
        except Exception as e:
            log("enable-fail", e); return
        self.ws.settimeout(2.0)
        idle = 0
        while True:
            try:
                m = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                # 空闲不退出：以前 90 次 2s 超时就 return，3 分钟没动作后桥接挂掉，
                # 之后 OCS 的点击没人代派发，表现为「脚本挂了」。
                continue
            except Exception:
                log("conn-exit", self.url[:50]); return
            idle = 0
            if m.get("method") == "Fetch.requestPaused":
                self.handle(m["params"])

    def ws_url(self):
        for t in targets():
            if t["id"] == self.tid:
                return t["webSocketDebuggerUrl"]
        raise RuntimeError("target gone")

    def handle(self, p):
        rid = p["requestId"]
        body = p.get("request", {}).get("postData") or "{}"
        out = "bad"
        try:
            d = json.loads(body)
            prop = d.get("property", "")
            args = d.get("args") or []
            if prop in ("mouse.click", "click") and len(args) >= 2 and isinstance(args[0], (int, float)) and isinstance(args[1], (int, float)):
                # 使用 CDP Input.dispatchMouseEvent 派发 isTrusted=true 的真实浏览器点击（不动系统鼠标、不抢前台），
                # 解决 ElementUI 多选题 el-checkbox 对合成 MouseEvent 不响应导致答题卡不变蓝的问题。
                x, y = float(args[0]), float(args[1])
                self.cmd("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
                self.cmd("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
                self.cmd("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
                out = "cdp-click"
            else:
                out = self.cmd("Runtime.evaluate", expression=LOCAL_JS % json.dumps(d), returnByValue=True)["result"].get("value")
        except Exception as e:
            out = "exc:" + str(e)[:60]
        try:
            self.cmd("Fetch.fulfillRequest", requestId=rid, responseCode=200,
                     responseHeaders=[{"name": "Content-Type", "value": "application/json"}],
                     body=base64.b64encode(json.dumps(str(out)).encode()).decode())
        except Exception:
            pass
        log("act", str(out)[:40])

def main():
    seen = {}
    log("daemon start")
    while True:
        for t in targets():
            u = t.get("url", "")
            if not any(k in u for k in MATCH):
                continue
            key = (t["id"], t.get("webSocketDebuggerUrl"))
            th = seen.get(key)
            if th and th.is_alive():
                continue
            th = PageBridge(t["id"], u)
            seen[key] = th
            th.start()
        time.sleep(3)

if __name__ == "__main__":
    main()
