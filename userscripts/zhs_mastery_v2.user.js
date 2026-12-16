// ==UserScript==
// @name         智慧树掌握度·OCS联动
// @namespace    zhs-mastery-ocs
// @version      2.2.3
// @description  通用跨课程：自动挑掌握度最低的知识点→去提升→OCS本地库答题（未命中盲选占位）→自动交卷→解析页收录官方答案回写 5100 题库→多轮复刷拉满掌握度并自动定稿
// @match        https://ai-smart-course-student-pro.zhihuishu.com/*
// @match        https://studentexamcomh5.zhihuishu.com/studentReviewTestOrExam/*
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        unsafeWindow
// @run-at       document-idle
// ==/UserScript==
(function () {
  'use strict';

  // 兜底入口：未识别到任何课程上下文时回到平台首页；首次手动打开某课程的 knowledgeStudy 页后会自动记住该课程。
  const DEFAULT_KS = 'https://ai-smart-course-student-pro.zhihuishu.com/';
  const TARGET = 97;          // 平台满分封顶：5/5 全对也只给 97%
  const MAX_STUCK = 2;        // 连续 2 轮没涨分就先跳过推进下一节（收尾阶段会自动多轮复刷）
  const ASK_BASE = 'http://127.0.0.1:5100';
  const CTX_KEY = 'zma2_ctx';
  const LEGACY_STATE_KEY = 'zma2_state';

  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
  const text = el => ((el && el.innerText) || '').trim();

  function log() {
    try { console.log('[ZMA]', ...arguments); } catch (e) {}
  }

  // ---------- 跨 origin 状态（ScriptCat GM 存储） ----------
  async function gv(k, d) {
    try {
      let v = GM_getValue(k, d);
      if (v && typeof v.then === 'function') v = await v;
      return v === undefined || v === null ? d : v;
    } catch (e) { return d; }
  }
  async function sv(k, v) {
    try {
      let r = GM_setValue(k, v);
      if (r && typeof r.then === 'function') await r;
    } catch (e) {}
  }
  let st = null;
  let ctx = null;

  function extractCourseFromUrl(u) {
    const s = String(u || '');
    const m1 = s.match(/\/knowledgeStudy\/(\d+)\/(\d+)/);
    if (m1) {
      return {
        courseId: m1[1],
        classId: m1[2],
        ksUrl: 'https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/knowledgeStudy/' + m1[1] + '/' + m1[2]
      };
    }
    const m2 = s.match(/\/studentReviewTestOrExam\/\d+\/\d+\/\d+\/(\d+)/);
    const mc = s.match(/[?&]classId=(\d+)/);
    if (m2) {
      return {
        courseId: m2[1],
        classId: mc ? mc[1] : '',
        ksUrl: mc ? ('https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/knowledgeStudy/' + m2[1] + '/' + mc[1]) : ''
      };
    }
    return null;
  }

  function detectCourseNameFromDom(courseId) {
    const sels = ['.course-name', '.course-title', '.courseName', '.top-course-name', '.header-title', 'h1'];
    for (const sel of sels) {
      for (const el of $$(sel)) {
        if (el.offsetParent === null) continue;
        const name = fmt(text(el));
        if (!name || name.length < 2 || name.length > 40) continue;
        if (/无法预览|下载|提示|确认|取消/.test(name)) continue;
        return (name.startsWith('智慧树') || name.includes('·智慧树')) ? name : ('智慧树 ' + name);
      }
    }
    return '';
  }

  async function syncContext() {
    const saved = await gv(CTX_KEY, null);
    const parsed = extractCourseFromUrl(location.href);
    const courseId = (parsed && parsed.courseId) || (saved && saved.courseId) || '';
    const classId = (parsed && parsed.classId) || (saved && saved.classId) || '';
    const ksUrl = (parsed && parsed.ksUrl) ||
      (courseId && classId ? ('https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/knowledgeStudy/' + courseId + '/' + classId) : '') ||
      (saved && saved.ksUrl) || DEFAULT_KS;

    let courseName = '';
    if (location.href.indexOf('/knowledgeStudy/') >= 0) {
      courseName = detectCourseNameFromDom(courseId);
    }
    if (!courseName && saved && (!courseId || !saved.courseId || saved.courseId === courseId) && saved.courseName) {
      courseName = saved.courseName;
    }
    if (!courseName) {
      courseName = '智慧树课程';
    }

    const next = { courseId, classId, ksUrl, courseName };
    const changed = !ctx || ctx.courseId !== next.courseId || ctx.classId !== next.classId ||
      ctx.ksUrl !== next.ksUrl || ctx.courseName !== next.courseName;
    const savedChanged = !saved || saved.courseId !== next.courseId || saved.classId !== next.classId ||
      saved.ksUrl !== next.ksUrl || saved.courseName !== next.courseName;
    ctx = next;
    if (savedChanged) await sv(CTX_KEY, next);
    if (changed && location.hostname === 'ai-smart-course-student-pro.zhihuishu.com') {
      try { localStorage.setItem(CTX_KEY, JSON.stringify(next)); } catch (e) {}
    }
    return ctx;
  }

  function getKsUrl() { return (ctx && ctx.ksUrl) || DEFAULT_KS; }
  function getCourseName() { return (ctx && ctx.courseName) || '智慧树课程'; }
  function getStateKey() { return (ctx && ctx.courseId) ? ('zma2_state_' + ctx.courseId) : LEGACY_STATE_KEY; }

  async function loadState() {
    const sk = getStateKey();
    let s = await gv(sk, null);
    if ((!s || typeof s !== 'object') && ctx && ctx.courseId) {
      const legacy = await gv(LEGACY_STATE_KEY, null);
      if (legacy && typeof legacy === 'object' && (!legacy.courseId || legacy.courseId === ctx.courseId)) {
        s = Object.assign({}, legacy, { courseId: ctx.courseId });
        await sv(sk, s);
      }
    }
    if (!s || typeof s !== 'object') s = {};
    s.courseId = (ctx && ctx.courseId) || s.courseId || '';
    s.cur = s.cur || null;
    s.attempts = s.attempts || {};
    s.done = s.done || {};
    s.skip = s.skip || {};
    s.log = s.log || [];
    return s;
  }
  async function saveState() { try { await sv(getStateKey(), st); } catch (e) {} }
  function note(msg) {
    log(msg);
    try {
      st.log.push(new Date().toISOString().slice(11, 19) + ' ' + msg);
      if (st.log.length > 80) st.log = st.log.slice(-80);
    } catch (e) {}
  }

  // ---------- 页面动作（只派发合成事件，不移动系统鼠标/不抢焦点） ----------
  let fireErrLogged = false;
  function fire(el) {
    if (!el) return false;
    try { el.scrollIntoView({ block: 'center' }); } catch (e) {}
    const b = el.getBoundingClientRect();
    const x = b.left + b.width / 2, y = b.top + b.height / 2;
    let W;
    try { W = (typeof unsafeWindow !== 'undefined' && unsafeWindow) || window; } catch (e) { W = window; }
    ['pointerover', 'pointerenter', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(t => {
      const init = { bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0 };
      try {
        const ev = new W.MouseEvent(t, Object.assign({ view: W }, init));
        el.dispatchEvent(ev);
      } catch (e) {
        if (!fireErrLogged) { fireErrLogged = true; log('fire(view) err: ' + (e && e.message)); }
        try { el.dispatchEvent(new W.MouseEvent(t, init)); } catch (e2) {
          if (!fireErrLogged) { fireErrLogged = true; log('fire err: ' + (e2 && e2.message)); }
        }
      }
    });
    return true;
  }
  function leafByText(re) {
    const all = $$('*');
    for (const el of all) {
      if (el.children.length === 0 && re.test((el.innerText || '').trim())) return el;
    }
    return null;
  }
  function fmt(s) {
    return String(s || '')
      .replace(/\u00a0/g, ' ')
      .replace(/[^\S\n]+/g, ' ')
      .replace(/ *\n */g, '\n')
      .replace(/\n{2,}/g, '\n')
      .trim();
  }

  function kind() {
    const u = location.href;
    if (u.indexOf('studentReviewTestOrExam') >= 0) return 'exam';
    if (u.indexOf('/knowledgeStudy/') >= 0) return 'course';
    if (u.indexOf('/learnPage/') >= 0) return 'learn';
    if (u.indexOf('/masteryHistory/') >= 0) return 'history';
    if (u.indexOf('/point/') >= 0) return 'point';
    if (u.indexOf('/examPreview/') >= 0) return 'preview';
    return 'other';
  }

  // ---------- 课程页 ----------
  function readCards() {
    return $$('.item-content').map(c => {
      const t = (c.innerText || '').replace(/\n/g, '~');
      const m = t.match(/~(\d+)%~掌握度/);
      return { el: c, name: t.split('~')[0].trim(), mastery: m ? parseInt(m[1], 10) : -1 };
    });
  }
  function resolveRound(cur, cards) {
    const card = cards.find(c => c.name === cur.name);
    const now = card ? card.mastery : -2;
    const a = st.attempts[cur.name] || { best: -1, stuck: 0 };
    if (now >= TARGET) {
      st.done[cur.name] = now;
      delete st.attempts[cur.name];
      delete st.skip[cur.name];
      note(`完成 ${cur.name} → ${now}%`);
    } else if (cur.allCorrect && Math.max(cur.score || 0, now >= 0 ? now : 0) >= 95) {
      // 平台掌握度不是单纯正确率（全对也只显示 96~97%），仅在接近封顶(>=95%)且全对时才记完成，避免 71% 提前锁死
      const sc = Math.max(cur.score || 0, now >= 0 ? now : 0);
      st.done[cur.name] = sc;
      delete st.attempts[cur.name];
      delete st.skip[cur.name];
      note(`全对封顶 ${cur.name} → ${sc}%`);
    } else if (now >= 0) {
      if (now > (a.best == null ? -1 : a.best)) a.stuck = 0;
      else a.stuck = (a.stuck || 0) + 1;
      a.best = Math.max(a.best == null ? -1 : a.best, now);
      st.attempts[cur.name] = a;
      if (a.stuck >= MAX_STUCK) {
        st.skip[cur.name] = true;
        note(`跳过 ${cur.name}（${a.stuck} 轮没涨，最好 ${a.best}%）`);
      } else {
        note(`${cur.name} ${cur.before}%→${now}%（最好 ${a.best}%，连没涨 ${a.stuck}）`);
      }
    } else if (now === -1) {
      st.skip[cur.name] = 'noquiz';
      note(`排除无题知识点 ${cur.name}`);
    } else {
      note(`${cur.name} 结算时找不到卡片`);
    }
    st.lastScore = now;
  }

  let lastAction = 0, lastSig = '', lastChange = 0, lastSubmitAt = 0, allDoneSince = 0;
  let submitTries = 0, previewDone = false, curKind = '', pageAt = Date.now();
  let navTries = 0, navAt = 0, abandonAt = 0, stallReloaded = false, nudgeAt = 0, nudgeCount = 0;
  let cardNudgeAt = 0, blindPickAt = 0; let lastCardClickAt = 0, lastCardSig = '';
  let stallJumpAt = 0, stallJumpCount = 0;
  let examVerified = false, examVerifying = false;

  async function courseTick() {
    const cards = readCards();
    if (!cards.length) return;
    const now = Date.now();

    if (st.cur) {
      const ph = st.cur.phase || '';
      if (ph === 'learn' || ph === 'history' || ph === 'picked') {
        // 还没进答题页就回到了课程页：短时间重试点击卡片，久了算一轮失败
        if (now - (st.cur.at || 0) > 30000) {
          const a = st.attempts[st.cur.name] || { best: -1, stuck: 0 };
          a.stuck = (a.stuck || 0) + 1;
          st.attempts[st.cur.name] = a;
          if (a.stuck >= MAX_STUCK) st.skip[st.cur.name] = true;
          note(`${st.cur.name} 没能进入答题页，记一次未涨（${a.stuck}）`);
          st.cur = null;
          await saveState();
        } else if (now - navAt > 2500 && navTries < 3) {
          navTries++; navAt = now;
          const c = cards.find(x => x.name === st.cur.name);
          if (c) fire(c.el.querySelector('.item-title') || c.el);
          else { navTries = 3; }
        }
        return;
      }
      // 完成一轮：以课程页卡片上的平台掌握度结算
      resolveRound(st.cur, cards);
      st.cur = null;
      await saveState();
    }

    if (now - lastAction < 700) return;
    // 一次性升级迁移（v2.0.12）：清掉 <95 的误标 done，并释放非 noquiz 的 skip（多选题/卡题修复后重刷）
    if ((st.ver || 0) < 2012) {
      let clearedDone = 0, clearedSkip = 0;
      for (const k of Object.keys(st.done || {})) {
        if ((st.done[k] || 0) < 95) { delete st.done[k]; clearedDone++; }
      }
      for (const k of Object.keys(st.skip || {})) {
        if (st.skip[k] !== 'noquiz') {
          delete st.skip[k];
          if (st.attempts && st.attempts[k]) st.attempts[k].stuck = 0;
          clearedSkip++;
        }
      }
      st.ver = 2012;
      st.retryPass = 0;
      await saveState();
      if (clearedDone || clearedSkip) note(`v2.0.12 清理状态：重放 done<95 ${clearedDone} 个、skip ${clearedSkip} 个`);
    }
    // 已标记 done 但分数 <95 的视为脏数据，重新放回待刷队列
    for (const k of Object.keys(st.done || {})) { if ((st.done[k] || 0) < 95) delete st.done[k]; }
    const todo = cards.filter(c => c.mastery >= 0 && c.mastery < TARGET && !st.skip[c.name] && !st.done[c.name]);
    const reachedCnt = cards.filter(c => c.mastery >= TARGET).length;
    const haveCnt = cards.filter(c => c.mastery >= 0).length;
    if (!todo.length) {
      // 扫完一轮后，若还有因未达标暂跳过的知识点，自动释放进入下一轮复刷（最多 3 轮，逐轮收齐漏题）
      const retryable = Object.keys(st.skip || {}).filter(k => st.skip[k] !== 'noquiz');
      if (retryable.length && (st.retryPass || 0) < 3) {
        st.retryPass = (st.retryPass || 0) + 1;
        for (const k of retryable) {
          delete st.skip[k];
          if (st.attempts && st.attempts[k]) st.attempts[k].stuck = 0;
        }
        await saveState();
        note(`本轮扫完，释放 ${retryable.length} 个未达标知识点进入第 ${st.retryPass} 轮复刷`);
        return;
      }
      if (!st._reported) {
        st._reported = true; await saveState();
        note(`本轮收工：达标 ${reachedCnt}/${haveCnt}（有题知识点）`);
        postJson(`${ASK_BASE}/course_status`, {
          course: getCourseName(), course_id: (ctx && ctx.courseId) || '',
          total: cards.length, have: haveCnt, reached: reachedCnt,
          todo: 0, done_all: true
        });
      }
      return;
    }
    if (!st._lastStatusAt || now - st._lastStatusAt > 60000) {
      st._lastStatusAt = now;
      postJson(`${ASK_BASE}/course_status`, {
        course: getCourseName(), course_id: (ctx && ctx.courseId) || '',
        total: cards.length, have: haveCnt, reached: reachedCnt,
        todo: todo.length, done_all: false
      });
    }
    todo.sort((a, b) => a.mastery - b.mastery || a.name.length - b.name.length);
    const pick = todo[0];
    lastAction = now; navAt = now; navTries = 1;
    st._reported = false;
    st.cur = { name: pick.name, before: pick.mastery, at: now, phase: 'learn' };
    await saveState();
    note(`下一节：${pick.name}（${pick.mastery}%）`);
    const t = pick.el.querySelector('.item-title') || pick.el;
    try { t.click(); } catch (e) { fire(t); }
  }

  // ---------- 学习页：去提升 ----------
  async function learnTick() {
    if (!st.cur) return;
    const now = Date.now();
    if (now - lastAction < 700) return;
    const btn = $('button.simplified-mastery__action') ||
      (($('.simplified-mastery__action-text') || {}).closest && $('.simplified-mastery__action-text').closest('button')) ||
      leafByText(/^去提升$/);
    if (!btn) {
      if (now - pageAt > 25000) {
        note('学习页 25s 找不到「去提升」，回课程页');
        location.href = getKsUrl();
      }
      return;
    }
    lastAction = now;
    navTries++;
    st.cur.phase = 'history';
    await saveState();
    if (navTries % 2 === 1) fire(btn);
    else { try { btn.click(); } catch (e) { fire(btn); } }
    if (now - pageAt > 25000) {
      note('学习页点击「去提升」无响应，回课程页');
      location.href = getKsUrl();
    }
  }

  // ---------- 掌握度历史页：提升 ----------
  async function historyTick() {
    if (!st.cur) return;
    const now = Date.now();
    if (now - lastAction < 700) return;
    const b = $('.improve-btn');
    if (!b) {
      if (now - pageAt > 30000) { location.href = getKsUrl(); }
      return;
    }
    lastAction = now;
    navTries++;
    st.cur.phase = 'exam';
    await saveState();
    if (navTries % 2 === 1) fire(b);
    else { try { b.click(); } catch (e) { fire(b); } }
    if (now - pageAt > 30000) { location.href = getKsUrl(); }
  }

  // OCS 的 smart-work 遇到纯图片题干（.centent-pre 没文字）会报「题目为空」直接跳过；
  // 给这类题干塞一个不可见占位文本，让 OCS 正常把图片发给 5100 题库（仍由 OCS 读题/作答）。
  function ensurePlaceholders() {
    try {
      for (const el of $$('.centent-pre')) {
        if (el.querySelector('.zma-ph')) continue;
        if ((el.innerText || '').trim()) continue;
        if (!el.querySelector('img')) continue;
        const sp = document.createElement('span');
        sp.className = 'zma-ph';
        sp.style.cssText = 'position:fixed;left:-9999px;top:0;width:1px;height:1px;overflow:hidden;';
        sp.textContent = '（图片题）';
        el.appendChild(sp);
      }
    } catch (e) {}
  }

  // ---------- 答题页：等 OCS 引擎答完 → 交卷 ----------
  function cardState() {
    const nodes = $$('.font-sec-style-node');
    const unanswered = nodes.filter(e => /no-answer/.test(((e.parentElement || e).className) || '')).map(e => (e.innerText || '').trim());
    const pr = ($('.ETC-right') || {}).innerText || '';
    const pm = pr.match(/(\d+(?:\.\d+)?)\s*%/);
    const picked = $$('i.iconfont.checkedIcon, .el-checkbox__input.is-checked, .el-radio__input.is-checked').length;
    const fills = $$('.fillAnswer input, .fillAnswer textarea, input.el-input__inner, textarea').filter(e => e.type !== 'file' && e.value).length;
    return { n: nodes.length, unanswered, prog: pm ? parseFloat(pm[1]) : -1, picked, fills };
  }
  function closeSubmitDialog() {
    const dlgs = $$('.el-dialog__wrapper').filter(w => w.getBoundingClientRect().height > 0);
    for (const dlg of dlgs) {
      if (!/提交|交卷/.test(dlg.innerText || '')) continue;
      const btns = $$('button, .el-dialog__footer span', dlg).filter(x => /^(确定|确认|好的|交卷)/.test((x.innerText || '').trim()));
      if (btns[0]) { fire(btns[0]); return true; }
    }
    return false;
  }
  function fillInput(el, val) {
    if (!el) return false;
    const v = String(val == null ? '' : val);
    let W;
    try { W = (typeof unsafeWindow !== 'undefined' && unsafeWindow) || window; } catch (e) { W = window; }
    try { el.focus(); } catch (e) {}
    try {
      const proto = el.tagName === 'TEXTAREA' ? W.HTMLTextAreaElement.prototype : W.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, v);
    } catch (e) { el.value = v; }
    try {
      el.dispatchEvent(new W.InputEvent('input', { bubbles: true, cancelable: true, inputType: 'insertText', data: v }));
    } catch (e) {
      try { el.dispatchEvent(new W.Event('input', { bubbles: true })); } catch (e2) {}
    }
    try { el.dispatchEvent(new W.Event('change', { bubbles: true })); } catch (e) {}
    try { el.dispatchEvent(new W.KeyboardEvent('keyup', { bubbles: true, key: 'Enter' })); } catch (e) {}
    try {
      const vue = (el.parentElement && el.parentElement.__vue__) || el.__vue__;
      if (vue && typeof vue.$emit === 'function') {
        vue.$emit('input', v);
        vue.$emit('change', v);
      }
    } catch (e) {}
    try { el.dispatchEvent(new W.Event('blur', { bubbles: true })); } catch (e) {}
    try { el.blur(); } catch (e) {}
    return true;
  }

  async function cdpClick(el) {
    if (!el) return false;
    try { el.scrollIntoView({ block: 'center' }); } catch (e) {}
    await sleep(60);
    const b = el.getBoundingClientRect();
    if (b.width > 0 && b.height > 0) {
      const x = b.left + b.width / 2, y = b.top + b.height / 2;
      try {
        await fetch(location.origin + '/ocs-script-actions', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ property: 'mouse.click', args: [x, y] })
        });
        return true;
      } catch (e) {}
    }
    return fire(el);
  }

  async function cdpTypeInput(el, val) {
    if (!el) return false;
    const v = String(val == null ? '' : val);
    let W;
    try { W = (typeof unsafeWindow !== 'undefined' && unsafeWindow) || window; } catch (e) { W = window; }
    try { el.scrollIntoView({ block: 'center' }); } catch (e) {}
    await sleep(60);
    // 先清空原值并通知 Vue，防止 ocs_bridge_daemon 的 keyboard.type 追加写入造成重复拼接
    try {
      const proto = el.tagName === 'TEXTAREA' ? W.HTMLTextAreaElement.prototype : W.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, '');
    } catch (e) { el.value = ''; }
    try {
      el.dispatchEvent(new W.InputEvent('input', { bubbles: true, cancelable: true, inputType: 'deleteContentBackward', data: null }));
    } catch (e) {
      try { el.dispatchEvent(new W.Event('input', { bubbles: true })); } catch (e2) {}
    }
    try {
      const vue = (el.parentElement && el.parentElement.__vue__) || el.__vue__;
      if (vue && typeof vue.$emit === 'function') vue.$emit('input', '');
    } catch (e) {}
    await cdpClick(el);
    try { el.focus(); } catch (e) {}
    await sleep(60);
    let typed = false;
    try {
      const r = await fetch(location.origin + '/ocs-script-actions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ property: 'keyboard.type', args: [v] })
      });
      if (r && r.ok) typed = true;
    } catch (e) {}
    if (!typed || (el.value || '').trim() !== v.trim()) {
      fillInput(el, v);
    } else {
      try {
        const vue = (el.parentElement && el.parentElement.__vue__) || el.__vue__;
        if (vue && typeof vue.$emit === 'function') {
          vue.$emit('input', v);
          vue.$emit('change', v);
        }
      } catch (e) {}
      try { el.dispatchEvent(new W.Event('blur', { bubbles: true })); } catch (e) {}
      try { el.blur(); } catch (e) {}
    }
    await sleep(100);
    return true;
  }

  async function switchExamCard(k) {
    const node = $$('.font-sec-style-node').find(e => parseInt((e.innerText || '').trim(), 10) === k);
    if (!node) return false;
    try { (node.parentElement || node).click(); } catch (e) { fire(node.parentElement || node); }
    for (let i = 0; i < 15; i++) {
      await sleep(100);
      const cur = parseInt((($('.letterSortNum') || {}).innerText || '').trim(), 10);
      if (cur === k) { await sleep(150); return true; }
    }
    return false;
  }

  function parseExamQ() {
    const numTxt = (($('.letterSortNum') || {}).innerText || '').trim();
    const stemEl = $('.centent-pre');
    let stem = '';
    if (stemEl) {
      const cl = stemEl.cloneNode(true);
      cl.querySelectorAll('.zma-ph').forEach(x => x.remove());
      stem = fmt(cl.innerText || cl.textContent || '');
    }
    const stemImgs = extractImgUrls(stemEl);
    const fillEls = $$('.fillAnswer input, .fillAnswer textarea, input.el-input__inner, textarea')
      .filter(e => e.type !== 'file' && !e.disabled && e.offsetParent !== null);
    const labels = $$('.checkbox-view label.el-checkbox');
    const lis = $$('ul.radio-view li.clearfix');
    const optTexts = [];
    const optImgs = [];
    const optFullLines = [];
    const optPlainLines = [];
    const pickedIdxs = [];
    if (labels.length) {
      labels.forEach((l, i) => {
        const pre = l.querySelector('.preStyle');
        const t = fmt(text(pre || l));
        const imgs = extractImgUrls(l);
        imgs.forEach(u => optImgs.push(u));
        optTexts.push(t);
        const labeled = /^[A-H][.、\s]/.test(t) ? t : ('ABCDEFGH'[i] + '.' + (t ? '\n' + t : ''));
        optFullLines.push([labeled, ...imgs].filter(Boolean).join('\n'));
        optPlainLines.push([t, ...imgs].filter(Boolean).join('\n'));
        const inp = l.querySelector('input');
        if (inp && inp.checked) pickedIdxs.push(i);
      });
    } else if (lis.length) {
      lis.forEach((l, i) => {
        const s = l.querySelector('.stem');
        const t = fmt(text(s || l));
        const imgs = extractImgUrls(l);
        imgs.forEach(u => optImgs.push(u));
        optTexts.push(t);
        const labeled = /^[A-H][.、\s]/.test(t) ? t : ('ABCDEFGH'[i] + '.' + (t ? '\n' + t : ''));
        optFullLines.push([labeled, ...imgs].filter(Boolean).join('\n'));
        optPlainLines.push([t, ...imgs].filter(Boolean).join('\n'));
        const ic = (l.querySelector('i.iconfont') || {}).className || '';
        if (/checked|active|selected/i.test(ic) || l.querySelector('.checkedIcon')) pickedIdxs.push(i);
      });
    }
    let qtype = 'single';
    if (/填空/.test(numTxt) || fillEls.length > 0) qtype = 'completion';
    else if (labels.length > 0 || /多选/.test(numTxt)) qtype = 'multiple';
    else if (/判断/.test(numTxt)) qtype = 'judgement';
    const images = Array.from(new Set([...stemImgs, ...optImgs]));
    const title = [stem, ...stemImgs].filter(Boolean).join(' ').trim();
    return {
      numTxt, qtype, stem, title,
      optionsText: optFullLines.join('\n'),
      optionsPlain: optPlainLines.join('\n'),
      images, fillEls, labels, lis, optTexts, pickedIdxs,
      fillVals: fillEls.map(e => (e.value || '').trim())
    };
  }

  async function _queryLocalOnce(title, options, qtype, images) {
    const ctl = new AbortController();
    const tm = setTimeout(() => { try { ctl.abort(); } catch (e) {} }, 5000);
    try {
      const r = await fetch(`${ASK_BASE}/query`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ engine: 'local', title, options, type: qtype, images }),
        signal: ctl.signal
      });
      const d = await r.json();
      return ((d && d.data && d.data.answer) || '').trim();
    } catch (e) {
      return '';
    } finally {
      clearTimeout(tm);
    }
  }

  async function queryLocalBank(q) {
    const title = q.title || q.stem || '';
    let ans = await _queryLocalOnce(title, q.optionsText || '', q.qtype, q.images);
    if (!ans && q.optionsPlain && q.optionsPlain !== q.optionsText) {
      ans = await _queryLocalOnce(title, q.optionsPlain, q.qtype, q.images);
    }
    return ans;
  }

  async function applyBankAnswer(q, ans, forceCdpFill = false) {
    if (!ans) return false;
    let changed = false;
    if (q.fillEls.length > 0) {
      const parts = q.fillEls.length > 1
        ? String(ans).split(/\s*[#|｜;；]\s*/).filter(Boolean)
        : [String(ans).trim()];
      for (let idx = 0; idx < q.fillEls.length; idx++) {
        const el = q.fillEls[idx];
        const val = (parts[idx] !== undefined ? parts[idx] : parts[0]) || '1';
        if (forceCdpFill || (el.value || '').trim() !== val.trim()) {
          if (forceCdpFill) await cdpTypeInput(el, val);
          else fillInput(el, val);
          changed = true;
        }
      }
      return changed;
    }
    if (q.labels.length > 0) {
      const want = new Set();
      for (const ch of String(ans).toUpperCase()) {
        const idx = 'ABCDEFGH'.indexOf(ch);
        if (idx >= 0 && idx < q.labels.length) want.add(idx);
      }
      if (!want.size) return false;
      for (let i = 0; i < q.labels.length; i++) {
        const l = q.labels[i];
        const inp = l.querySelector('input');
        const isChk = !!(inp && inp.checked);
        if (isChk !== want.has(i)) {
          await cdpClick(l.querySelector('.el-checkbox__inner') || l);
          changed = true;
          await sleep(120);
        }
      }
      return changed;
    }
    if (q.lis.length > 0) {
      const a = String(ans).trim();
      let idx = -1;
      if (/^(对|正确|TRUE|T|√|是)$/i.test(a)) {
        idx = q.optTexts.findIndex(t => /^(?:[A-Z][.、\s]*)?(对|正确|T|TRUE|√)/i.test(t));
        if (idx < 0) idx = 0;
      } else if (/^(错|错误|FALSE|F|×|否)$/i.test(a)) {
        idx = q.optTexts.findIndex(t => /^(?:[A-Z][.、\s]*)?(错|错误|F|FALSE|×)/i.test(t));
        if (idx < 0) idx = q.lis.length > 1 ? 1 : 0;
      } else {
        for (const ch of a.toUpperCase()) {
          const i = 'ABCDEFGH'.indexOf(ch);
          if (i >= 0 && i < q.lis.length) { idx = i; break; }
        }
      }
      if (idx >= 0 && idx < q.lis.length && (q.pickedIdxs.length !== 1 || q.pickedIdxs[0] !== idx)) {
        // 纯图判断/单选：合成事件对部分题型不切换选中态，统一走 CDP 可信点击（经 /ocs-script-actions）
        await cdpClick(q.lis[idx].querySelector('i.iconfont') || q.lis[idx]);
        await sleep(120);
        changed = true;
      }
      return changed;
    }
    return false;
  }

  async function applyBlindPlaceholder(q, forceCdpFill = false) {
    if (q.fillEls.length > 0) {
      let acted = false;
      for (const el of q.fillEls) {
        const cur = (el.value || '').trim();
        if (!cur) {
          if (forceCdpFill) await cdpTypeInput(el, '1');
          else fillInput(el, '1');
          acted = true;
        } else if (forceCdpFill) {
          await cdpTypeInput(el, cur);
          acted = true;
        }
      }
      return acted;
    }
    if (q.labels.length > 0) return await cdpClick(q.labels[0].querySelector('.el-checkbox__inner') || q.labels[0]);
    if (q.lis.length > 0) return fire(q.lis[0].querySelector('i.iconfont') || q.lis[0]);
    const fb = $('.el-radio, .el-checkbox');
    return fb ? fire(fb) : false;
  }

  async function verifyAndFixExam() {
    if (examVerifying || examVerified) return;
    examVerifying = true;
    let n = 0, hit = 0, fixed = 0, blind = 0;
    try {
      const nodes = $$('.font-sec-style-node');
      n = nodes.length;
      for (let k = 1; k <= n; k++) {
        if (kind() !== 'exam') return;
        await switchExamCard(k);
        const q = parseExamQ();
        const ans = await queryLocalBank(q);
        const curCard = $$('.font-sec-style-node').find(e => parseInt((e.innerText || '').trim(), 10) === k);
        const isNoAns = curCard && /no-answer/.test(((curCard.parentElement || curCard).className) || '');
        if (ans) {
          hit++;
          if (await applyBankAnswer(q, ans)) fixed++;
        } else if (isNoAns && q.pickedIdxs.length === 0 && q.fillVals.every(v => !v)) {
          if (await applyBlindPlaceholder(q)) blind++;
        }
        await sleep(180);
      }
      if (n > 1 && kind() === 'exam') {
        const curNum = parseInt((($('.letterSortNum') || {}).innerText || '').trim(), 10);
        await switchExamCard(curNum === 1 ? 2 : 1);
        await sleep(400);
      }
      // 复查未变蓝题卡（如填空失焦未提交成功），再补点/切题一次
      if (kind() === 'exam') {
        const leftNodes = $$('.font-sec-style-node').filter(e => /no-answer/.test(((e.parentElement || e).className) || ''));
        for (const le of leftNodes) {
          const k = parseInt((le.innerText || '').trim(), 10);
          if (!k || kind() !== 'exam') continue;
          await switchExamCard(k);
          const q = parseExamQ();
          const ans = await queryLocalBank(q);
          if (ans) { if (await applyBankAnswer(q, ans, true)) fixed++; }
          else if (q.fillEls.length > 0 || (q.pickedIdxs.length === 0 && q.fillVals.every(v => !v))) {
            if (await applyBlindPlaceholder(q, true)) blind++;
          }
          await sleep(180);
        }
        if (leftNodes.length && n > 1 && kind() === 'exam') {
          const curNum = parseInt((($('.letterSortNum') || {}).innerText || '').trim(), 10);
          await switchExamCard(curNum === 1 ? 2 : 1);
          await sleep(400);
        }
      }
      note(`交卷前校对完成：共 ${n} 题，命中库 ${hit}，纠偏 ${fixed}，盲选 ${blind}`);
      await saveState();
    } catch (e) {
      note('校对异常 ' + (e && e.message));
    } finally {
      examVerified = true;
      examVerifying = false;
      lastChange = Date.now();
    }
  }

  async function examTick() {
    if (!st.cur) return;
    if (examVerifying) return;
    if (st.cur.phase !== 'exam') { st.cur.phase = 'exam'; await saveState(); }
    if (!st.cur.examAt) { st.cur.examAt = Date.now(); await saveState(); }
    const now = Date.now();
    ensurePlaceholders();
    const s = cardState();
    if (s.n === 0) {
      // 还没渲染出来
      if (now - pageAt > 30000 && now - (st.cur.examAt || now) > 25000) {
        note('答题页 30s 没出现题目，回课程页');
        st.cur = null;
        await saveState();
        location.href = getKsUrl();
      }
      return;
    }
    const sig = s.n + '|' + s.unanswered.join(',') + '|' + s.prog + '|' + s.picked + '|' + s.fills;
    if (sig !== lastSig) { lastSig = sig; lastChange = now; }
    // 答完一轮后自动点最后一个答题卡框，让平台把最后一题记入作答
    try {
      const nodesAll = $$('.font-sec-style-node');
      if (nodesAll.length) {
        const anyNo = nodesAll.some(e => /no-answer/.test(((e.parentElement || e).className) || ''));
        const allDoneNow = !anyNo && (s.prog >= 99 || s.prog === -1);
        const sigCard = s.n + '|' + s.picked + '|' + s.fills + '|' + s.prog;
        if (allDoneNow && sigCard !== lastCardSig && now - lastCardClickAt > 3000) {
          lastCardSig = sigCard; lastCardClickAt = now;
          const lastEl = nodesAll[nodesAll.length - 1];
          const pEl = lastEl.parentElement || lastEl;
          try { lastEl.scrollIntoView({ block: 'nearest' }); } catch (e) {}
          ['pointerover', 'pointerenter', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(t => {
            try { pEl.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true, view: window })); } catch (e) {}
          });
          note('全题已答，点最后一个答题卡框');
        }
      }
    } catch (e) {}
    closeSubmitDialog();
    // OCS 引擎没启动（0 道已答、长时间无变化）时刷新一次页面再试
    if (!stallReloaded && s.prog === 0 && s.picked === 0 && s.fills === 0 && now - (st.cur.examAt || now) > 50000) {
      stallReloaded = true;
      const n = (st.cur.examReloads || 0);
      if (n < 2) {
        st.cur.examReloads = n + 1;
        await saveState();
        note('答题页 50s 无任何作答，刷新重试 OCS（第 ' + (n + 1) + ' 次）');
        location.reload();
        return;
      }
    }
    // 填空题：输入后必须切题才会记账；OCS 停在最后一题时不会自己切，这里补一刀
    try {
      const numTxt = (($('.letterSortNum') || {}).innerText || '').trim();
      const curNum = parseInt(numTxt, 10);
      if (curNum && now - lastChange > 2500 && now - nudgeAt > 2500 && nudgeCount < 6) {
        const fillIns = $$('.fillAnswer input, .fillAnswer textarea, input.el-input__inner, textarea').filter(e => e.type !== 'file' && e.value);
        const curCardNode = $$('.font-sec-style-node').find(e => parseInt((e.innerText || '').trim(), 10) === curNum);
        const curUnanswered = curCardNode && /no-answer/.test(((curCardNode.parentElement || curCardNode).className) || '');
        if (fillIns.length && curUnanswered) {
          const other = $$('.font-sec-style-node').find(e => parseInt((e.innerText || '').trim(), 10) !== curNum);
          if (other) {
            nudgeAt = now; nudgeCount++;
            try { (other.parentElement || other).click(); } catch (e) {}
            note('填空已填，切题记账');
          }
        }

      }
    } catch (e) {}
    // 选择题已点选但答题卡没变蓝：必须等 >8s 无变化确认 OCS 已停下，绝不与 OCS 自身的「下一题」抢点导致跳题漏答
    try {
      if (now - lastChange > 8000 && now - cardNudgeAt > 8000) {
        const pickedNow = $$('i.iconfont.checkedIcon, .el-checkbox__input.is-checked, .el-radio__input.is-checked, input:checked').length;
        const fillsNow = $$('.fillAnswer input, .fillAnswer textarea, input.el-input__inner, textarea').filter(e => e.type !== 'file' && e.value).length;
        const curNum2 = parseInt((($('.letterSortNum') || {}).innerText || '').trim(), 10);
        const nodes2 = $$('.font-sec-style-node');
        const curIdx2 = nodes2.findIndex(e => parseInt((e.innerText || '').trim(), 10) === curNum2);
        const curCard2 = nodes2[curIdx2];
        const curUnanswered2 = curCard2 && /no-answer/.test(((curCard2.parentElement || curCard2).className) || '');
        const nextBtn = curIdx2 >= 0 && curIdx2 < nodes2.length - 1 ? $('.next-topic.next-t') : null;
        if (pickedNow && !fillsNow && curUnanswered2) {
          if (nextBtn) {
            cardNudgeAt = now;
            fire(nextBtn);
            note('选项已点选且停滞>8s未变蓝，点下一题存档');
          } else if (nodes2.length > 1) {
            const other2 = nodes2.find((e, idx) => idx !== curIdx2);
            if (other2) {
              cardNudgeAt = now;
              try { (other2.parentElement || other2).click(); } catch (e) { fire(other2.parentElement || other2); }
              note('末题已点选且停滞>8s未变蓝，切题存档');
            }
          }
        }
      }
    } catch (e) {}
    // 交卷前（全题已答满 800ms，或停滞 >=12s）先逐题核对 5100 本地库并纠偏/补盲选，避免 OCS 本地旧缓存误答或填空未提交
    const preAllDone = s.unanswered.length === 0 && (s.prog >= 99 || s.prog === -1);
    if (preAllDone) {
      if (!allDoneSince) allDoneSince = now;
    } else {
      allDoneSince = 0;
    }
    if (!examVerified && ((preAllDone && now - allDoneSince >= 800) || now - lastChange >= 12000)) {
      await verifyAndFixExam();
      return;
    }
    // 单题停滞 >12s 且当前题卡仍为 no-answer、页面无已选项/无已填值时，自动盲选占位并推进（校对后兜底）
    try {
      if (examVerified && now - lastChange > 12000 && now - blindPickAt > 12000) {
        const curNum3 = parseInt((($('.letterSortNum') || {}).innerText || '').trim(), 10);
        const nodes3 = $$('.font-sec-style-node');
        const curIdx3 = nodes3.findIndex(e => parseInt((e.innerText || '').trim(), 10) === curNum3);
        const curCard3 = nodes3[curIdx3];
        const curUnanswered3 = curCard3 && /no-answer/.test(((curCard3.parentElement || curCard3).className) || '');
        const picked3 = $$('i.iconfont.checkedIcon, .el-checkbox__input.is-checked, .el-radio__input.is-checked, input:checked').length;
        const fillAll3 = $$('.fillAnswer input, .fillAnswer textarea, input.el-input__inner, textarea')
          .filter(e => e.type !== 'file' && !e.disabled && e.offsetParent !== null);
        const fills3 = fillAll3.filter(e => e.value).length;
        if (curUnanswered3 && picked3 === 0 && fills3 === 0) {
          let acted = false;
          if (fillAll3.length) {
            fillAll3.forEach(el => fillInput(el, '1'));
            acted = true;
          } else {
            const cb = $('.checkbox-view label.el-checkbox');
            const rd = $('ul.radio-view li.clearfix');
            const fb = $('.el-radio, .el-checkbox');
            if (cb) { acted = fire(cb.querySelector('input') || cb); }
            else if (rd) { acted = fire(rd.querySelector('i.iconfont') || rd); }
            else if (fb) { acted = fire(fb); }
          }
          if (acted) {
            blindPickAt = now;
            lastChange = now;
            note(`单题停滞>12s无作答，盲选占位并推进 #${curNum3 || '?'}`);
            await saveState();
            setTimeout(() => {
              try {
                const nBtn = curIdx3 >= 0 && curIdx3 < nodes3.length - 1 ? $('.next-topic.next-t') : null;
                if (nBtn) { fire(nBtn); }
                else if (nodes3.length > 1) {
                  const other3 = nodes3.find((e, idx) => idx !== curIdx3);
                  if (other3) {
                    try { (other3.parentElement || other3).click(); } catch (e) { fire(other3.parentElement || other3); }
                  }
                }
              } catch (e) {}
            }, 350);
            return;
          }
        } else if (!curUnanswered3 && s.unanswered.length > 0) {
          const firstUn3 = nodes3.find(e => /no-answer/.test(((e.parentElement || e).className) || ''));
          if (firstUn3) {
            blindPickAt = now - 9000;
            lastChange = now - 9000;
            try { (firstUn3.parentElement || firstUn3).click(); } catch (e) { fire(firstUn3.parentElement || firstUn3); }
            note(`停滞>12s切至未答题 #${(firstUn3.innerText || '').trim()} 准备盲选`);
            await saveState();
            return;
          }
        }
      }
    } catch (e) {}
    if (abandonAt && now > abandonAt) {
      abandonAt = 0;
      note('题没答完且交卷被拒，放弃本轮回课程页');
      location.href = getKsUrl();
      return;
    }
    const allDone = s.unanswered.length === 0 && (s.prog >= 99 || s.prog === -1);
    if (allDone) {
      if (!allDoneSince) allDoneSince = now;
      if (now - allDoneSince < 800) return;
    } else {
      allDoneSince = 0;
    }
    const noChange = now - lastChange;
    const elapsed = now - (st.cur.examAt || now);
    // 答题中途 OCS 停滞（必须 >22s 无变化，避免在千问搜题 5~18s 期间抢切题导致题答错乱）
    if (!allDone && s.unanswered.length > 0) {
      if (noChange >= 22000 && now - stallJumpAt > 12000 && stallJumpCount < 1) {
        const firstUn = $$('.font-sec-style-node').find(e => /no-answer/.test(((e.parentElement || e).className) || ''));
        if (firstUn) {
          stallJumpAt = now; stallJumpCount++;
          try { (firstUn.parentElement || firstUn).click(); } catch (e) { fire(firstUn.parentElement || firstUn); }
          note(`答题中途停滞 ${Math.round(noChange / 1000)}s，跳至未答题 #${(firstUn.innerText || '').trim()}`);
          return;
        }
      }
      if (!stallReloaded && noChange >= 38000 && (st.cur.examReloads || 0) < 1) {
        stallReloaded = true;
        st.cur.examReloads = (st.cur.examReloads || 0) + 1;
        await saveState();
        note(`答题中途停滞 ${Math.round(noChange / 1000)}s（剩 ${s.unanswered.length} 题未答），刷新唤醒 OCS（第 ${st.cur.examReloads} 次）`);
        location.reload();
        return;
      }
    }
    if (!allDone && noChange < (examVerified ? 6000 : 50000) && elapsed < 110000) {
      return;
    }
    if (now - lastSubmitAt < 1800) return;
    lastSubmitAt = now; submitTries++;
    const btn = $('span.reviewDone') || leafByText(/^提交作业$/);
    if (!btn) { if (submitTries <= 3) note('找不到交卷按钮，重试'); return; }
    if (submitTries === 1) note(allDone ? '全题已答，交卷' : `部分未答(${s.unanswered.join(',')})且长时间无进展，交卷`);
    if (submitTries % 2 === 1) fire(btn);
    else { try { btn.click(); } catch (e) { fire(btn); } }
    if (submitTries > 8) {
      note('交卷连续多次无响应，回课程页');
      location.href = getKsUrl();
      return;
    }
    if (!allDone && !abandonAt) abandonAt = now + 8000;
  }

  // ---------- 得分页 ----------
  async function pointTick() {
    if (!st.cur) return;
    const now = Date.now();
    const body = document.body.innerText || '';
    // 得分页上「掌握度+百分比」可能出现多次（动画数字/历史记录），旧写法取第一个匹配，
    // 结果是 0%（动画中间帧）被写进 state，日志出现「全对封顶 X → 0%」。
    // 现在取最后一个匹配、忽略 0，并且只认可合理区间的值。
    const allM = Array.from(body.matchAll(/(\d+)%\s*\n?\s*掌握度/g)).map(x => parseInt(x[1], 10));
    let mval = -1;
    for (let i = allM.length - 1; i >= 0; i--) { if (allM[i] > 0 && allM[i] <= 100) { mval = allM[i]; break; } }
    if (mval < 0) {
      const mb = body.match(/掌握度\s*\n?\s*(\d+)%/);
      if (mb && +mb[1] > 0) mval = +mb[1];
    }
    if (mval > 0 && st.cur.score == null) {
      st.cur.score = mval;
      await saveState();
    }
    if (now - lastAction < 700) return;
    const leaf = leafByText(/^查看作答记录与解析$/);
    if (leaf) {
      lastAction = now;
      st.cur.phase = 'preview';
      await saveState();
      try { leaf.click(); } catch (e) { fire(leaf); }
      return;
    }
    if (now - pageAt > 12000) {
      note('得分页找不到解析入口，回课程页');
      st.cur.phase = 'done';
      await saveState();
      location.href = getKsUrl();
    }
  }

  // ---------- 解析页：收集官方答案，回写 5100 题库 ----------
  function normKey(s) {
    return String(s || '')
      .replace(/[（(]\s*图片题\s*[）)]|\[图片题\]/g, '')
      .toLowerCase()
      .replace(/\s+/g, '')
      .replace(/[\u00a0]/g, '')
      .replace(/[()（）【】\[\]{}<>《》.,。、;；:：'"“”‘’!?！？\-_—~～]/g, '');
  }
  function bigrams(s) {
    const m = new Map();
    for (let i = 0; i < s.length - 1; i++) {
      const g = s.slice(i, i + 2);
      m.set(g, (m.get(g) || 0) + 1);
    }
    return m;
  }
  function sim(a, b) {
    if (!a || !b) return a === b ? 1 : 0;
    if (a === b) return 1;
    const A = bigrams(a), B = bigrams(b);
    let inter = 0;
    for (const [g, n] of A) inter += Math.min(n, B.get(g) || 0);
    return (2 * inter) / Math.max(1, (a.length - 1) + (b.length - 1));
  }
  function normRight(raw, typeTxt) {
    let s = String(raw || '').replace(/\s+/g, '');
    if (!s) return '';
    if (typeTxt.indexOf('填空') >= 0) return String(raw || '').trim();
    if (/^(对|正确|TRUE|T|√|是)$/i.test(s)) return '对';
    if (/^(错|错误|FALSE|F|×|否)$/i.test(s)) return '错';
    const letters = [];
    for (const ch of s.toUpperCase()) {
      if ('ABCDEFGH'.indexOf(ch) >= 0 && letters.indexOf(ch) < 0) letters.push(ch);
    }
    if (letters.length) {
      if (typeTxt.indexOf('多选') >= 0 || letters.length > 1) return letters.join('#');
      return letters[0];
    }
    if (/^对|^正确/.test(s)) return '对';
    if (/^错|^错误/.test(s)) return '错';
    return s.replace(/[、,，;；]/g, '#');
  }
  function extractImgUrls(el) {
    if (!el) return [];
    const seen = new Set();
    const out = [];
    for (const im of $$('img', el)) {
      const src = (im.getAttribute('src') || im.src || '').trim();
      if (!/^https?:\/\//i.test(src)) continue;
      if (seen.has(src)) continue;
      seen.add(src);
      out.push(src);
    }
    return out;
  }
  function urlsIn(s) {
    return (String(s || '').match(/https?:\/\/[^\s"'<>）)]+?\.(?:png|jpg|jpeg|gif|bmp|webp)/gi) || [])
      .map(u => u.toLowerCase());
  }
  function getReviewItems() {
    return $$('.question-item').filter(el => {
      const p = el.parentElement && el.parentElement.closest('.question-item');
      return !p;
    });
  }
  function extractFillAnswer(blk) {
    const titleEl = $('.answer-title', blk);
    if (!titleEl) return '';
    const blankCount = $$('.answer-item', blk).length;
    const childVals = Array.from(titleEl.children)
      .map(ch => fmt(text(ch)))
      .filter(s => s && !/^(?:参考答案|正确答案)\s*[:：]?$/.test(s));
    let parts = [];
    if (childVals.length > 1) {
      parts = childVals;
    } else {
      const raw = (childVals.length === 1 && blankCount <= 1)
        ? childVals[0]
        : fmt(titleEl.innerText || titleEl.textContent || '').replace(/^.*?(?:参考答案|正确答案)\s*[:：]\s*/, '').trim();
      if (!raw) return '';
      if (/(?:^|\s)(?:[(（]\d+[)）]|第\s*\d+\s*空|空\s*\d+)\s*[:：]?\s*/.test(raw)) {
        parts = raw
          .split(/(?:^|\s)(?:[(（]\d+[)）]|第\s*\d+\s*空|空\s*\d+)\s*[:：]?\s*/)
          .map(x => x.trim())
          .filter(Boolean);
      } else if (blankCount > 1) {
        const bySep = raw.split(/\s*(?:\n|[;；|｜])\s*/).map(x => x.trim()).filter(Boolean);
        if (bySep.length === blankCount) {
          parts = bySep;
        } else {
          const byComma = raw.split(/\s*[,，、]\s*/).map(x => x.trim()).filter(Boolean);
          parts = byComma.length === blankCount ? byComma : [raw];
        }
      } else {
        parts = [raw];
      }
    }
    return parts
      .map(p => p.replace(/^(?:参考答案|正确答案|第\s*\d+\s*空|空\s*\d+|[(（]\d+[)）])\s*[:：]?\s*/, '').trim())
      .filter(Boolean)
      .join('#');
  }
  function parseReview(items) {
    return items.map(blk => {
      const typeTxt = text($('.quest-type', blk));
      let stemEl = $('.quest-title .option-name', blk);
      let stem = '';
      if (stemEl) {
        stem = fmt(text(stemEl));
      } else if ($('.quest-title', blk)) {
        const cl = $('.quest-title', blk).cloneNode(true);
        cl.querySelectorAll('.option-index').forEach(x => x.remove());
        stem = fmt(cl.innerText || cl.textContent || '');
        stemEl = $('.quest-title', blk);
      }
      const stemImgs = extractImgUrls($('.quest-title', blk) || stemEl);
      const stemFull = [stem, ...stemImgs].filter(Boolean).join(' ').trim();
      const isFill = /填空/.test(typeTxt) || !!$('.answer-item', blk);
      const labels = isFill ? [] : $$('.el-radio-group label.el-radio, .el-checkbox-group label.el-checkbox', blk);
      const options = labels.map(l => fmt(text(l))).filter(Boolean);
      const optImgSet = new Set();
      const optionsFull = labels.map(l => {
        const imgs = extractImgUrls(l);
        imgs.forEach(u => optImgSet.add(u));
        return [fmt(text(l)), ...imgs].filter(Boolean).join('\n');
      }).filter(Boolean);
      const optImgs = Array.from(optImgSet);
      const rawAns = isFill
        ? extractFillAnswer(blk)
        : (($('.answer-title', blk) || {}).innerText || '').replace(/^.*?参考答案[:：]\s*/, '').trim();
      const resEl = $('.question-result', blk);
      const resultTxt = (resEl && resEl.innerText) || '';
      const wrong = !!(resEl && resEl.classList && resEl.classList.contains('error')) || /回答错误|答错/.test(resultTxt);
      return {
        typeTxt, isFill, stem, stemImgs, stemFull, options, optImgs, optionsFull,
        right: normRight(rawAns, typeTxt || (isFill ? '填空' : '')),
        wrong,
        resultTxt: resultTxt.replace(/\s+/g, ' ').trim()
      };
    });
  }
  async function postJson(url, body) {
    try {
      const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      return await r.json();
    } catch (e) { return null; }
  }
  async function harvest() {
    const items = getReviewItems();
    if (!items.length) return { n: 0, wrong: 0, saved: 0, allCorrect: false };
    const COURSE = getCourseName();
    const qs = parseReview(items);
    const wrongs = qs.filter(q => q.wrong);
    let recent = [];
    try {
      // 取近 15 分钟记录，避免中途刷新续答后漏匹配前半场题目
      const since = Math.floor((Date.now() - 900000) / 1000);
      const r = await fetch(`${ASK_BASE}/recent?since=${since}`);
      const j = await r.json();
      recent = (j && j.data) || [];
    } catch (e) { note('取 recent 失败 ' + (e && e.message)); }
    function matchQuery(q) {
      const qk = normKey(q.stem);
      const qopt = normKey(q.options.join('\n'));
      const qStemUrls = (q.stemImgs || []).map(u => u.toLowerCase());
      const qOptUrls = (q.optImgs || []).map(u => u.toLowerCase());
      // 0) 图片 URL 精确匹配：题干或选项有相同图片 URL，且纯文本部分相容（防不同题共用公式小图误配）
      const stripUrls = s => String(s || '').replace(/https?:\/\/[^\s"'<>）)]+?\.(?:png|jpg|jpeg|gif|bmp|webp)/gi, '');
      if (qStemUrls.length && recent.length) {
        const imgCands = recent.filter(r => {
          const ru = urlsIn(r.title);
          if (!ru.some(u => qStemUrls.includes(u))) return false;
          const rkPlain = normKey(stripUrls(r.title));
          if (!qk && !rkPlain) return true;
          if (!qk || !rkPlain) return false;
          return rkPlain === qk || sim(rkPlain, qk) >= 0.7;
        });
        if (imgCands.length === 1) return imgCands[0];
        if (imgCands.length > 1) {
          imgCands.sort((a, b) => sim(normKey(b.options), qopt) - sim(normKey(a.options), qopt));
          return imgCands[0];
        }
      }
      if (!qk && qOptUrls.length >= 2 && recent.length) {
        const optImgHit = recent.find(r => {
          if (normKey(stripUrls(r.title))) return false;
          const ru = urlsIn(r.options);
          return ru.filter(u => qOptUrls.includes(u)).length >= 2;
        });
        if (optImgHit) return optImgHit;
      }
      let cands = recent.filter(r => normKey(r.title) === qk);
      if (cands.length > 1) {
        cands.sort((a, b) => sim(normKey(b.options), qopt) - sim(normKey(a.options), qopt));
      }
      let hit = cands[0] || null;
      if (hit && cands.length > 1 && sim(normKey(hit.options), qopt) < 0.5) hit = null;
      // 模糊兜底：题干在考试页多了第二行公式/图片URL时，按题干相似度或选项高度一致匹配
      if (!hit && recent.length) {
        let best = null, bestSc = 0;
        for (const r of recent) {
          const rk = normKey(r.title);
          const ropt = normKey(r.options);
          const ts = (qk && rk) ? ((rk.includes(qk) || qk.includes(rk)) && Math.min(qk.length, rk.length) >= 8 ? 0.9 : sim(rk, qk)) : 0;
          const os = (qopt && ropt) ? sim(ropt, qopt) : 0;
          if (qk && ts >= 0.72 && (!qopt || os >= 0.45)) {
            const sc = ts * 0.7 + os * 0.3;
            if (sc > bestSc) { bestSc = sc; best = r; }
          } else if (!qk && os >= 0.8 && qopt.length >= 4) {
            if (os > bestSc) { bestSc = os; best = r; }
          }
        }
        if (best) hit = best;
      }
      if (!hit && !qk && recent.length) {
        const empty = recent.filter(r => !normKey(r.title));
        if (empty.length) {
          empty.sort((a, b) => sim(normKey(b.options), qopt) - sim(normKey(a.options), qopt));
          hit = empty[0];
        }
      }
      return hit;
    }
    // 1) 所有题（对的和错的）都记入课程题库：官方答案来自解析页，命中 /recent 原文时双写防跨页格式漂移
    const bankItems = [];
    const hits = new Map();
    for (const q of qs) {
      if (!q.right) continue;
      const hit = matchQuery(q);
      hits.set(q, hit);
      const reviewTitle = q.stemFull || q.stem;
      const reviewOpts = (q.optionsFull && q.optionsFull.length ? q.optionsFull : q.options).join('\n');
      if (hit) {
        const hitTitle = hit.title || reviewTitle;
        const hitOpts = hit.options || reviewOpts;
        bankItems.push({ title: hitTitle, options: hitOpts, answer: q.right });
        if ((reviewTitle || reviewOpts) &&
            (normKey(hitTitle) !== normKey(reviewTitle) || normKey(hitOpts) !== normKey(reviewOpts))) {
          bankItems.push({ title: reviewTitle, options: reviewOpts, answer: q.right });
        }
      } else {
        bankItems.push({ title: reviewTitle, options: reviewOpts, answer: q.right });
      }
    }
    if (bankItems.length) {
      try { await postJson(`${ASK_BASE}/bank`, { course: COURSE, items: bankItems }); } catch (e) {}
    }
    // 2) 答错的题再写回缓存黑名单/正确缓存
    let ok = 0;
    for (const q of wrongs) {
      if (!q.right) { note(`答错题没有官方答案，跳过：${(q.stem || '[图片题]').slice(0, 24)}`); continue; }
      const hit = hits.get(q);
      const fbTitle = q.stemFull || q.stem;
      const fbOpts = (q.optionsFull && q.optionsFull.length ? q.optionsFull : q.options).join('\n');
      let res;
      if (hit) {
        res = await postJson(`${ASK_BASE}/mark`, {
          key: hit.key, wrong: hit.answer || '', right: q.right,
          title: hit.title || fbTitle, options: hit.options || fbOpts
        });
      } else {
        res = await postJson(`${ASK_BASE}/mark`, {
          title: fbTitle, options: fbOpts, right: q.right
        });
      }
      if (res && res.code === 0) {
        ok++;
        note(`错题收录：${(q.stem || '[图片题]').slice(0, 22)} → ${q.right}${hit ? '（已定位原 key）' : '（按当前文本 key）'}`);
      } else {
        note(`错题收录失败：${(q.stem || '[图片题]').slice(0, 22)}`);
      }
    }
    note(`解析页：共 ${qs.length} 题，答错 ${wrongs.length} 题，入库 ${bankItems.length} 条`);
    return { n: qs.length, wrong: wrongs.length, saved: ok, allCorrect: qs.length > 0 && wrongs.length === 0 };
  }
  async function previewTick() {
    if (!st.cur) return;
    if (Date.now() - lastAction < 1500) return;
    const items = getReviewItems();
    if (!items.length) {
      if (Date.now() - pageAt > 20000) {
        note('解析页 20s 没题目，回课程页');
        st.cur.phase = 'done';
        await saveState();
        location.href = getKsUrl();
      }
      return;
    }
    if (previewDone) return;
    previewDone = true;
    lastAction = Date.now();
    try {
      const hr = await harvest();
      if (hr) { st.cur.allCorrect = !!hr.allCorrect; st.cur.total = hr.n; }
      else note('解析页没有条目');
    } catch (e) { note('收录异常 ' + (e && e.message)); }
    st.cur.phase = 'done';
    await saveState();
    location.href = getKsUrl();
  }

  // ---------- 主循环（SPA 路由靠轮询 URL） ----------
  let busy = false;
  async function tick() {
    if (busy) return;
    const k = kind();
    if (k !== curKind) {
      curKind = k; pageAt = Date.now(); lastAction = 0; lastSig = ''; lastChange = Date.now();
      lastSubmitAt = 0; allDoneSince = 0; submitTries = 0; previewDone = false;
      navTries = 0; navAt = 0; abandonAt = 0; stallReloaded = false; nudgeAt = 0; nudgeCount = 0; cardNudgeAt = 0; blindPickAt = 0;
      stallJumpAt = 0; stallJumpCount = 0; examVerified = false; examVerifying = false;
    }
    if (k === 'other') return;
    busy = true;
    try {
      const prevCid = ctx && ctx.courseId;
      await syncContext();
      if (!st || (ctx && ctx.courseId && ((prevCid && ctx.courseId !== prevCid) || (st.courseId && st.courseId !== ctx.courseId)))) {
        st = await loadState();
      }
      if (k === 'course') await courseTick();
      else if (k === 'learn') await learnTick();
      else if (k === 'history') await historyTick();
      else if (k === 'exam') await examTick();
      else if (k === 'point') await pointTick();
      else if (k === 'preview') await previewTick();
    } catch (e) {
      log('ERR', e && e.stack || e);
    }
    busy = false;
  }
  setInterval(tick, 400);
  setInterval(() => { try { if (kind() === 'exam') ensurePlaceholders(); } catch (e) {} }, 250);
  tick();
})();
