#!/usr/bin/env python3
"""ScriptCat / OCS 控制：切换 OCS 答题器模式、重置刷课状态、跳转课程 URL（经 Chrome CDP）。

用法: ocs_control.py <local|hybrid> <reset:0|1> <target_url|""> <chrome_was_running:0|1>
环境变量:
  ZHS_CDP_PORT   Chrome 远程调试端口（默认 9222）
  ZHS_OCS_UUID   ScriptCat 中「OCS 网课助手」脚本的 UUID；未设置则跳过模式切换
                 （ScriptCat 管理页 → 脚本详情 URL 末尾 / 脚本信息中可见）
"""
import os
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import websocket

mode, reset_flag, target_url, chrome_was_running = sys.argv[1:5]
CDP_PORT = int(os.environ.get("ZHS_CDP_PORT", "9222"))
OCS_UUID = os.environ.get("ZHS_OCS_UUID", "").strip()
KEY_DISABLED = "common.settings.disabledAnswererWrapperNames"
DISABLED_VAL = ["豆包网页版", "DeepSeek官方", "千问"] if mode == "local" else ["豆包网页版", "DeepSeek官方"]

def cdp_eval(ws_url, expr):
    ws = websocket.create_connection(ws_url, timeout=15, suppress_origin=True)
    try:
        ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expr, "returnByValue": True, "awaitPromise": True}
        }))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == 1:
                res = r.get("result", {})
                if "exceptionDetails" in res:
                    raise RuntimeError(json.dumps(res["exceptionDetails"], ensure_ascii=False))
                return (res.get("result") or {}).get("value")
    finally:
        ws.close()

tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list"))
off = next((t for t in tabs if "offscreen.html" in t.get("url", "")), None)
sw = next((t for t in tabs if "service_worker.js" in t.get("url", "")), None)
if (OCS_UUID or reset_flag == "1") and (not off or not sw):
    raise SystemExit("找不到 ScriptCat offscreen.html 或 service_worker.js")

if OCS_UUID:
    set_expr = f"""(async () => {{
      const res = await chrome.runtime.sendMessage({{
        action: "serviceWorker/value/setScriptValues",
        data: {{
          uuid: {json.dumps(OCS_UUID)},
          keyValuePairs: [[{json.dumps(KEY_DISABLED)}, [0, {json.dumps(DISABLED_VAL, ensure_ascii=False)}]]],
          isReplace: false,
          ts: Date.now()
        }}
      }});
      return JSON.stringify(res || null);
    }})()"""
    ocs_res = cdp_eval(off["webSocketDebuggerUrl"], set_expr)

    # 验证持久化读回
    time.sleep(0.3)
    verify_expr = f"""(async () => {{
      const all = await chrome.storage.local.get(["value:{OCS_UUID}"]);
      const d = (all["value:{OCS_UUID}"] || {{}}).data || {{}};
      return JSON.stringify(d[{json.dumps(KEY_DISABLED)}] || null);
    }})()"""
    ocs_now = cdp_eval(sw["webSocketDebuggerUrl"], verify_expr)
    print(f"[zhs] OCS mode={mode} disabled={ocs_now} ack={ocs_res}")
else:
    print("[zhs] 未设置 ZHS_OCS_UUID，跳过 OCS 答题器模式切换（请在 OCS 设置里手动只启用本地题库）")

if reset_flag == "1":
    m_url = re.search(r"/knowledgeStudy/(\d+)/", target_url or "")
    url_cid = m_url.group(1) if m_url else ""
    inspect_expr = """(async () => {
      const all = await chrome.storage.local.get(null);
      let zmaUuid = "";
      for (const [k, v] of Object.entries(all)) {
        if (k.startsWith("script:") && v && v.namespace === "zhs-mastery-ocs") {
          zmaUuid = v.uuid;
          break;
        }
      }
      if (!zmaUuid) return JSON.stringify({error: "no_zma_script"});
      const data = (all["value:" + zmaUuid] || {}).data || {};
      return JSON.stringify({uuid: zmaUuid, data});
    })()"""
    info = json.loads(cdp_eval(sw["webSocketDebuggerUrl"], inspect_expr))
    if info.get("error"):
        print(f"[zhs] reset skipped: {info['error']}")
    else:
        zma_uuid = info["uuid"]
        data = info.get("data") or {}
        ctx = data.get("zma2_ctx") or {}
        cid = url_cid or str(ctx.get("courseId") or "")
        target_keys = []
        if cid and f"zma2_state_{cid}" in data:
            target_keys.append(f"zma2_state_{cid}")
        if "zma2_state" in data and (not cid or not (data["zma2_state"] or {}).get("courseId") or str((data["zma2_state"] or {}).get("courseId")) == cid):
            target_keys.append("zma2_state")
        if cid and f"zma2_state_{cid}" not in target_keys and "zma2_state" not in target_keys:
            target_keys.append(f"zma2_state_{cid}")

        pairs = []
        summary = []
        for sk in target_keys:
            st = dict(data.get(sk) or {})
            old_att = len(st.get("attempts") or {})
            old_skip = len([k for k, v in (st.get("skip") or {}).items() if v != "noquiz"])
            st["attempts"] = {}
            st["skip"] = {k: v for k, v in (st.get("skip") or {}).items() if v == "noquiz"}
            st["retryPass"] = 0
            st["_reported"] = False
            st["cur"] = None
            pairs.append([sk, [0, st]])
            summary.append(f"{sk}(attempts:{old_att}->0,skip:{old_skip}->0)")

        if pairs:
            reset_expr = f"""(async () => {{
              const res = await chrome.runtime.sendMessage({{
                action: "serviceWorker/value/setScriptValues",
                data: {{
                  uuid: {json.dumps(zma_uuid)},
                  keyValuePairs: {json.dumps(pairs, ensure_ascii=False)},
                  isReplace: false,
                  ts: Date.now()
                }}
              }});
              return JSON.stringify(res || null);
            }})()"""
            r_ack = cdp_eval(off["webSocketDebuggerUrl"], reset_expr)
            print(f"[zhs] reset ok: {', '.join(summary)} ack={r_ack}")

if target_url and chrome_was_running == "1":
    zhs_tab = next((t for t in tabs if t.get("type") == "page" and "zhihuishu.com" in t.get("url", "")), None)
    if zhs_tab:
        ws = websocket.create_connection(zhs_tab["webSocketDebuggerUrl"], timeout=15, suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 2, "method": "Page.navigate", "params": {"url": target_url}}))
            while True:
                r = json.loads(ws.recv())
                if r.get("id") == 2:
                    break
        finally:
            ws.close()
        print(f"[zhs] navigated tab to {target_url}")
    else:
        enc = urllib.parse.quote(target_url, safe=":/?&=#")
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{CDP_PORT}/json/new?{enc}", method="PUT")).read()
        print(f"[zhs] opened new tab {target_url}")
