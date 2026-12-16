// ==UserScript==
// @name         智慧树官方题库·自动收录与完结提醒
// @namespace    zhs-official-bank-collector
// @version      1.1.1
// @description  独立辅助插件：在智慧树任意课程解析页自动抓取官方参考答案（含图片URL）并整合到 5100 本地题库；与主脚本统一课程名，并在课程页实时显示收录规模与完结提醒。
// @match        https://ai-smart-course-student-pro.zhihuishu.com/*
// @run-at       document-idle
// ==/UserScript==
(function () {
  'use strict';

  const ASK_BASE = 'http://127.0.0.1:5100';
  const TARGET = 97;

  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
  const text = el => ((el && el.innerText) || '').trim();

  function fmt(s) {
    return String(s || '')
      .replace(/\u00a0/g, ' ')
      .replace(/[^\S\n]+/g, ' ')
      .replace(/ *\n */g, '\n')
      .replace(/\n{2,}/g, '\n')
      .trim();
  }

  function extractImgUrls(el) {
    if (!el) return [];
    const seen = new Set();
    const out = [];
    for (const im of $$('img', el)) {
      const src = (im.getAttribute('src') || im.src || '').trim();
      if (!/^https?:\/\//i.test(src) || seen.has(src)) continue;
      seen.add(src);
      out.push(src);
    }
    return out;
  }

  function normRight(raw, typeTxt) {
    const s = String(raw || '').replace(/\s+/g, '');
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

  function extractCourseId() {
    const u = location.href;
    const m1 = u.match(/\/knowledgeStudy\/(\d+)\/(\d+)/);
    if (m1) return m1[1];
    const m2 = u.match(/\/studentReviewTestOrExam\/\d+\/\d+\/\d+\/(\d+)/);
    if (m2) return m2[1];
    return '';
  }

  function detectCourseName() {
    const cid = extractCourseId();
    const ctxKey = 'zma2_ctx';
    let savedCtx = null;
    try { savedCtx = JSON.parse(localStorage.getItem(ctxKey) || 'null'); } catch (e) {}
    if (location.href.indexOf('/knowledgeStudy/') >= 0) {
      const sels = ['.course-name', '.course-title', '.courseName', '.top-course-name', '.header-title', 'h1'];
      for (const sel of sels) {
        for (const el of $$(sel)) {
          if (el.offsetParent === null) continue;
          const name = fmt(text(el));
          if (!name || name.length < 2 || name.length > 40) continue;
          if (/无法预览|下载|提示|确认|取消/.test(name)) continue;
          const full = (name.startsWith('智慧树') || name.includes('·智慧树')) ? name : ('智慧树 ' + name);
          try {
            const next = Object.assign({}, savedCtx || {}, { courseId: cid || (savedCtx && savedCtx.courseId) || '', courseName: full });
            localStorage.setItem(ctxKey, JSON.stringify(next));
          } catch (e) {}
          return full;
        }
      }
    }
    if (savedCtx && (!cid || !savedCtx.courseId || savedCtx.courseId === cid) && savedCtx.courseName) {
      return savedCtx.courseName;
    }
    return '智慧树课程';
  }

  function showPill(msg, isDone) {
    let el = $('#zhs-bank-pill');
    if (!el) {
      el = document.createElement('div');
      el.id = 'zhs-bank-pill';
      el.style.cssText =
        'position:fixed;left:16px;bottom:16px;z-index:999999;padding:8px 14px;border-radius:10px;' +
        'font-size:13px;line-height:1.4;font-family:-apple-system,BlinkMacSystemFont,sans-serif;' +
        'box-shadow:0 4px 16px rgba(0,0,0,0.18);pointer-events:auto;cursor:pointer;transition:all .2s;';
      el.title = '点击隐藏';
      el.onclick = () => { el.style.display = 'none'; };
      document.body.appendChild(el);
    }
    el.style.display = 'block';
    el.style.background = isDone ? '#15803d' : 'rgba(15,23,42,0.88)';
    el.style.color = '#fff';
    el.textContent = msg;
  }

  async function fetchJson(url, body) {
    try {
      const opt = body
        ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
        : { method: 'GET' };
      const r = await fetch(url, opt);
      return await r.json();
    } catch (e) {
      return null;
    }
  }

  let lastUrl = '';
  let harvestedUrl = '';
  let notifiedDone = false;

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

  async function runPreview() {
    if (harvestedUrl === location.href) return;
    const items = getReviewItems();
    if (!items.length) return;
    harvestedUrl = location.href;

    const course = detectCourseName();
    const bankItems = [];
    for (const blk of items) {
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
      const title = [stem, ...stemImgs].filter(Boolean).join(' ').trim();
      const isFill = /填空/.test(typeTxt) || !!$('.answer-item', blk);
      const labels = isFill ? [] : $$('.el-radio-group label.el-radio, .el-checkbox-group label.el-checkbox', blk);
      const opts = labels
        .map(l => [fmt(text(l)), ...extractImgUrls(l)].filter(Boolean).join('\n'))
        .filter(Boolean)
        .join('\n');
      const rawAns = isFill
        ? extractFillAnswer(blk)
        : (($('.answer-title', blk) || {}).innerText || '').replace(/^.*?参考答案[:：]\s*/, '').trim();
      const right = normRight(rawAns, typeTxt || (isFill ? '填空' : ''));
      if (!right || (!title && !opts)) continue;
      bankItems.push({ title, options: opts, answer: right });
    }
    if (!bankItems.length) return;
    const res = await fetchJson(`${ASK_BASE}/bank`, { course, items: bankItems });
    const stats = await fetchJson(`${ASK_BASE}/bank_stats`);
    const saved = (res && res.data && res.data.saved) || 0;
    const totalBank = (stats && stats.bank) || '?';
    showPill(`📚 官方题库 +${saved} 题 | 本地库累计 ${totalBank} 题`, false);
  }

  async function runCourse() {
    const cards = $$('.item-content').map(c => {
      const t = (c.innerText || '').replace(/\n/g, '~');
      const m = t.match(/~(\d+)%~掌握度/);
      return { mastery: m ? parseInt(m[1], 10) : -1 };
    });
    if (!cards.length) return;
    const have = cards.filter(c => c.mastery >= 0).length;
    const reached = cards.filter(c => c.mastery >= TARGET).length;
    const stats = await fetchJson(`${ASK_BASE}/bank_stats`);
    const totalBank = (stats && stats.bank) || '?';
    const st = await fetchJson(`${ASK_BASE}/course_status`);
    const doneAll = (have > 0 && reached >= have) || Boolean(st && st.data && st.data.done_all);

    if (doneAll) {
      showPill(`✅ 官方题库收集完成！达标 ${reached}/${have} | 本地库共 ${totalBank} 题（已定稿）`, true);
      if (!notifiedDone) {
        notifiedDone = true;
        if (have > 0 && reached >= have && !(st && st.data && st.data.done_all)) {
          await fetchJson(`${ASK_BASE}/course_status`, {
            course: detectCourseName(), course_id: extractCourseId(),
            total: cards.length, have, reached, todo: 0, done_all: true
          });
        }
      }
    } else {
      showPill(`📚 本地官方题库 ${totalBank} 题 | 掌握度达标 ${reached}/${have}`, false);
    }
  }

  let busy = false;
  async function tick() {
    if (busy) return;
    const u = location.href;
    if (u !== lastUrl) {
      lastUrl = u;
      notifiedDone = false;
    }
    busy = true;
    try {
      if (u.indexOf('/examPreview/') >= 0) await runPreview();
      else if (u.indexOf('/knowledgeStudy/') >= 0) await runCourse();
    } catch (e) {}
    busy = false;
  }

  setInterval(tick, 2500);
  tick();
})();
