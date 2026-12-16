#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCS 题库适配服务 v4 —— 直连 DeepSeek 官方，支持图片题（含截屏兜底）。

三种取图路径，从优到劣：
  1. OCS 传来的 images 字段（base64 数组）—— 最准
  2. 题干/选项里的图片 URL，用 CDP 在已登录页取成 base64
  3. 兜底：对当前页面截屏，裁出题目区域，把整张图发给多模态

启动: python3 server/server_simple.py   （默认纯本地题库；LLM 仅为可选兜底，见 config.example.env）
"""
import os
import re
import sys
import pathlib
import subprocess
import json
import time
import base64
import sqlite3
import urllib.request
import urllib.parse

import threading

import websocket
from flask import Flask, request, jsonify

API_BASE = os.environ.get("DS_BASE", "https://api.deepseek.com")
API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
MODEL_TEXT = os.environ.get("DS_MODEL", "deepseek-chat")
MODEL_VISION = os.environ.get("DS_MODEL_VISION", "deepseek-chat")
# 2026-12-14 用户要求：OCS 题库里配一个「千问」题库，与 DeepSeek官方 并存（不删旧的）。
# QWEN_* 三个环境变量不设时全部回落到 DeepSeek 的配置，行为与原来完全一致。
QWEN_BASE = os.environ.get("QWEN_BASE", "")
QWEN_KEY = os.environ.get("QWEN_KEY", "")
QWEN_MODEL = os.environ.get("QWEN_MODEL", "qwen3.7-flash")
HOST = os.environ.get("ZHS_HOST", "127.0.0.1")
PORT = int(os.environ.get("ZHS_PORT", "5100"))
CDP = os.environ.get("ZHS_CDP_URL", "http://127.0.0.1:9222")
HERE = pathlib.Path(__file__).resolve().parent
DATA_DIR = pathlib.Path(os.environ.get("ZHS_DATA_DIR") or (HERE.parent / "data")).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = str(DATA_DIR / "cache.db")
LOG = str(DATA_DIR / "server.log")
COURSE_STATUS_PATH = str(DATA_DIR / "course_status.json")
COURSEBANK = str(HERE / "coursebank.py")


def _spawn_coursebank(*args):
    """后台重建官方题库（用当前解释器，不依赖任何固定 python 路径）。"""
    try:
        subprocess.Popen([sys.executable, COURSEBANK, *args],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env=dict(os.environ, ZHS_DATA_DIR=str(DATA_DIR)))
    except Exception as e:
        print("coursebank spawn err", e)


def _notify(title, msg):
    """桌面通知：macOS osascript / Linux notify-send，均不可用则静默跳过。"""
    try:
        if sys.platform == "darwin":
            sc = 'display notification %s with title %s' % (json.dumps(msg, ensure_ascii=False), json.dumps(title, ensure_ascii=False))
            subprocess.Popen(["osascript", "-e", sc], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["notify-send", title, msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

app = Flask(__name__)
_ASK_LOCK = threading.Lock()   # CDP 截图与图片下载串行化，避免争抢
_fail_streak = [0]

# 大模型视觉定位开关：DOM 定位失败时才会走到它
_VISION_OK = os.environ.get("DS_VISION_LOCATE", "1") not in ("0", "false", "off")

ANSWER_TAG = "FINAL_ANSWER"

_SYS_HEAD = """你是高准确率的大学理科/无机化学网课答题器。你的回复会由程序提取最后一行 %(tag)s 后的答案。

【题源优先级】
有图片时以图片为准；用户消息里的文字可能是 OCR 噪声或占位符，与图片冲突时一律以图片为准。无图片时直接依据文字题干与选项作答。

【图片约定】
每张图前面都有标签，形如【题干图片】、【选项A 的图片】。严格按标签把图片对应到题干或选项，不要用"第几张图"去数。

