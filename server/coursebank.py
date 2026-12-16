#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""智慧树通用课程题库：从 5100 缓存打包指定课程题库（题干+选项+答案），
并按 course_status.json 的课程名自动定稿输出至 <ZHS_BANK_DIR>/<课程名>.json。

用法:
  python3 coursebank.py build [--course=课程名]
  python3 coursebank.py build_official [--final] [--course=课程名]
  python3 coursebank.py info [--course=课程名]
  python3 coursebank.py lookup 题干关键词
  python3 coursebank.py import [--force]
"""
import json, os, re, sqlite3, sys, time

_HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.expanduser(os.environ.get("ZHS_DATA_DIR") or os.path.join(_HERE, "..", "data"))
STATE_DIR = os.path.abspath(STATE_DIR)
CACHE_DB = os.path.join(STATE_DIR, "cache.db")
RECENT = os.path.join(STATE_DIR, "recent_queries.jsonl")
SERVER_LOG = os.path.join(STATE_DIR, "server.log")
COURSE_STATUS = os.path.join(STATE_DIR, "course_status.json")
# 定稿题库输出目录（默认 <data>/banks，可用 ZHS_BANK_DIR 覆盖）
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("ZHS_BANK_DIR") or os.path.join(STATE_DIR, "banks")))
os.makedirs(DATA_DIR, exist_ok=True)


def get_course_meta(override_course=None):
    course = (override_course or "").strip()
    course_id = ""
    try:
        with open(COURSE_STATUS, encoding="utf-8") as f:
            st = json.load(f) or {}
        if not course:
            course = str(st.get("course") or "").strip()
        course_id = str(st.get("course_id") or "").strip()
    except Exception:
        pass
    if not course:
        course = "智慧树课程"
    return course, course_id


def sanitize_filename(name):
    s = re.sub(r'[\\/:*?"<>|\r\n]+', "", str(name or "")).strip().strip(".")
    return s or "未命名课程"


def _course_core(name):
    s = str(name or "")
    s = re.sub(r"^[^·]*·", "", s)
    s = re.sub(r"智慧树", "", s)
    s = re.sub(r"[（()）\s·]+", "", s)
    return s.lower()


def _course_matches(row_course, target_course):
    if not target_course:
        return True
    rc = str(row_course or "").strip()
    if rc == target_course:
        return True
    c1 = _course_core(rc)
    c2 = _course_core(target_course)
    if not c1 or not c2:
        return False
    if c1 == c2:
        return True
    if min(len(c1), len(c2)) >= 3 and (c1 in c2 or c2 in c1):
        return True
    return False


def _out_paths(course_name):
    safe = sanitize_filename(course_name)
    return (
        os.path.join(DATA_DIR, f"{safe}_题库.json"),
        os.path.join(DATA_DIR, f"{safe}_题库.db"),
    )


def _strip_img_marker(x):
    import re
    return re.sub(r"[（(]\s*图片题\s*[）)]|\[图片题\]", "", str(x or "")).strip()


def _norm(t, o):
    import re
    s = (_strip_img_marker(t) + "|" + _strip_img_marker(o)).lower()
    return re.sub(r"[\s\u00a0.,。、;；:：?？!！()（）【】\[\]{}<>《》'\"“”‘’\-—_~～]", "", s)


def load_items(course_name=None):
    """合并两个来源（官方优先，大模型只收“判对过”的）：
    ① 5100 course_bank —— 解析页收录的官方参考答案（最高优先，按课程名过滤）
    ② recent_queries.jsonl —— 刷题时 /query 的记录；只有平台判对过的答案才收
       （解析页回写 /mark 时会带 right 答案，对应记录 src=bank/ai 且 same 题）。
    """
    if course_name is None:
        course_name, _ = get_course_meta()
    items = {}
    # ① 官方题库
    try:
        c = sqlite3.connect(CACHE_DB)
        for title, options, answer, course in c.execute("select title, options, answer, course from course_bank"):
            if not answer:
                continue
            if not _course_matches(course, course_name):
                continue
            k = _norm(title, options)
            items[k] = {"title": title, "options": options, "answer": answer,
                        "source": "official", "course": course or course_name}
        c.close()
    except Exception:
        pass
    # ② 大模型记录：只收平台判定正确的（解析页 /mark 回写的 right 与 query 答案一致）
    try:
        with open(RECENT, encoding="utf-8") as f:
            lines = f.readlines()[-5000:]
    except FileNotFoundError:
        lines = []
    qrecs = []
    for line in lines:
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("ts", 0):
            qrecs.append(r)
    # 先收集 /mark 写回的“正确答案”集合（题面 key -> right）
    # /mark 记录在 server.log（格式：[HH:MM:SS] MARK wrong=B right=A bad_count=1 key=题干|选项...）
    rights = {}
    try:
        srv = SERVER_LOG
        with open(srv, encoding="utf-8", errors="replace") as f:
            for line in f.readlines()[-40000:]:
                if " MARK " not in line:
                    continue
                import re as _re
                m = _re.search(r"right=([^ ]*) ", line)
                ki = line.find("key=")
                if not m or ki < 0:
                    continue
                rt = m.group(1).strip()
                kk = line[ki+4:].strip()
                if rt and kk:
                    rights[_norm(kk, "")] = rt
    except Exception:
        pass
    for r in qrecs:
        t, o, a = r.get("title", ""), r.get("options", ""), (r.get("answer") or "").strip()
        if not a or r.get("msg") == "fail":
            continue
        k = _norm(t, o)
        if not k.strip("|"):
            continue
        if k in items:  # 官方优先
            continue
        # 大模型答案必须被平台判对过才收
        rt = rights.get(k)
        if not rt:
            continue
        if _norm_answer(rt) != _norm_answer(a):
            continue
        items[k] = {"title": t, "options": o, "answer": a,
                    "source": r.get("msg", "query"), "course": course_name,
                    "ts": r.get("ts", 0)}
    return list(items.values())


def _norm_answer(x):
    return str(x or "").replace(" ", "").replace("；", "").strip().upper()


def _all_questions_done():
    """整门课所有有题知识点是否都已跑完：以用户脚本上报的实时平台状态 course_status.json 为准。
    仅当 have > 0 且 todo == 0 且 done_all == True 时才算定稿，避免 course_bank 条数 >= 知识点数时提前误定稿。"""
    try:
        st = json.load(open(COURSE_STATUS, encoding="utf-8"))
        have = int(st.get("have") or 0)
        todo = int(st.get("todo") if st.get("todo") is not None else -1)
        if have > 0 and todo == 0 and bool(st.get("done_all")):
            return True
    except Exception:
        pass
    return False


def build(override_course=None):
    course_name, course_id = get_course_meta(override_course)
    out_json, out_db = _out_paths(course_name)
    out = []
    for it in load_items(course_name):
        out.append({
            "course": course_name, "course_id": course_id,
            "title": it["title"], "options": it["options"], "answer": it["answer"],
            "source": it.get("source", ""), "updated": it.get("ts", 0) and time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(it["ts"])) or "",
        })
    payload = {
        "course": course_name, "course_id": course_id,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "final": bool(_all_questions_done()),
        "count": len(out), "questions": out,
    }
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    if os.path.exists(out_db):
        os.remove(out_db)
    db = sqlite3.connect(out_db)
    db.execute("CREATE TABLE bank(course TEXT, course_id TEXT, title TEXT, options TEXT, answer TEXT, source TEXT, updated TEXT)")
    db.executemany("INSERT INTO bank VALUES(?,?,?,?,?,?,?)",
                   [(x["course"], x["course_id"], x["title"], x["options"], x["answer"], x["source"], x["updated"]) for x in out])
    db.commit(); db.close()
    return len(out), out_json, out_db


def build_official(force_final=False, override_course=None):
    """生成「本地题库」：官方答案优先，大模型只收平台判对的。
    每轮更新；仅当 course_status.json 满足 have>0 && todo==0 && done_all==true（或显式 --final）时，
    按页面课程名定稿落盘至 <ZHS_BANK_DIR>/<课程名>.json。"""
    course_name, course_id = get_course_meta(override_course)
    safe = sanitize_filename(course_name)
    out = []
    for it in load_items(course_name):
        out.append({
            "course": course_name, "course_id": course_id,
            "title": it["title"], "options": it["options"], "answer": it["answer"],
            "source": it.get("source", ""),
            "updated": it.get("ts", 0) and time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(it["ts"])) or "",
        })
    final = bool(force_final) or _all_questions_done()
    payload = {"course": course_name, "course_id": course_id,
               "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "final": final, "count": len(out), "questions": out}
    os.makedirs(DATA_DIR, exist_ok=True)
    paths = [
        os.path.join(DATA_DIR, f"{safe}_题库_official.json"),
        os.path.join(DATA_DIR, f"{safe}_official.json"),
    ]
    if final:
        paths.append(os.path.join(DATA_DIR, f"{safe}.json"))
    for path in paths:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
    return len(out), final, paths


def info(override_course=None):
    course_name, _ = get_course_meta(override_course)
    out_json, out_db = _out_paths(course_name)
    print("active course:", course_name, "| matched bank items:", len(load_items(course_name)))
    for p in (out_json, out_db):
        print(p, "exists" if os.path.exists(p) else "missing", os.path.getsize(p) if os.path.exists(p) else 0)
    if os.path.exists(out_json):
        d = json.load(open(out_json, encoding="utf-8"))
        print("course:", d["course"], "count:", d["count"], "built:", d["built_at"])
        import collections
        print("sources:", dict(collections.Counter(x.get("source", "") for x in d.get("questions", []))))


def lookup(word, override_course=None):
    course_name, _ = get_course_meta(override_course)
    _, out_db = _out_paths(course_name)
    if not os.path.exists(out_db):
        print("题库未生成，先 build"); return
    db = sqlite3.connect(out_db)
    for r in db.execute("select title, options, answer, updated from bank where title like ? or options like ? limit 20", ("%" + word + "%", "%" + word + "%")):
        print("Q:", r[0][:60], "| A:", r[2], "|", r[3])
        print("   选项:", r[1].replace("\n", " / ")[:160])


def import_to_5100(force=False, override_course=None):
    course_name, _ = get_course_meta(override_course)
    out_json, _ = _out_paths(course_name)
    if not os.path.exists(out_json):
        print("题库未生成，先 build"); return
    d = json.load(open(out_json, encoding="utf-8"))
    c = sqlite3.connect(CACHE_DB)
    c.execute("CREATE TABLE IF NOT EXISTS qa4(q TEXT PRIMARY KEY, a TEXT, ts REAL)")
    added = skipped = 0
    for x in d["questions"]:
        key = x.get("key") or (str(x.get("title", "")).strip() + "|" + str(x.get("options", "")).strip())
        ans = x["answer"]
        ex = c.execute("select a from qa4 where q=?", (key,)).fetchone()
        if ex and not force:
            skipped += 1; continue
        c.execute("INSERT OR REPLACE INTO qa4 VALUES(?,?,?)", (key, ans, time.time()))
        added += 1
    c.commit(); c.close()
    print("imported:", added, "skipped(existing):", skipped)


def _arg_course():
    for a in sys.argv[2:]:
        if a.startswith("--course="):
            return a.split("=", 1)[1]
    return None


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    oc = _arg_course()
    if cmd == "build":
        n, oj, od = build(override_course=oc); print("built", n, "questions ->", oj, od)
    elif cmd == "build_official":
        ff = "--final" in sys.argv
        n, fin, paths = build_official(force_final=ff, override_course=oc)
        print("built_official", n, "final" if fin else "wip", "->", paths[-1] if fin else paths[1])
    elif cmd == "build_final":
        ff = "--force" in sys.argv or "--final" in sys.argv
        n, fin, paths = build_official(force_final=ff, override_course=oc)
        print("built_final", n, "final" if fin else "wip", "->", paths[-1] if fin else paths[1])
    elif cmd == "info":
        info(override_course=oc)
    elif cmd == "lookup":
        lookup(sys.argv[2] if len(sys.argv) > 2 else "", override_course=oc)
    elif cmd == "import":
        import_to_5100("--force" in sys.argv, override_course=oc)
    else:
        print(__doc__)