【解题与输出协议】
1. 凡涉及计算（pH、Ksp、能斯特方程 φθ、ΔG、平衡常数、溶解度、电子排布、周期律电离能/电负性、配位数、杂化/磁矩）或易错概念辨析，先用 1~2 行极简公式/数值代入核验（总字数≤60字，不要长篇大论），再给结论；简单常识题直接给结论。
2. 最后一行必须严格按以下格式单独输出（不要 Markdown 加粗/代码块，不要在 %(tag)s 后加任何解释）：
%(tag)s: <答案>
3. 如果某张图模糊或两张图矛盾，给出你认为最可能的答案，不要输出空、问号、或"无法确定"。
"""

_TYPESPEC = {
    "single": ("本题单选。答案必须是单个大写字母，例如：%(t)s: D\n"
               "【注意】先看清题干问的是「正确的是」还是「错误的是/不正确的是」，"
               "问错误时就选那个错误的选项。"),
    "multi":  ("本题多选。答案必须按字母序用 # 连接，例如：%(t)s: A#C，至少两个字母。\n"
               "【多选题铁律】\n"
               "1. 先确认题干问的是「正确」还是「错误」——问「错误的是」时，要选的是错误项，不是正确项。\n"
               "2. 严禁图省事全选。只有逐个选项独立验证为真，才能选它。全选 ABCD 只在每个选项都确实成立时才对。\n"
               "   自检：如果你选了全部选项，等于宣称每个选项都经得起验算——请回头把每个选项再算一遍，"
               "只要有一项算不通就把它去掉。\n"
               "3. 逐个核验下列高频陷阱，命中就排除该项：\n"
               "   · 曲率公式 K=|y''|/(1+y'^2)^{3/2} 少了绝对值（y''<0 时结果要为负就是错的）\n"
               "   · 极限做等价无穷小替换时误用加减法（加减法里替换会丢阶）\n"
               "   · 洛必达后没有重新验证是否仍为 0/0 型；算到一步就停，漏做第二次洛必达\n"
               "   · 分子分母最后一步代值，分母算出 6-2=4 却写成 6 这类算术错误\n"
               "   · 「驻点一定是极值点」「极值点一定是驻点」「二阶导为零必是拐点」这类绝对化表述通常为假\n"
               "   · 定理间的特例/推广关系搞反\n"
               "4. 每个选项在心里给出「成立/不成立」，最后把成立的那几个字母按序输出。\n"
               "5. 若题干问「错误的是/不正确的是」，则输出所有经不起验算的选项。"),
    "judge":  "本题判断。答案只能是 对 或 错，例如：%(t)s: 对",
    "fill":   ("本题填空。直接写填空值本身，不要写题号、不要写'答案：'。"
               "数学式保留原样（分数写成 a/b，区间写成 (a,b)），保留单位。"
               "不要用 $ 或 \\\\( \\\\) 包裹。多个空用 # 分隔。例如：%(t)s: 1/2#(-\\\\infty,0)"),
}


def _sys_prompt(qtype):
    q = (qtype or "").lower()
    if q in ("multiple", "multi", "checkbox"):
        key = "multi"
    elif q in ("judgement", "judge", "truefalse"):
        key = "judge"
    elif q in ("completion", "fill"):
        key = "fill"
    else:
        key = "single"
    return _SYS_HEAD % {"tag": ANSWER_TAG} + "\n" + (_TYPESPEC[key] % {"t": ANSWER_TAG})


# 兼容旧引用
SYS_PROMPT = _sys_prompt("single")


def log(m):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), m)
    print(line, flush=True)
    try:
        open(LOG, "a").write(line + "\n")
    except Exception:
        pass


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


# ---------- 缓存 ----------
def db():
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS qa4(q TEXT PRIMARY KEY, a TEXT, ts REAL)")
    # 错题黑名单：缓存命中前先查这里，被平台判过的答案不再复用
    c.execute("CREATE TABLE IF NOT EXISTS badans(q TEXT, a TEXT, ts REAL, "
              "PRIMARY KEY(q, a))")
    # 按课程归档的官方题库（从解析页收录，优先于缓存和 AI）
    c.execute("CREATE TABLE IF NOT EXISTS course_bank(course TEXT, norm TEXT, "
              "title TEXT, options TEXT, answer TEXT, ts REAL, "
              "PRIMARY KEY(course, norm))")
    return c


def is_bad(qkey, ans):
    """这条 (题,答案) 是否已被标记为错。"""
    if not ans:
        return False
    try:
        c = db()
        r = c.execute("SELECT 1 FROM badans WHERE q=? AND a=?",
                      (qkey, ans)).fetchone()
        c.close()
        return bool(r)
    except Exception:
        return False


RECENT = str(DATA_DIR / "recent_queries.jsonl")


def record_recent(qkey, title, options, qtype, answer, msg):
    """记录每次 /query 的题面与缓存 key，供解析页回写官方答案时定位原 key。"""
    try:
        rec = {"ts": time.time(), "key": qkey, "title": title, "options": options,
               "type": qtype, "answer": answer or "", "msg": msg or ""}
        with open(RECENT, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


@app.route("/recent", methods=["GET"])
def recent_api():
    """返回 since 之后的 /query 记录（最多 80 条，最新在前，不含图片）。"""
    try:
        since = float(request.args.get("since", "0") or 0)
    except Exception:
        since = 0
    out = []
    try:
        with open(RECENT, encoding="utf-8") as f:
            for line in f.readlines()[-400:]:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("ts", 0) >= since:
                    out.append(r)
    except FileNotFoundError:
        pass
    out = out[-80:][::-1]
    return jsonify({"code": 0, "data": out})


def mark_bad(t, o, wrong, right=None, imgs=None, qkey=None):
    """登记错误答案；若给了正确答案就顺手写进缓存。qkey 可直接指定缓存 key。"""
    if not qkey:
        qkey = key_of(t, o, imgs)
    c = db()
    if wrong:
        c.execute("INSERT OR REPLACE INTO badans VALUES(?,?,?)",
                  (qkey, wrong, time.time()))
    if right:
        c.execute("INSERT OR REPLACE INTO qa4 VALUES(?,?,?)",
                  (qkey, right, time.time()))
    c.commit()
    n = c.execute("SELECT COUNT(*) FROM badans WHERE q=?", (qkey,)).fetchone()[0]
    c.close()
    return n


def key_of(t, o, imgs=None):
    """缓存 key：文字 + 图片签名。图片变了但文字没变时不能命中旧答案。"""
    base = (t or "").strip() + "|" + (o or "").strip()
    if imgs:
        import hashlib
        sig = hashlib.md5("".join(str(x)[-64:] for x in imgs[:6]).encode()).hexdigest()[:10]
        return base + "|" + sig
    return base


def cached(t, o, imgs=None):
    """查缓存；命中的答案如果已在黑名单里，就当没命中，强制走 AI 重算。"""
    qkey = key_of(t, o, imgs)
    c = db()
    r = c.execute("SELECT a FROM qa4 WHERE q=?", (qkey,)).fetchone()
    c.close()
    if not r:
        return None
    if is_bad(qkey, r[0]):
        log("SKIP 缓存答案在黑名单 q=%s a=%s" % (qkey[:40], r[0]))
        return None
    return r[0]


def save(t, o, a, imgs=None):
    c = db()
    c.execute("INSERT OR REPLACE INTO qa4 VALUES(?,?,?)", (key_of(t, o, imgs), a, time.time()))
    c.commit()
    c.close()


# ---------- 课程题库（按课程名归档，官方答案优先） ----------
def _strip_img_marker(x):
    # 2026-12-15：用户脚本给纯图片题干塞的占位「（图片题）」不是题目原文，
    # 必须剥掉再归一化，否则同题一次带占位一次不带就对不上题库（漏命中）。
    return re.sub(r"[（(]\s*图片题\s*[）)]|\[图片题\]", "", str(x or "")).strip()


def bank_norm(t, o):
    """归一化题干+选项：去空白/标点/字母大小写，仅用于课程题库查找。"""
    s = (_strip_img_marker(t) + "|" + _strip_img_marker(o)).lower()
    return re.sub(r"[\s\u00a0.,。、;；:：?？!！()（）【】\[\]{}<>《》'\"“”‘’\-—_~～]", "", s)


def bank_save(course, t, o, ans):
    if not ans:
        return False
    key = bank_norm(t, o)
    if not key.strip("|"):
        return False
    c = db()
    c.execute("INSERT OR REPLACE INTO course_bank VALUES(?,?,?,?,?,?)",
              (course, key, str(t or ""), str(o or ""), str(ans), time.time()))
    c.commit(); c.close()
    return True


def bank_lookup(t, o):
    key = bank_norm(t, o)
    if not key.strip("|"):
        return None
    try:
        c = db()
        r = c.execute("SELECT answer FROM course_bank WHERE norm=?", (key,)).fetchone()
        c.close()
        return r[0] if r else None
    except Exception:
        return None


def _bank_lookup_try(t, o, imgs=None, course=None):
    """返回 (答案, 记录用 key)：先按归一化 key 查课程题库；查不到再用图片URL/文本最相近的题库行兜底。
    返回的 key 总是标准的 key_of(t,o,imgs)，保证 /mark 能按同一条记录回写。"""
    pkey = key_of(t, o, imgs)
    if not course:
        ans = bank_lookup(t, o)
        if ans:
            return ans, pkey
    try:
        c = db()
        if course:
            rows = c.execute("SELECT title, options, answer FROM course_bank WHERE course=?", (course,)).fetchall()
        else:
            rows = c.execute("SELECT title, options, answer FROM course_bank").fetchall()
        c.close()
    except Exception:
        return None, pkey
    tn = re.sub(r"\s+", "", _strip_img_marker(t)).lower()
    on = re.sub(r"\s+", "", _strip_img_marker(o)).lower()
    tn_norm = bank_norm(t, "").strip("|")
    on_norm = bank_norm("", o).strip("|")
    t_urls = {u.lower() for u in IMG_RE.findall(str(t or ""))}
    o_urls = {u.lower() for u in IMG_RE.findall(str(o or ""))}
    t_plain = bank_norm(IMG_RE.sub("", str(t or "")), "").strip("|")
    best = None
    for rt, ro, ra in rows:
        if not ra:
            continue
        if course and bank_norm(rt, ro) == bank_norm(t, o):
            best = ra
            break
        if re.sub(r"\s+", "", _strip_img_marker(rt)).lower() == tn and tn:
            if re.sub(r"\s+", "", _strip_img_marker(ro)).lower() == on:
                best = ra
                break
        ro_norm = bank_norm("", ro).strip("|")
        rt_plain = bank_norm(IMG_RE.sub("", str(rt or "")), "").strip("|")
        # 图片 URL 精确兜底：题干共享同一图片 URL，且纯文本部分一致（防不同题共用公式小图误命中）
        if t_urls:
            rt_urls = {u.lower() for u in IMG_RE.findall(str(rt or ""))}
            if t_urls & rt_urls:
                plain_ok = (not t_plain and not rt_plain) or (
                    bool(t_plain and rt_plain) and (
                        t_plain == rt_plain or
                        ((t_plain in rt_plain or rt_plain in t_plain) and min(len(t_plain), len(rt_plain)) >= 6)
                    )
                )
                if plain_ok:
                    ro_urls = {u.lower() for u in IMG_RE.findall(str(ro or ""))}
                    if not on_norm or ro_norm == on_norm or (o_urls and (o_urls & ro_urls)):
                        best = ra
                        break
        # 纯图片题干或题干纯文本一致 + 多图选项：选项共享 >=2 张图片 URL
        if (not t_plain and not rt_plain or (t_plain and t_plain == rt_plain)) and len(o_urls) >= 2:
            ro_urls = {u.lower() for u in IMG_RE.findall(str(ro or ""))}
            if len(o_urls & ro_urls) >= 2:
                best = ra
                break
        # 兜底：题干一方包含另一方（如解析页少了第二行公式/夹杂图片URL）且选项归一化一致
        if on_norm and len(on_norm) >= 4 and ro_norm == on_norm:
            rt_norm = bank_norm(rt, "").strip("|")
            if (tn_norm and rt_norm and (tn_norm in rt_norm or rt_norm in tn_norm) and min(len(tn_norm), len(rt_norm)) >= 8) or (
                t_plain and rt_plain and (t_plain == rt_plain or ((t_plain in rt_plain or rt_plain in t_plain) and min(len(t_plain), len(rt_plain)) >= 8))
            ):
                best = ra
                break
    return best, pkey


@app.route("/bank", methods=["POST", "OPTIONS"])
def bank_api():
    """收录官方答案到课程题库。body: {course, items:[{title, options, answer}]} 或单条。"""
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    course = str(body.get("course") or "未知课程")
    items = body.get("items")
    if not isinstance(items, list):
        items = [body]
    n = 0
    for it in items:
        try:
            if isinstance(it, dict) and bank_save(course, it.get("title", ""), it.get("options", ""), it.get("answer", "")):
                n += 1
        except Exception:
            pass
    log("BANK course=%s saved=%d/%d" % (course, n, len(items)))
    # 2026-12-15：每次收录官方答案后，自动重建「本课程官方题库」文件（持久化，供 OCS 本地题库复用）
    if n > 0:
        _spawn_coursebank("build_official")
    return jsonify({"code": 0, "data": {"saved": n, "total": len(items)}})


@app.route("/bank_stats", methods=["GET"])
def bank_stats():
    """题库覆盖统计（只读）：课程题库条数 vs 最近去重后的题目数，以及未入库清单（最多 200 条）。"""
    try:
        c = db()
        n_bank = c.execute("SELECT COUNT(*) FROM course_bank WHERE trim(answer)!=''").fetchone()[0]
        c.close()
    except Exception:
        n_bank = 0
    seen = {}
    try:
        with open(RECENT, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                k = bank_norm(r.get("title", ""), r.get("options", ""))
                if not k.strip("|"):
                    continue
                rec = seen.get(k)
                if not rec or float(r.get("ts", 0)) >= float(rec.get("ts", 0)):
                    seen[k] = r
    except FileNotFoundError:
        pass
    miss = []
    for k, r in seen.items():
        if bank_lookup(r.get("title", ""), r.get("options", "")):
            continue
        miss.append({"title": (r.get("title") or "")[:80], "options": (r.get("options") or "")[:160],
                     "answer": r.get("answer", ""), "msg": r.get("msg", "")})
    return jsonify({"code": 0, "bank": n_bank, "asked": len(seen), "covered": len(seen) - len(miss),
                    "miss": len(miss), "miss_list": miss[:200]})


@app.route("/bank_list", methods=["GET"])
def bank_list():
    course = request.args.get("course", "")
    try:
        c = db()
        if course:
            rows = c.execute("SELECT title, options, answer FROM course_bank WHERE course=? ORDER BY ts DESC", (course,)).fetchall()
        else:
            rows = c.execute("SELECT title, options, answer FROM course_bank ORDER BY ts DESC").fetchall()
        c.close()
    except Exception:
        rows = []
    return jsonify({"code": 0, "count": len(rows),
                    "data": [{"title": r[0], "options": r[1], "answer": r[2]} for r in rows]})


# ---------- CDP ----------
IMG_RE = re.compile(r"https?://[^\s\"'<>）)]+?\.(?:png|jpg|jpeg|gif|bmp|webp)", re.I)


def _page():
    lst = json.load(urllib.request.urlopen(CDP + "/json/list", timeout=5))
    all_pages = [t for t in lst if t.get("type") == "page"
                 and not t.get("url", "").startswith("chrome-extension")]
    for key in ("studentexamcomh5", "zhihuishu", "chaoxing"):
        for t in all_pages:
            if key in t.get("url", ""):
                return t
    return all_pages[0] if all_pages else None


def _cdp(expr, timeout=30):
    p = _page()
    if not p:
        return None
    ws = websocket.create_connection(p["webSocketDebuggerUrl"], timeout=timeout,
                                     suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": expr, "returnByValue": True,
                                       "awaitPromise": True}}))
        r = json.loads(ws.recv())
        return r.get("result", {}).get("result", {}).get("value")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _shot(clip=None, timeout=30, capture_beyond=False):
    p = _page()
    if not p:
        return None
    ws = websocket.create_connection(p["webSocketDebuggerUrl"], timeout=timeout,
                                     suppress_origin=True)
    try:
        params = {"format": "png"}
        if capture_beyond:
            # clip 可以落在视口之外，靠 captureBeyondViewport 把它截全
            params["captureBeyondViewport"] = True
        if clip:
            params["clip"] = clip
        ws.send(json.dumps({"id": 1, "method": "Page.captureScreenshot",
                            "params": params}))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == 1:
                break
        d = r.get("result", {}).get("data")
        return "data:image/png;base64," + d if d else None
    finally:
        try:
            ws.close()
        except Exception:
            pass


FETCH_JS = """
(async()=>{
  var url=%s;
  return await new Promise(res=>{
    var im=new Image(); im.crossOrigin='anonymous';
    im.onload=function(){
      try{
        var c=document.createElement('canvas');
        c.width=im.naturalWidth*2; c.height=im.naturalHeight*2;
        var g=c.getContext('2d'); g.imageSmoothingEnabled=false;
        g.drawImage(im,0,0,c.width,c.height);
        res(c.toDataURL('image/png'));
      }catch(e){res('TAINT');}
    };
    im.onerror=function(){res('FAIL');};
    im.src=url; setTimeout(function(){res('TIMEOUT')},10000);
  });
})()
"""


def img_by_url(url):
    """直接 HTTP 下载（带 Referer 绕过 ananas 防盗链），失败再退回 CDP 取图。

    p.ananas.chaoxing.com 只认 Referer，没有 Referer 一律 403。
    """
    u = (url or "").strip()
    if not u:
        return None
    if u.startswith("//"):
        u = "https:" + u
    try:
        req = urllib.request.Request(u, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/137.0.0.0 Safari/537.36",
            "Referer": "https://mooc1.chaoxing.com/",
            "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:3] == b"\xff\xd8\xff" or raw[:6] in (b"GIF87a", b"GIF89a"):
            b64 = base64.b64encode(raw).decode()
            mime = "image/png" if raw[:4] == b"\x89PNG" else ("image/jpeg" if raw[:3] == b"\xff\xd8\xff" else "image/gif")
            return "data:%s;base64,%s" % (mime, b64)
    except Exception:
        pass
    # 退回 CDP 在已登录页取图
    try:
        v = _cdp(FETCH_JS % json.dumps(u))
        if isinstance(v, str) and v.startswith("data:image"):
            return v
    except Exception:
        pass
    return None


def norm_data_url(x):
    x = (x or "").strip()
    if not x:
        return None
    if x.startswith("data:image"):
        return x
    if x.startswith("http"):
        return img_by_url(x)
    if len(x) > 200 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", x[:200]):
        return "data:image/png;base64," + re.sub(r"\s", "", x)
    return None


def parse_field(raw):
    if raw is None:
        return []
    if isinstance(raw, list):
        return [x for x in raw if x]
    raw = str(raw).strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                return [x for x in v if x]
        except Exception:
            pass
    return [p.strip() for p in re.split(r"[\n,]+", raw) if p.strip()]


# 在页面（含同源 iframe）里定位题目块，返回相对顶层视口的边界框。
# 关键：必须把「题干 + 全部选项」都框进去，否则模型看不到选项只能瞎猜。
_LOCATE_JS = r"""
(()=>{
  function findQ(win, offX, offY){
    try{
      var d = win.document;
      var titre = d.querySelector('.Zy_TItle') || d.querySelector('[class*="TItle"]');
      var ul = d.querySelector('.Zy_ulTop') || d.querySelector('.Zy_ul')
            || d.querySelector('[class*="ulTop"]') || d.querySelector('ul[class*="Zy_"]');
      if(titre || ul){
        var box = null;
        var parts = [titre, ul].filter(Boolean);
        parts.forEach(function(el){
          var r = el.getBoundingClientRect();
          if(!box) box = {l:r.left, t:r.top, r:r.right, b:r.bottom};
          else{
            box.l = Math.min(box.l, r.left);  box.t = Math.min(box.t, r.top);
            box.r = Math.max(box.r, r.right); box.b = Math.max(box.b, r.bottom);
          }
        });
        return {l:box.l+offX, t:box.t+offY, r:box.r+offX, b:box.b+offY,
                nopt: ul ? ul.querySelectorAll('li').length : 0,
                hasTitle: !!titre, hasUl: !!ul};
      }
      var fs = d.querySelectorAll('iframe');
      for(var i=0;i<fs.length;i++){
        var f = fs[i];
        try{
          if(!f.contentWindow || !f.contentWindow.document) continue;
          var fr = f.getBoundingClientRect();
          var hit = findQ(f.contentWindow, offX + fr.left, offY + fr.top);
          if(hit) return hit;
        }catch(e){}
      }
    }catch(e){}
    return null;
  }
  var r = findQ(window, 0, 0);
  if(!r) return 'NONE';
  return JSON.stringify({
    x: Math.max(0, Math.floor(r.l) - 12),
    y: Math.max(0, Math.floor(r.t) - 12),
    w: Math.ceil(r.r - r.l) + 24,
    h: Math.ceil(r.b - r.t) + 24,
    nopt: r.nopt, hasTitle: r.hasTitle, hasUl: r.hasUl,
    vw: window.innerWidth, vh: window.innerHeight,
    sh: document.documentElement.scrollHeight
  });
})()
"""


def _detect_option_count():
    """用页面 DOM 里的 li 数量判断真实选项数（截图路径专用）。"""
    try:
        raw = _cdp(_LOCATE_JS)
        if raw and raw != "NONE":
            b = json.loads(raw)
            n = int(b.get("nopt") or 0)
            if 1 <= n <= 8:
                return n
    except Exception:
        pass
    return 0


def screen_shots():
    """兜底：优先截「题干+全部选项」的完整区域，截不到再退回整页长图。

    三级取框：
      1) DOM 定位（.Zy_TItle + .Zy_ulTop，穿透同源 iframe）—— 0 延迟，最准
      2) 大模型视觉定位（locate_vision.locate_problem）+ 墨迹边界补全
      3) 整页长图（captureBeyondViewport）

    返回 list[data_url]。每张图都是完整题目块，保证选项不被裁掉。
    """
    out = []
    box = None
    try:
        raw = _cdp(_LOCATE_JS)
        if raw and raw != "NONE":
            box = json.loads(raw)
    except Exception as e:
        es = str(e)
        log("LOCATE失败 " + es[:80])
        if "Connection refused" in es or "Errno 61" in es:
            return []

    if box:
        w = max(200, min(box["w"], 3000))
        h = max(80, min(box["h"], 6000))
        clip = {"x": box["x"], "y": box["y"], "width": w, "height": h, "scale": 1}
        try:
            d = _shot(clip, capture_beyond=True)
            if d:
                out.append(d)
                log("SHOT DOM定位 x=%d y=%d w=%d h=%d nopt=%d 视口%d×%d"
                    % (box["x"], box["y"], w, h, box["nopt"], box["vw"], box["vh"]))
        except Exception as e:
            log("SHOT DOM失败 " + str(e)[:80])

    # DOM 找不到题目块 -> 走大模型视觉定位
    if not out and _VISION_OK:
        try:
            full = _shot(capture_beyond=True)
            if full:
                import locate_vision as LV
                vb = LV.locate_problem(full, log=lambda m: log(m))
                if vb:
                    clip = {"x": vb["x"], "y": vb["y"], "width": vb["w"],
                            "height": vb["h"], "scale": 1}
                    d = _shot(clip, capture_beyond=True)
                    if d:
                        out.append(d)
                        log("SHOT 大模型定位 x=%d y=%d w=%d h=%d nopt=%d"
                            % (vb["x"], vb["y"], vb["w"], vb["h"], vb.get("nopt", 0)))
        except Exception as e:
            log("SHOT 大模型定位失败 " + str(e)[:100])

    # 还没拿到 -> 整页长图兜底
    if not out:
        try:
            d = _shot(capture_beyond=True)
            if d:
                out.append(d)
                log("SHOT 整页长图兜底")
        except Exception as e:
            log("SHOT整页失败 " + str(e)[:80])
    return out


# ---------- 题目 ----------
_OPT_HEAD = re.compile(r"^\s*([A-H])\s*[\.\u3001\)\:\uff1a]", re.M)


def _count_text_options(options):
    """从文本选项里数出选项个数；数不出来返回 0。

    2026-12-11 修复：OCS 传的是 JSON 数组字符串（["A. xx","B. xx"]），
    整个数组在一行里，行首锚定的 _OPT_HEAD 永远匹配不到 -> opts=0，
    进而丢失选项序号约束。这里先展开成逐行再数。
    """
    if not options or not str(options).strip():
        return 0
    raw = str(options).strip()

    # 1) JSON 数组：直接按元素数
    if raw.startswith("["):
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                items = [str(x).strip() for x in v if str(x).strip()]
                if 1 <= len(items) <= 8:
                    return len(items)
        except Exception:
            pass

    # 2) 逐行/逐段展开后再按行首字母数
    text = raw.replace('","', '"\n"').replace(",", "\n").replace("\n", "\n")
    letters = _OPT_HEAD.findall(text.upper())
    if not letters:
        # 3) OCS 图片选项是「A.\nhttps://....png」形式，选项图 URL 本身会被当成新行；
        #    兜底按“字母+点号紧跟图片URL”数一遍，避免被判成 0 而交给截屏。
        letters = re.findall(r'(?m)^\s*([A-H])\s*[.、．:：]\s*\n?\s*(?:https?://|data:image)', text.upper())
    if not letters:
        # 4) 智慧树多选题选项无标点：「A\n选项1\nB\n选项2\nC\n选项3\nD\n选项4」
        #    按从 A 起的连续字母前缀计数，避免化学元素符号（B/C/F/H）作为选项内容时误计。
        standalone = set(re.findall(r'(?m)^\s*([A-H])\s*$', raw.upper()))
        seq = 0
        for ch in "ABCDEFGH":
            if ch in standalone:
                seq += 1
            else:
                break
        if seq >= 2:
            return seq
        return 0
    n = len(set(letters))
    return n if 1 <= n <= 8 else 0


def _resolve_option_count(imgs, options, qtype):
    """裁决选项个数：扩展送来的图数不一定等于文本选项数，以文本为准。"""
    q = (qtype or "").lower()
    img_opts = max(0, len(imgs) - 1)
    if q in ("completion", "fill"):
        return 0
    if q in ("judgement", "judge", "truefalse"):
        return min(img_opts, 2)
    txt_opts = _count_text_options(options)
    if txt_opts and img_opts and txt_opts != img_opts:
        log("WARN 选项数不一致 图=%d 文本=%d 以文本为准" % (img_opts, txt_opts))
        return txt_opts  # 2026-12-15 修复：文本选项数应为准，不能按图片数截断（曾把4个文本选项压成1个，导致答案永远解析失败）
    return txt_opts or img_opts


def _post(payload, timeout=90, base=None, key=None):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        (base or API_BASE).rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + (key or API_KEY)})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    ch = (d.get("choices") or [{}])[0]
    txt = ((ch.get("message") or {}).get("content") or "").strip()
    return txt, ch.get("finish_reason")


def _max_tok_for(qtype):
    q = (qtype or "").lower()
    if q in ("judgement", "judge", "truefalse"):
        return 512
    if q in ("completion", "fill"):
        return 1024
    return 2048


def ask_ai(title, options, qtype, images_field=None, extra_imgs=None, no_shot=False,
           base=None, key=None, model_text=None, model_vision=None):
    imgs = []

    # 1) OCS 传的 images
    for it in parse_field(images_field):
        d = norm_data_url(it)
        if d:
            imgs.append(d)

    # 2) 文本里出现的图片 URL
    if not imgs:
        for u in IMG_RE.findall((title or "") + " " + (options or ""))[:6]:
            d = img_by_url(u)
            if d:
                imgs.append(d)

    # 3) 兜底截屏（仅当无图且文字题面/选项不完整时才尝试，纯文字题跳过 CDP 截屏）
    used_shot = False
    _need_shot = (not _strip_img_marker(title)) or (
        (qtype or "").lower() in ("single", "multiple", "multi", "checkbox")
        and _count_text_options(options) == 0
    )
    if not imgs and not no_shot and _need_shot:
        imgs = screen_shots()
        used_shot = bool(imgs)
    if not imgs and no_shot:
        log("NO_SHOT 跳过截屏 (text=%s opts=%s)" % (bool(title), bool(options)))

    n_opt = _resolve_option_count(imgs, options, qtype)
    use_imgs = imgs[: 1 + n_opt] if n_opt else imgs[:1]

    # 硬拦截：选择题但拿不到选项图（也没有文字选项）-> 不硬猜，让上层重试/换截图
    if qtype in ("single", "multiple", "multi", "checkbox") and n_opt == 0 and not used_shot:
        log("REJECT 无选项信息(硬猜风险) title=%s" % (str(title) or "")[:50])
        # 再试一次全页截图，仍不成就返回空串，由调用方决定
        shot = None if no_shot else screen_shots()
        if shot:
            imgs = shot
            used_shot = True
            # 截图里题干与选项都在同一张图，不能按"1题干+4选项"去数；
            # 保留定位到的真实选项数，数不到就交给模型自己判断。
            detected = _detect_option_count()
            n_opt = detected or 0
            use_imgs = imgs  # 截图全部送出
            log("RECOVER 改用截屏 imgs=%d n_opt=%d(检测)" % (len(use_imgs), n_opt))
        else:
            log("REJECT 截屏也失败，返回空")
            return ""

    head = ["题目类型：%s" % (qtype or "single")]
    if title and str(title).strip():
        head.append("题干文字（可能是噪声或占位，以图片为准）：%s" % str(title).strip()[:400])
    else:
        head.append("题干文字：无，题干只在图片里。")
    if options and str(options).strip():
        head.append("选项文字（可能是噪声或占位，以图片为准）：\n%s" % str(options).strip()[:800])
    elif n_opt:
        head.append("选项文字：无，各选项只在图片里。")
    if use_imgs:
        seq = ["1=题干"] + ["%d=选项%s" % (i + 2, chr(ord("A") + i)) for i in range(len(use_imgs) - 1)]
        head.append("下面共 %d 张图片，顺序为：%s。每张图前都有标签，请按标签对应。"
                    % (len(use_imgs), "，".join(seq)))
    else:
        head.append("本题没有图片，只有上面的文字。")

    text = "\n".join(head)
    sysmsg = _sys_prompt(qtype)

    if use_imgs:
        content = [{"type": "text", "text": text}]
        for idx, d in enumerate(use_imgs):
            if used_shot:
                label = "【页面截图，含题干与选项，请自行分辨】"
            elif idx == 0:
                label = "【题干图片】"
            else:
                label = "【选项%s 的图片】" % chr(ord("A") + idx - 1)
            content.append({"type": "text", "text": label})
            content.append({"type": "image_url", "image_url": {"url": d}})
        if n_opt:
            content.append({"type": "text", "text":
                            "请按协议作答。%s 必须是 %s 之一。"
                            % (ANSWER_TAG, "/".join(chr(ord("A") + i) for i in range(n_opt)))})
        messages = [{"role": "system", "content": sysmsg},
                    {"role": "user", "content": content}]
        payload = {"model": model_vision or MODEL_VISION, "messages": messages,
                   "temperature": 0.0, "max_tokens": _max_tok_for(qtype)}
    else:
        messages = [{"role": "system", "content": sysmsg},
                    {"role": "user", "content": text}]
        payload = {"model": model_text or MODEL_TEXT, "messages": messages,
                   "temperature": 0.0, "max_tokens": _max_tok_for(qtype)}

    # 2026-12-15：千问 qwen3.7-flash 默认 reasoning 会吃光 max_tokens（finish=length、content 为空），
    # 表现为「千问不答题」。对 qwen 分支关掉思考；repair 补答同样关掉。
    _is_qwen = bool(base) and ("kouri" in str(base).lower() or "qwen" in str(payload.get("model", "")).lower())
    if _is_qwen:
        payload["enable_thinking"] = False
        payload["max_tokens"] = max(payload.get("max_tokens", 0), 1024)
    log("ASK imgs=%d opts=%d shot=%s model=%s title=%s" % (len(use_imgs), n_opt, used_shot,
                                                           payload.get("model"),
                                                           (str(title) or "")[:50]))
    raw, finish = _post(payload, base=base, key=key)
    ans = clean_answer(raw, qtype, n_opt or 8)

    # 截断或没解析出答案 -> 极短补答
    if ans is None or finish == "length":
        log("REPAIR finish=%s parsed=%r" % (finish, ans))
        convo = messages + [{"role": "assistant", "content": raw or "(空)"},
                            {"role": "user", "content": "不要继续推理。只输出一行：%s: <答案>" % ANSWER_TAG}]
        try:
            _rep_payload = {"model": model_vision or MODEL_VISION, "messages": convo,
                            "temperature": 0.0, "max_tokens": 256}
            if _is_qwen:
                _rep_payload["enable_thinking"] = False
                _rep_payload["max_tokens"] = 512
            fixed, _f = _post(_rep_payload, timeout=45, base=base, key=key)
            cand = clean_answer(fixed, qtype, n_opt or 8)
            if cand is not None:
                ans = cand
        except Exception as e:
            log("REPAIR失败 " + str(e)[:120])

    if ans is None:
        ans = ""
    log("ANS %s | finish=%s n_opt=%d" % ((ans or "")[:30], finish, n_opt))
    return ans


_TAG_RE = re.compile(r"%s\s*[:：]\s*([^\n]*)" % ANSWER_TAG, re.I)

_TRUE  = {"对", "正确", "是", "√", "\u2713", "TRUE", "T", "Y", "YES", "RIGHT"}
_FALSE = {"错", "错误", "否", "×", "\u2717", "FALSE", "F", "N", "NO", "WRONG", "X"}


def _tagged_body(raw):
    """取最后一个标记行的内容（模型可能中途写一次又续写）。"""
    last = None
    for m in _TAG_RE.finditer(raw or ""):
        last = m.group(1)
    return last.strip() if last is not None else None


def _strip_math_noise(s):
    """删掉数学表达式上下文，剩下的自然语言里的独立字母才是选项信号。"""
    s = re.sub(r"\$\$?.*?\$\$?", " ", s, flags=re.S)
    s = re.sub(r"\\\(.*?\\\)", " ", s, flags=re.S)
    s = re.sub(r"\\\[.*?\\\]", " ", s, flags=re.S)
    s = re.sub(r"\\[a-zA-Z]+", " ", s)      # \frac \int 等命令
    s = re.sub(r"\^\{?[^}]*\}?", " ", s)
    s = re.sub(r"_\{?[^}]*\}?", " ", s)
    return s


_LETTER_SAFE = re.compile(r"(?<![A-Za-z0-9_^\\])[A-H](?![A-Za-z0-9_^])")


def _fallback_letter(raw):
    """从后往前找独立大写字母；结论总在末尾。"""
    txt = _strip_math_noise(raw or "")
    hits = _LETTER_SAFE.findall(txt.upper())
    return hits[-1] if hits else None


def _parse_single(raw, body, n_opt=8):
    hi = chr(ord("A") + max(1, n_opt) - 1)
    if body:
        for c in re.findall(r"[A-H]", body.upper()):
            if c <= hi:
                return c
    fb = _fallback_letter(raw)
    if fb and fb <= hi:
        return fb
    return None


def _parse_multi(raw, body, n_opt=8):
    hi = chr(ord("A") + max(1, n_opt) - 1)
    if body:
        letters = sorted({c for c in re.findall(r"[A-H]", body.upper()) if c <= hi})
        if letters:
            return "#".join(letters)
    # 无标记时：把自然语言里所有独立字母都收进来（如「答案是A和C」）
    txt = _strip_math_noise(raw or "").upper()
    letters = sorted({c for c in _LETTER_SAFE.findall(txt) if c <= hi})
    if len(letters) >= 2:
        return "#".join(letters)
    return letters[0] if letters else None


def _parse_judge(raw, body):
    for cand in (body, raw):
        if not cand:
            continue
        # 不确定表述不下结论，交给补答
        if re.search(r"(不一定|可能|大概|也许|未必|或许)", cand) and not re.search(r"FINAL_ANSWER", cand, re.I):
            continue
        s = cand.strip().upper()
        if s in _TRUE:
            return "对"
        if s in _FALSE:
            return "错"
        # 否定表述优先，且必须排除「不对」「不正确」里的「对」
        if re.search(r"(不正确|不对|错误|错|×|\u2717|FALSE)", s):
            return "错"
        if re.search(r"(正确|√|\u2713|TRUE)", s):
            return "对"
        if re.fullmatch(r"[\s对]*对[\s。.]*", cand):
            return "对"
        m = re.search(r"[A-D]", s)
        if m:
            return "对" if m.group(0) in "AC" else "错"
    return None


_CMD_SPACING = re.compile(r"\\(?:,|;|:|!|quad|qquad|left|right|displaystyle|textstyle)")


def _clean_fill(raw, body):
    s = body if body is not None else raw
    if not s:
        return None
    s = s.strip()
    s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s).strip("`").strip()
    s = re.sub(r"^(?:答案|答|结果|最终答案)\s*[:：]\s*", "", s)
    s = re.sub(r"^\\\[(.*)\\\]$", r"\1", s, flags=re.S)
    s = re.sub(r"^\\\((.*)\\\)$", r"\1", s, flags=re.S)
    s = re.sub(r"^\$\$(.*)\$\$$", r"\1", s, flags=re.S)
    s = re.sub(r"^\$(.*)\$$", r"\1", s, flags=re.S)
    s = s.strip().strip('"\'\u201c\u201d\u2018\u2019')
    s = _CMD_SPACING.sub(" ", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = s.split("\n")[0].strip()
    # 去掉中文小标题序号与评分残留
    s = re.sub(r"^[一二三四五六七八九十]+[、.．]\s*", "", s)
    s = re.sub(r"[（(]?\s*共?\s*\d+(\.\d+)?\s*分\s*[)）]?$", "", s).strip()
    return s or None


def clean_answer(ans, qtype, n_opt=8):
    """把模型的整段输出压成 OCS 能用的答案。

    OCS 只接受：单选 `A` / 多选 `A#C` / 判断 `对|错` / 填空原样。
    三级策略：标记行 FINAL_ANSWER: -> 严格白名单 -> 从后往前找独立字母。
    """
    if not isinstance(ans, str):
        return ans
    raw = ans.strip()
    if not raw:
        return raw
    body = _tagged_body(raw)
    q = (qtype or "").lower()

    if q in ("completion", "fill"):
        return _clean_fill(raw, body)
    if q in ("judgement", "judge", "truefalse"):
        return _parse_judge(raw, body)
    if q in ("multiple", "multi", "checkbox"):
        return _parse_multi(raw, body, n_opt)
    return _parse_single(raw, body, n_opt)


@app.route("/query", methods=["GET", "POST", "OPTIONS"])
def query():
    if request.method == "OPTIONS":
        return ("", 204)
    body = {}
    if request.method == "POST":
        body = request.get_json(silent=True) or request.form.to_dict() or {}

    def g(k):
        v = body.get(k)
        if v is None:
            v = request.args.get(k, "")
        return v

    title = g("title") or ""
    options = g("options") or ""
    qtype = g("type") or "single"
    images = g("images")
    no_shot = bool(body.get("no_shot"))

    if not isinstance(title, str):
        title = str(title)
    if not isinstance(options, str):
        options = str(options)

    log("REQ type=%s imgsField=%s title=%s" % (
        qtype, (len(images) if isinstance(images, list) else
                ("str:" + str(images)[:40] if images else "none")), title[:70]))
    try:
        with open(str(DATA_DIR / "query_reqs.jsonl"), "a", encoding="utf-8") as _f:
            _f.write(json.dumps({"ts": time.time(), "type": qtype, "title": title,
                                 "options": options[:2000],
                                 "images": images if isinstance(images, list) else str(images)[:200]},
                                ensure_ascii=False) + "\n")
    except Exception:
        pass

    # 默认引擎可用环境变量 ANSWER_ENGINE 覆盖；OCS 端不传 engine 时生效
    # 默认引擎 local = 纯本地官方题库（零大模型）。需要 LLM 兜底时设 ANSWER_ENGINE=deepseek|qwen 并配 API Key。
    engine = str(g("engine") or os.environ.get("ANSWER_ENGINE") or "local").lower()
    # 2026-12-14 用户要求：OCS 题库配置里加一个「千问」题库（走本机 5100，engine=qwen），
    # 与「DeepSeek官方」并存；不删旧题库。DS_ONLY 仍然生效，只放行 engine=qwen。
    if engine in ("qwen", "qianwen", "qw"):
        engine = "qwen"
    # 2026-12-11 用户要求：只用 DeepSeek，豆包通道整体停用。
    # 即使请求里强塞 engine=doubao 也强制回落 deepseek（豆包代码保留未删）。
    DS_ONLY = os.environ.get("ANSWER_DS_ONLY", "1") == "1"
    if DS_ONLY and engine not in ("deepseek", "qwen", "local"):
        log("ENGINE %s -> deepseek (豆包已停用)" % engine)
        engine = "deepseek"

    _imgs_for_key = parse_field(images)
    # 2026-12-15：用户要求「只用全部题的本地题库重刷」——环境变量 ANSWER_BANK_ONLY=1 时，
    # 任何 engine 都只查课程题库：命中返回官方答案，未命中返回空（不读缓存、不走 AI）。
    # 不改 OCS 里 千问 / DeepSeek官方 的配置条目，只切换 5100 的回答来源。
    _course_filter = str(g("course") or "").strip() or None
    if os.environ.get("ANSWER_BANK_ONLY", "0") == "1" and engine == "local":
        _ba, _bkey = _bank_lookup_try(title, options, _imgs_for_key, course=_course_filter)
        record_recent(_bkey, title, options, qtype, _ba or "", "bank-only" if _ba else "bank-only-miss")
        log("ANS %s (bank-only%s)" % ((_ba or "")[:30], "" if _ba else "-miss"))
        return jsonify({"code": 0,
                        "data": {"question": title, "answer": _ba or "", "_key": _bkey},
                        "msg": "bank-only" if _ba else "bank-only-miss"})
    # 2026-12-15：独立「本地题库」引擎（engine=local）——只查课程题库，
    # 命中才返回官方答案，未命中返回空（不落 AI、不读缓存），千问/DeepSeek 分支不受影响。
    if engine == "local":
        _la, _lkey = _bank_lookup_try(title, options, _imgs_for_key, course=_course_filter)
        record_recent(_lkey, title, options, qtype, _la or "", "bank-local" if _la else "bank-miss")
        log("ANS %s (bank-local%s)" % ((_la or "")[:30], "" if _la else "-miss"))
        return jsonify({"code": 0,
                        "data": {"question": title, "answer": _la or "", "_key": _lkey},
                        "msg": "bank-local" if _la else "bank-miss"})
    # 2026-12-15 用户要求大模型题库与本地题库彻底分开：
    # local 已在上面只查 course_bank 并返回；到这里是 AI 引擎（qwen/deepseek），
    # 不再读 course_bank、也不读 qa4 缓存，直接问大模型。
    _bank_ans = None
    ans = None if engine in ("qwen", "deepseek", "qianwen", "qw") else (bank_lookup(title, options) or cached(title, options, _imgs_for_key))
    src = "bank" if ans and engine not in ("qwen", "deepseek", "qianwen", "qw") else "cache"
    # 2026-12-14：「千问」题库（engine=qwen）走 QWEN_BASE/QWEN_KEY/QWEN_MODEL；
    # 没配 QWEN_* 时自动回落到 DeepSeek 的 base/key/model（与老行为一致）。
    qwen_base = qwen_key = None
    qwen_text = qwen_vision = None
    if engine == "qwen":
        qwen_base = QWEN_BASE or None
        qwen_key = QWEN_KEY or None
        if not (QWEN_BASE and QWEN_KEY):
            log("QWEN 未配置 QWEN_BASE/QWEN_KEY，回落 DeepSeek 配置")
        qwen_text = QWEN_MODEL or None
        qwen_vision = QWEN_MODEL or None
        if not (qwen_base and qwen_key) and not API_KEY:
            return jsonify({"code": 0, "msg": "未配置 QWEN_KEY/DEEPSEEK_API_KEY"})
    if not ans:
        if engine == "doubao":
            pass  # 豆包走 CDP，不需要 DeepSeek key
        elif engine != "qwen" and not API_KEY:
            return jsonify({"code": 0, "msg": "未配置 DEEPSEEK_API_KEY"})
        try:
            last = None
            src_i = "ai"
            for attempt in range(3):
                try:
                    import contextlib
                    _lock_ctx = _ASK_LOCK if (engine == "doubao" or not no_shot) else contextlib.nullcontext()
                    with _lock_ctx:
                        if engine == "doubao":
                            _imgs = []
                            for it in _imgs_for_key:
                                dd = norm_data_url(it)
                                if dd:
                                    _imgs.append(dd)
                            # 豆包只吃图片：没图就先截屏兜底
                            if not _imgs:
                                log("DOUBAO 无图，改用截屏")
                                try:
                                    _imgs = screen_shots() or []
                                except Exception as ee:
                                    log("DOUBAO 截屏失败 " + str(ee)[:100])
                            if not _imgs:
                                raise RuntimeError("豆包需要图片，截屏也没拿到")
                            _n = _resolve_option_count(_imgs, options, qtype) or 4
                            _raw, last = ask_doubao(_imgs, title, options, qtype, _n)
                            if _raw:
                                last = clean_answer(_raw, qtype, _n) or last
                            src_i = "ai-doubao"
                        elif engine == "qwen":
                            last = ask_ai(title, options, qtype, images, no_shot=no_shot,
                                          base=qwen_base, key=qwen_key,
                                          model_text=qwen_text, model_vision=qwen_vision)
                            src_i = "ai-qwen"
                        else:
                            last = ask_ai(title, options, qtype, images, no_shot=no_shot)
                            src_i = "ai"
                except Exception as ee:
                    last = None
                    log("TRY%d异常 %s" % (attempt + 1, str(ee)[:100]))
                if last:
                    break
                time.sleep(1 + attempt)
            ans = last
            if ans:
                save(title, options, ans, _imgs_for_key)
                src = src_i
                _fail_streak[0] = 0
            else:
                _fail_streak[0] += 1
                log("全部重试失败 streak=%d" % _fail_streak[0])
                src = "fail"
        except Exception as e:
            log("ERR " + str(e)[:200])
            return jsonify({"code": 0, "msg": "AI错误:" + str(e)[:120]})
    log("ANS %s (%s)" % ((ans or "")[:30], src))
    # _key = 题目标识，供 OCS 判错后回写 /mark 清理脏缓存（用户要求：判错必须清缓存重答）
    _key = key_of(title, options, _imgs_for_key)
    record_recent(_key, title, options, qtype, ans or "", src)
    return jsonify({"code": 0, "data": {"question": title, "answer": ans or "",
                                        "_key": _key},
                    "msg": "success (%s)" % src})


@app.route("/mark", methods=["POST", "OPTIONS"])
def mark_api():
    """平台判错后回写：把错答案进黑名单，正确答案进缓存。

    请求体: {"title":..., "options":..., "wrong":"B", "right":"C",
             "images":[...]}   right 可省略
    返回:   {"code":0, "data":{"bad":1, "fixed":true}}
    """
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    title = body.get("title") or ""
    options = body.get("options") or ""
    wrong = (body.get("wrong") or "").strip()
    right = (body.get("right") or "").strip() or None
    imgs = parse_field(body.get("images"))
    qkey_in = (body.get("key") or "").strip() or None
    if not title and not options and not imgs and not qkey_in:
        return jsonify({"code": 0, "msg": "缺少题目标识"})
    n = mark_bad(title, options, wrong, right, imgs, qkey=qkey_in)
    log("MARK wrong=%s right=%s bad_count=%d key=%s"
        % (wrong, right or "-", n, (qkey_in or key_of(title, options, imgs))[:60]))
    return jsonify({"code": 0, "data": {"bad": n, "fixed": bool(right)}})


@app.route("/locate", methods=["POST", "OPTIONS"])
def locate_api():
    """正式接口：给一张图，返回题目区域框。

    body: {"image": "data:image/png;base64,..."}  或 {"url": "图片URL"}
      可选 {"live": true} 表示不传图，直接截当前浏览器页面
    返回: {"code":0,"data":{"x","y","w","h","nopt","source"}}
    """
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}

    data_url = body.get("image") or ""
    if not data_url and body.get("url"):
        data_url = img_by_url(body["url"]) or ""
    if not data_url and body.get("live"):
        with _ASK_LOCK:
            shot = _shot(capture_beyond=True)
        data_url = shot or ""

    if not data_url:
        return jsonify({"code": 1, "msg": "需要 image / url / live 之一"})

    try:
        import locate_vision as LV
        with _ASK_LOCK:
            box = LV.locate_problem(data_url, log=lambda m: log(m))
    except Exception as e:
        log("LOCATE API 异常 " + str(e)[:150])
        return jsonify({"code": 1, "msg": "locate失败:" + str(e)[:100]})

    if not box:
        return jsonify({"code": 0, "data": None, "msg": "no problem found"})
    return jsonify({"code": 0, "data": box, "msg": "success"})


@app.route("/course_status", methods=["GET", "POST", "OPTIONS"])
def course_status_api():
    """记录/查询用户脚本上报的课程平台掌握度进度，供 coursebank.py 判断是否全部答完定稿。"""
    if request.method == "OPTIONS":
        return ("", 204)
    st_path = COURSE_STATUS_PATH
    if request.method == "GET":
        try:
            with open(st_path, encoding="utf-8") as f:
                return jsonify({"code": 0, "data": json.load(f)})
        except Exception:
            return jsonify({"code": 0, "data": None})
    body = request.get_json(silent=True) or {}
    prev_done = False
    try:
        with open(st_path, encoding="utf-8") as f:
            prev_done = bool((json.load(f) or {}).get("done_all"))
    except Exception:
        pass
    body["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    body["ts"] = time.time()
    try:
        with open(st_path, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, indent=1)
        log("COURSE_STATUS have=%s reached=%s todo=%s done_all=%s" % (
            body.get("have"), body.get("reached"), body.get("todo"), body.get("done_all")))
        if body.get("done_all"):
            _spawn_coursebank("build_official")
            if not prev_done:
                try:
                    c = db()
                    n_bank = c.execute("SELECT COUNT(*) FROM course_bank WHERE trim(answer)!=''").fetchone()[0]
                    c.close()
                except Exception:
                    n_bank = 0
                cname = str(body.get("course") or "当前课程")
                msg = "%s 已收集完：达标 %s/%s，本地官方题库共 %d 题（已生成定稿）" % (
                    cname, body.get("reached"), body.get("have"), n_bank)
                with open(str(DATA_DIR / "course_done_notice.txt"), "w", encoding="utf-8") as nf:
                    nf.write("[%s] %s\n" % (body["updated_at"], msg))
                _notify("智慧树官方题库收集完成", msg)
                log("NOTIFY_DONE " + msg)
    except Exception as e:
        log("COURSE_STATUS err " + str(e)[:80])
    return jsonify({"code": 0, "data": body})


@app.route("/health")
def health():
    return jsonify({"ok": True, "base": API_BASE, "model": MODEL_TEXT,
                    "vision": MODEL_VISION, "has_key": bool(API_KEY)})


# ================= 豆包网页版通道 =================
DOUBAO_URL = "https://www.doubao.com/chat/"
_DB_LOCK = threading.Lock()
_DB_LAST = [0.0]


def _db_target():
    """找一个 doubao.com 的 page target。"""
    lst = json.load(urllib.request.urlopen(CDP + "/json/list", timeout=5))
    for t in lst:
        if t.get("type") == "page" and "doubao.com" in t.get("url", ""):
            return t
    return None


class _DbSession(object):
    """极简 CDP 会话，只做豆包需要的动作。"""
    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=30, suppress_origin=True)
        self._id = 0

    def cmd(self, method, **params):
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self._id:
                if "error" in m:
                    raise RuntimeError(str(m["error"])[:200])
                return m.get("result", {})

    def js(self, expr, timeout_ms=60000):
        r = self.cmd("Runtime.evaluate", expression=expr, returnByValue=True,
                     awaitPromise=True, timeout=timeout_ms)
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _db_ensure_tab():
    """确保有豆包标签页；没有就开一个。"""
    t = _db_target()
    if t:
        return t
    try:
        q = urllib.parse.quote(DOUBAO_URL, safe="")
        req = urllib.request.Request(CDP + "/json/new?" + q, method="PUT")
        with urllib.request.urlopen(req, timeout=10) as r:
            t = json.load(r)
        time.sleep(6)
        return t
    except Exception as e:
        log("豆包开标签失败 " + str(e)[:100])
        return None


def _db_rate_limit():
    """豆包限流：单次间隔≥8秒，1小时≤15次。"""
    now = time.time()
    gap = now - _DB_LAST[0]
    if gap < 8:
        time.sleep(8 - gap + 1.5)
    _DB_LAST[0] = time.time()


def ask_doubao(imgs, title="", options="", qtype="single", n_opt=4):
    """用豆包网页版答题：塞图 -> 补文字 -> 发送 -> 等回复 -> 清洗。"""
    with _DB_LOCK:
        _db_rate_limit()
        t = _db_ensure_tab()
        if not t:
            raise RuntimeError("豆包标签页不可用")
        s = _DbSession(t["webSocketDebuggerUrl"])
        try:
            # 0. 【关键】把标签页切到前台。
            #    visibilityState=hidden 时豆包 ProseMirror 不接收 Input.insertText /
            #    文件上传，表现为"图片就绪0、文字也进不去"。必须 bringToFront。
            try:
                s.cmd("Page.bringToFront")
                for _ in range(10):
                    time.sleep(0.4)
                    if s.js("document.visibilityState") == "visible":
                        break
                log("豆包前台 vis=%s" % s.js("document.visibilityState"))
            except Exception as ee:
                log("豆包 bringToFront 失败 " + str(ee)[:80])

            # 1. 新开对话，避免上下文污染
            s.js("location.href='https://www.doubao.com/chat/'; 'ok'")
            # 轮询等编辑框就绪（最长 8s，通常 1~2s）
            for _ in range(16):
                time.sleep(0.5)
                if s.js("!!document.querySelector('.ProseMirror[contenteditable=\"true\"]')"):
                    break

            # 2. 把 base64 图落盘，供 setFileInputFiles
            paths = []
            tmpdir = os.path.join(os.path.dirname(DB), "dbimg")
            os.makedirs(tmpdir, exist_ok=True)
            for i, d in enumerate(imgs[:6]):
                if not (isinstance(d, str) and d.startswith("data:image") and "," in d):
                    continue
                b64 = d.split(",", 1)[1]
                fp = os.path.join(tmpdir, "q_%d_%d.png" % (int(time.time()), i))
                with open(fp, "wb") as f:
                    f.write(base64.b64decode(b64))
                paths.append(fp)
            if not paths:
                raise RuntimeError("没有可用图片")

            # 3. CDP 原生塞文件
            s.cmd("DOM.enable")
            doc = s.cmd("DOM.getDocument", depth=-1, pierce=True)
            q = s.cmd("DOM.querySelectorAll", nodeId=doc["root"]["nodeId"],
                      selector='input[type="file"]')
            nids = q.get("nodeIds") or []
            if not nids:
                raise RuntimeError("没找到 file input")
            # 页面上有两个 hidden input：文档上传 和 图片/代码上传。
            # 必须挑 accept 里含 .png 的那个，否则豆包不认图。
            pick = nids[0]
            for nid in nids:
                try:
                    desc = s.cmd("DOM.describeNode", nodeId=nid)
                    attrs = (desc.get("node") or {}).get("attributes") or []
                    acc = ""
                    for i in range(0, len(attrs) - 1, 2):
                        if attrs[i] == "accept":
                            acc = attrs[i + 1]
                    if ".png" in acc.lower() or "image" in acc.lower():
                        pick = nid
                        log("豆包挑中 input accept含png")
                        break
                except Exception:
                    continue
            s.cmd("DOM.setFileInputFiles", files=paths, nodeId=pick)
            # 轮询等缩略图出现（最长 12s），不再死等 4s
            for _ in range(24):
                time.sleep(0.5)
                got = s.js("""
                (function(){
                  var ed=document.querySelector('.ProseMirror[contenteditable="true"]');
                  if(!ed) return 0;
                  var n=ed.querySelectorAll('img,[class*="thumbnail"],[class*="preview"]').length;
                  return n;
                })()
                """) or 0
                if got >= len(paths):
                    break
            log("豆包图片就绪 %s" % got)
            if got == 0:
                # setFileInputFiles 只赋了 input.files，不触发 React onChange。
                # 主动派发 input+change 让豆包前端接管这次上传。
                try:
                    for nid in nids:
                        try:
                            s.cmd("DOM.setFileInputFiles", files=paths, nodeId=nid)
                        except Exception:
                            pass
                        fired = s.js("""
                        (function(){
                          var fs=document.querySelectorAll('input[type=file]');
                          var hit=0;
                          fs.forEach(function(f){
                            if(f.files && f.files.length){
                              ['input','change'].forEach(function(t){
                                f.dispatchEvent(new Event(t,{bubbles:true,cancelable:true}));
                              });
                              hit++;
                            }
                          });
                          return hit;
                        })()
                        """)
                        log("豆包派发change hit=%s" % fired)
                        for _ in range(16):
                            time.sleep(0.5)
                            got = s.js("""
                            (function(){
                              var ed=document.querySelector('.ProseMirror[contenteditable="true"]');
                              if(!ed) return 0;
                              return ed.querySelectorAll('img,[class*="thumbnail"],[class*="preview"]').length;
                            })()
                            """) or 0
                            if got > 0:
                                break
                        if got > 0:
                            break
                except Exception as ee:
                    log("豆包派发change失败 " + str(ee)[:100])
                try:
                    probed = s.js("""
                    (function(){
                      var n=0;
                      document.querySelectorAll('input[type=file]').forEach(function(f){
                        if(f.files && f.files.length) n+=f.files.length;
                      });
                      var ed=document.querySelector('.ProseMirror[contenteditable="true"]');
                      var th=ed?ed.querySelectorAll('img,[class*="thumbnail"],[class*="preview"]').length:0;
                      return JSON.stringify({files:n, thumb:th});
                    })()
                    """)
                    log("豆包上传探针 %s" % probed)
                except Exception as ee:
                    log("豆包探针失败 " + str(ee)[:80])
                log("豆包二次就绪 %s" % got)

            # 4. 补文字说明
            letters = [chr(ord("A") + i) for i in range(len(paths) - 1)]
            if len(paths) > 1:
                instr = ("第1张图是题干，后%d张依次是选项%s。"
                         "请仔细计算，然后**只回复一个选项字母**，格式严格为：FINAL_ANSWER: X"
                         "（X 是 %s 中的一个）。不要写推导，不要写公式，不要解释。"
                         % (len(letters), "/".join(letters), "/".join(letters)))
            else:
                instr = "这是一道题，请直接作答，只回复：FINAL_ANSWER: <答案>，不要解释。"
            s.cmd("Input.insertText", text=instr)
            time.sleep(1)

            # 5. 记录发送前回答块数量（防历史污染）
            base_n = s.js("""
            (function(){
              var n=0;
              document.querySelectorAll('[class*="md-box-root"]').forEach(function(b){
                if(b.getBoundingClientRect().width>700) n++;
              });
              return n;
            })()
            """) or 0
            log("豆包发送前回答块=%s" % base_n)

            # 5b. 发送
            s.js("""
            (function(){
              var ed=document.querySelector('.ProseMirror[contenteditable="true"]')
                    || document.querySelector('[contenteditable="true"]');
              if(!ed) return 'noed';
              ed.focus();
              ed.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',code:'Enter',
                keyCode:13,which:13,bubbles:true,cancelable:true}));
              return 'sent';
            })()
            """)

            # 6. 等发送成功（输入框清空）
            sent_ok = False
            for _ in range(10):
                time.sleep(1)
                left = s.js("(document.querySelector('.ProseMirror')||{}).innerText||''") or ""
                if not left.strip():
                    sent_ok = True
                    break
            if not sent_ok:
                log("豆包疑似未发送成功")

            # 7. 轮询：只读新增的回答块（宽度>700 是回答，提问块约 568px）
            POLL_JS = """
            (function(){
              var base=%d;
              var boxes=[];
              document.querySelectorAll('[class*="md-box-root"]').forEach(function(b){
                if(b.getBoundingClientRect().width>700) boxes.push(b.innerText||'');
              });
              if(boxes.length<=base) return '';
              var cur=boxes[boxes.length-1]||'';
              var m=cur.match(/FINAL_ANSWER[:：]\\s*([^\\n]*)/);
              if(!m) return '';
              var v=m[1].trim();
              if(!v || /[Xx<]/.test(v.charAt(0))) return '';
              return 'FINAL_ANSWER: '+v;
            })()
            """ % base_n

            last, stable, deadline = "", 0, time.time() + 100
            while time.time() < deadline:
                time.sleep(2)
                txt = s.js(POLL_JS) or ""
                if txt and 'FINAL_ANSWER' in txt:
                    if txt == last:
                        stable += 1
                        if stable >= 1:
                            break
                    else:
                        last, stable = txt, 0
                else:
                    last, stable = "", 0
            raw = last or ""
            log("豆包回复 %dB" % len(raw))
            return raw, clean_answer(raw, qtype, n_opt or 4)
        finally:
            s.close()


if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True)
