#!/usr/bin/env node
/* 可乐阅读阅读器前端测试（1.0.15）：手写最小 DOM 桩 + 真实 reader.js。
 * 沙箱没有 jsdom，这里不用任何依赖：用 vm 跑真实 reader.js，桩只提供
 * 它真正用到的那点 DOM/fetch/pdfjs 接口。
 * 覆盖：
 *  A. 图片漫画滑动防误触（5 项）：竖滚不翻页、纯左滑翻恰好 1 页、
 *     滑块拖动松手不抢页、双指捏合不翻页、滑动后 300ms 内工具栏点击忽略
 *  B. 底部页码输入跳转：合法页码、越界夹取、非数字、回车与失焦、
 *     翻页后输入框同步、输入时不被后台更新抢走
 *  C. PDF 与 TXT 的页码输入跳转；EPUB 仍显示“已读 N%”，不出页码框
 *  F. 顶栏/底栏轻触显隐：默认隐藏、轻触切换两次、滑动翻页不动、
 *     点按钮/顶栏/底栏/滑块不切换、长按与多指不切换、触摸后合成
 *     的鼠标事件不重复切换、鼠标点按切换、EPUB 里轻触也切换
 * 用法：node tests/test_reader_dom.js
 */
'use strict';

const vm = require('vm');
const fs = require('fs');
const path = require('path');
const { TextEncoder, TextDecoder } = require('util');

const READER_SRC = fs.readFileSync(
  path.join(__dirname, '..', 'app', 'static', 'reader.js'), 'utf-8');

let PASS = 0, FAIL = 0;
function check(name, cond, extra) {
  if (cond) { PASS++; console.log('PASS ' + name); }
  else { FAIL++; console.log('FAIL ' + name + (extra ? ' — ' + extra : '')); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* ---------------- 最小 DOM 桩 ---------------- */
let ACTIVE_DOC = null; // 当前场景的 document（focus/blur 用它记 activeElement）

class El {
  constructor(tag) {
    this.tagName = (tag || 'div').toUpperCase();
    this.id = '';
    this.children = [];
    this.parentNode = null;
    this._class = new Set();
    this.classList = {
      add: (...c) => { c.forEach((x) => this._class.add(x)); },
      remove: (...c) => { c.forEach((x) => this._class.delete(x)); },
      toggle: (c, f) => {
        if (f === undefined) f = !this._class.has(c);
        if (f) this._class.add(c); else this._class.delete(c);
      },
      contains: (c) => this._class.has(c),
    };
    this.style = {};
    this.attributes = {};
    this._listeners = {};
    this.value = '';
    this.textContent = '';
    this._innerHTML = '';
    this.src = '';
    this.alt = '';
    this.disabled = false;
    this.scrollTop = 0;
    this.scrollHeight = 1000;
    this.clientWidth = 360;
    this.clientHeight = 640;
    this._rect = { top: 0, bottom: 640, left: 0, right: 360 };
    this._scrollToTop = null;
    this._valueAtFocus = null;
  }
  set innerHTML(v) { this._innerHTML = v; if (v === '') this.children = []; }
  get innerHTML() { return this._innerHTML; }
  set className(v) { this._class = new Set(String(v).split(/\s+/).filter(Boolean)); }
  get className() { return [...this._class].join(' '); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; }
  appendChild(c) { this.children.push(c); c.parentNode = this; return c; }
  addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); }
  dispatch(t, ev) {
    const list = this._listeners[t] || [];
    const e = Object.assign({ target: this, preventDefault() {} }, ev || {});
    for (const fn of list) fn(e);
    return e;
  }
  // 桩只判自身：测试里触点要么是 input/button 本身，要么是图片/容器，
  // 祖先链上没有 input/button/.page-slider，够用。
  closest(sel) {
    for (const p of sel.split(',').map((s) => s.trim())) {
      if (p.startsWith('.')) { if (this._class.has(p.slice(1))) return this; }
      else if (p.startsWith('#')) { if (this.id === p.slice(1)) return this; }
      else if (p.toUpperCase() === this.tagName) return this;
    }
    return null;
  }
  getBoundingClientRect() { return this._rect; }
  scrollTo(o) {
    if (o && typeof o.top === 'number') { this.scrollTop = o.top; this._scrollToTop = o.top; }
  }
  getContext() { return {}; }
  focus() {
    if (ACTIVE_DOC) ACTIVE_DOC.activeElement = this;
    this._valueAtFocus = this.value;
  }
  blur() {
    if (ACTIVE_DOC && ACTIVE_DOC.activeElement === this) ACTIVE_DOC.activeElement = null;
    // 浏览器：失焦时值变了才发 change。
    if (this._valueAtFocus !== null && this.value !== this._valueAtFocus) {
      this._valueAtFocus = null;
      this.dispatch('change', {});
    }
    this._valueAtFocus = null;
  }
  select() { /* 桩：无实际选区 */ }
}

function makeDocument() {
  const registry = [];
  const byId = {};
  const doc = {
    activeElement: null,
    visibilityState: 'visible',
    documentElement: null,
    scrollingElement: null,
    body: null,
    _listeners: {},
    addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    dispatch(t, ev) {
      const list = this._listeners[t] || [];
      const e = Object.assign({ target: this, preventDefault() {} }, ev || {});
      for (const fn of list) fn(e);
      return e;
    },
    getElementById(id) {
      if (!byId[id]) {
        const tag = /slider|page-input/.test(id) ? 'input'
          : /img-page/.test(id) ? 'img'
          : /frame/.test(id) ? 'iframe' : 'div';
        const el = new El(tag);
        el.id = id;
        // 还原 reader.html 里元素的初始 class（只补测试断言依赖的）。
        if (id === 'pos-jump') el.classList.add('pos-jump', 'hidden');
        if (id === 'pos-chapter') el.classList.add('pos-chapter', 'hidden');
        byId[id] = el;
        registry.push(el);
      }
      return byId[id];
    },
    createElement(tag) {
      const el = new El(tag);
      registry.push(el);
      return el;
    },
    querySelector(sel) {
      const all = this.querySelectorAll(sel);
      return all.length ? all[0] : null;
    },
    querySelectorAll(sel) {
      if (sel === '.pdf-page') {
        return registry.filter((el) => el._class.has('pdf-page'));
      }
      const m = /^\.pdf-page\[data-page="(\d+)"\]$/.exec(sel);
      if (m) {
        return registry.filter((el) => el._class.has('pdf-page')
          && el.attributes['data-page'] === m[1]);
      }
      if (sel === '#toc-list .toc-item') {
        return registry.filter((el) => el._class.has('toc-item'));
      }
      return [];
    },
  };
  doc.body = new El('body');
  doc.documentElement = new El('html');
  doc.scrollingElement = doc.documentElement;
  registry.push(doc.body, doc.documentElement);
  // 还原 reader.html：body 初始就是 bars-hidden（默认隐藏顶栏/底栏）
  doc.getElementById('body').classList.add('reader-page', 'bars-hidden');
  ACTIVE_DOC = doc;
  return { doc, byId, registry };
}

class FakeImage { set src(v) { this._src = v; } get src() { return this._src || ''; } }
class FakeObserver {
  constructor() {}
  observe() {} unobserve() {} disconnect() {}
}

/* ---------------- 场景加载 ---------------- */
async function loadReader(scenario) {
  const { doc, byId } = makeDocument();
  const viewer = doc.getElementById('viewer');
  viewer._rect = { top: 0, bottom: 640, left: 0, right: 360 };

  const book = scenario.book;
  const txtBytes = scenario.text
    ? new TextEncoder().encode(scenario.text).buffer : null;

  const fetchStub = async (url, opts) => {
    const method = (opts && opts.method) || 'GET';
    if (url === '/api/books') {
      return { status: 200, json: async () => ({ books: [book] }) };
    }
    if (url === '/api/progress' && method === 'GET') {
      return { status: 200,
        json: async () => ({ progress: { [book.id]: { loc: scenario.savedLoc, total: scenario.total } } }) };
    }
    if (url === '/api/progress') {
      return { status: 200, json: async () => ({ ok: true }) };
    }
    if (url === '/api/imgbook/' + encodeURIComponent(book.id) + '/pages') {
      return { status: 200, json: async () => ({ total: scenario.total, pages: [] }) };
    }
    if (url === '/api/file/' + encodeURIComponent(book.id)) {
      return { status: 200, ok: true, headers: { get: () => null },
        arrayBuffer: async () => txtBytes };
    }
    return { status: 404, json: async () => ({}) };
  };

  // PDF.js 桩：42 页固定尺寸
  const pdfjsStub = {
    GlobalWorkerOptions: {},
    getDocument: () => ({
      promise: Promise.resolve({
        numPages: scenario.total || 0,
        getPage: () => Promise.resolve({
          getViewport: (o) => ({ width: 100 * (o.scale || 1), height: 140 * (o.scale || 1) }),
          render: () => ({ promise: Promise.resolve() }),
        }),
      }),
    }),
  };

  const epubDoc = {
    documentElement: new El('html'),
    scrollingElement: null,
    body: { innerText: '' },
    querySelector: () => null,
    _listeners: {},
    addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    dispatch(t, ev) {
      const list = this._listeners[t] || [];
      const e = Object.assign({ target: this, preventDefault() {} }, ev || {});
      for (const fn of list) fn(e);
      return e;
    },
  };
  epubDoc.scrollingElement = epubDoc.documentElement;
  epubDoc.documentElement.scrollHeight = 1000;
  epubDoc.documentElement.clientHeight = 500;
  epubDoc.documentElement.scrollTop = 0;

  const sandbox = {
    window: {
      location: { search: '?book=' + book.id, href: 'http://x/read?book=' + book.id },
      addEventListener() {},
    },
    document: doc,
    navigator: {},
    fetch: fetchStub,
    Image: FakeImage,
    IntersectionObserver: FakeObserver,
    pdfjsLib: pdfjsStub,
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    setTimeout, clearTimeout,
    URLSearchParams,
    TextDecoder,
    console,
  };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(READER_SRC, sandbox, { filename: 'reader.js' });

  // EPUB 需要手动触发 iframe load（桩里没有网络加载）；initEpub 在
  // 取书、取进度的 promise 链之后才跑，先等它把 load 监听挂上。
  if (book.format === 'epub') {
    await sleep(50);
    const frame = doc.getElementById('epub-frame');
    frame.contentDocument = epubDoc;
    frame.contentWindow = { addEventListener() {} };
    frame.dispatch('load', {});
  }
  await sleep(120); // 等 promise 链（取书、取进度、初始化）跑完
  return { doc, byId, viewer, epubDoc };
}

function imgPageOf(byId) {
  const src = byId['img-page'].src || '';
  const m = /\/page\/(\d+)$/.exec(src);
  return m ? parseInt(m[1], 10) + 1 : null;
}
function txtPageOf(byId, scenario) {
  // TXT 页内容就是当页文本：用 txt-content 是否等于某页文本反推页码
  return byId['txt-content'].textContent;
}

/* ---------------- A. 图片漫画滑动防误触 ---------------- */
async function testImgSwipe() {
  console.log('\n-- A. 图片漫画滑动防误触 --');
  const scenario = {
    book: { id: 'img1', title: '漫画', format: 'img', folder: 'f' },
    savedLoc: 5, total: 10,
  };
  const { byId, viewer } = await loadReader(scenario);
  const imgEl = byId['img-page'];
  const slider = byId['img-slider'];
  const nextBtn = byId['next-btn'];

  check('A0 初始在第 5 页', imgPageOf(byId) === 5, 'got ' + imgPageOf(byId));
  check('A0 页码框显示 5', byId['page-input'].value === '5', 'got ' + byId['page-input'].value);

  // 1. 竖滚（dx=60, dy=-400）不翻页
  viewer.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  viewer.dispatch('touchmove', { touches: [{ clientX: 160, clientY: -200 }] });
  viewer.dispatch('touchend', { changedTouches: [{ clientX: 160, clientY: -200 }] });
  check('A1 竖滚 dx=60,dy=-400 不翻页', imgPageOf(byId) === 5, 'got ' + imgPageOf(byId));

  // 2. 纯左滑翻恰好 1 页
  viewer.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  viewer.dispatch('touchend', { changedTouches: [{ clientX: -100, clientY: 200 }] });
  check('A2 纯左滑翻恰好 1 页', imgPageOf(byId) === 6, 'got ' + imgPageOf(byId));
  await sleep(350); // 让 300ms 工具栏守卫过期，避免干扰后面的点击
  // 2b. 纯右滑翻回 1 页
  viewer.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  viewer.dispatch('touchend', { changedTouches: [{ clientX: 300, clientY: 200 }] });
  check('A2b 纯右滑翻回 1 页', imgPageOf(byId) === 5, 'got ' + imgPageOf(byId));

  // 3. 滑块拖到第 8 页，松手不抢页
  viewer.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 20 }], target: slider });
  slider.value = '8';
  slider.dispatch('input', { target: slider });
  check('A3a 滑块拖到第 8 页', imgPageOf(byId) === 8, 'got ' + imgPageOf(byId));
  viewer.dispatch('touchend', { changedTouches: [{ clientX: 300, clientY: 20 }] });
  check('A3b 滑块松手后仍在第 8 页', imgPageOf(byId) === 8, 'got ' + imgPageOf(byId));

  // 4. 双指捏合不翻页
  slider.value = '5';
  slider.dispatch('input', { target: slider });
  viewer.dispatch('touchstart', { touches: [{ clientX: 200, clientY: 200 }], target: imgEl });
  viewer.dispatch('touchmove', { touches: [{ clientX: 200, clientY: 200 }, { clientX: 150, clientY: 200 }] });
  viewer.dispatch('touchend', { changedTouches: [{ clientX: 150, clientY: 200 }] });
  check('A4 双指捏合不翻页', imgPageOf(byId) === 5, 'got ' + imgPageOf(byId));

  // 5. 滑动后 300ms 内点工具栏按钮不翻页，300ms 后恢复
  viewer.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  viewer.dispatch('touchend', { changedTouches: [{ clientX: -100, clientY: 200 }] });
  check('A5a 左滑到第 6 页', imgPageOf(byId) === 6, 'got ' + imgPageOf(byId));
  nextBtn.dispatch('click', {});
  check('A5b 滑动后立即点下一页被忽略', imgPageOf(byId) === 6, 'got ' + imgPageOf(byId));
  await sleep(350);
  nextBtn.dispatch('click', {});
  check('A5c 300ms 后点下一页正常翻页', imgPageOf(byId) === 7, 'got ' + imgPageOf(byId));
}

/* ---------------- B. 页码输入跳转（图片漫画） ---------------- */
async function testImgPageInput() {
  console.log('\n-- B. 页码输入跳转（图片漫画） --');
  const scenario = {
    book: { id: 'img1', title: '漫画', format: 'img', folder: 'f' },
    savedLoc: 5, total: 10,
  };
  const { byId, viewer } = await loadReader(scenario);
  const input = byId['page-input'];
  const slider = byId['img-slider'];

  const typeAndEnter = (v) => {
    input.focus();
    input.value = v;
    input.dispatch('keydown', { key: 'Enter' });
    input.blur();
  };

  typeAndEnter('8');
  check('B1 合法页码回车跳到第 8 页', imgPageOf(byId) === 8 && input.value === '8',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  typeAndEnter('99');
  check('B2 越界向上夹到第 10 页', imgPageOf(byId) === 10 && input.value === '10',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  typeAndEnter('0');
  check('B3 越界向下夹到第 1 页', imgPageOf(byId) === 1 && input.value === '1',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  typeAndEnter('abc');
  check('B4 非数字忽略、恢复当前页', imgPageOf(byId) === 1 && input.value === '1',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  input.focus();
  input.value = '3';
  input.blur(); // 只改值就离开：change 触发跳转
  check('B5 失焦（change）跳到第 3 页', imgPageOf(byId) === 3 && input.value === '3',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  await sleep(350);
  byId['next-btn'].dispatch('click', {});
  check('B6 点下一页后输入框同步到 4', imgPageOf(byId) === 4 && input.value === '4',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  slider.value = '6';
  slider.dispatch('input', { target: slider });
  check('B6b 拖滑块后输入框同步到 6', imgPageOf(byId) === 6 && input.value === '6',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  // 输入时不被后台更新抢走：聚焦输 9，滑块拖到 2，框里还是 9；失焦后才跳 9
  input.focus();
  input.value = '9';
  slider.value = '2';
  slider.dispatch('input', { target: slider });
  check('B7a 输入时滑块翻页不抢输入框', imgPageOf(byId) === 2 && input.value === '9',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
  input.blur();
  check('B7b 失焦后按输入的 9 跳页', imgPageOf(byId) === 9 && input.value === '9',
    'page=' + imgPageOf(byId) + ' input=' + input.value);
}

/* ---------------- C. TXT 页码跳转 ---------------- */
async function testTxtPageInput() {
  console.log('\n-- C. TXT 页码跳转 --');
  const text = '第一章 开始\n' + '字'.repeat(2000)
    + '\n第二章 继续\n' + '字'.repeat(2000)
    + '\n第三章 结尾\n' + '字'.repeat(1500);
  const scenario = {
    book: { id: 'txt1', title: '小说', format: 'txt', folder: 'f' },
    savedLoc: 0, total: text.length, text,
  };
  const { byId } = await loadReader(scenario);
  const input = byId['page-input'];
  const total = parseInt(byId['page-total'].textContent, 10);
  check('C0 TXT 分页且页码框出现', total >= 3 && input.value === '1',
    'total=' + total + ' input=' + input.value);
  const page1 = txtPageOf(byId, scenario);

  input.focus();
  input.value = '2';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('C1 TXT 回车跳到第 2 页', input.value === '2' && txtPageOf(byId, scenario) !== page1,
    'input=' + input.value);
  input.focus();
  input.value = '3';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('C1b TXT 第 3 页显示章名', (byId['pos-chapter'].textContent || '').indexOf('第二章') !== -1,
    'chapter=' + byId['pos-chapter'].textContent);
  input.focus();
  input.value = '99';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('C2 TXT 越界夹到最后一页', input.value === String(total),
    'input=' + input.value + ' total=' + total);
  input.focus();
  input.value = 'xx';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('C3 TXT 非数字忽略、恢复当前页', input.value === String(total), 'input=' + input.value);
}

/* ---------------- D. PDF 页码跳转 ---------------- */
async function testPdfPageInput() {
  console.log('\n-- D. PDF 页码跳转 --');
  const scenario = {
    book: { id: 'pdf1', title: '文档', format: 'pdf', folder: 'f' },
    savedLoc: 1, total: 42,
  };
  const { byId, viewer } = await loadReader(scenario);
  const input = byId['page-input'];
  check('D0 PDF 页码框出现，总页 42', byId['page-total'].textContent === '42'
    && input.value === '1', 'total=' + byId['page-total'].textContent + ' input=' + input.value);
  input.focus();
  input.value = '10';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('D1 PDF 回车跳到第 10 页', input.value === '10', 'input=' + input.value);
  check('D1b PDF 跳页发起了滚动', viewer._scrollToTop !== null && viewer._scrollToTop >= 0,
    'scrollTop=' + viewer._scrollToTop);
  input.focus();
  input.value = '999';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('D2 PDF 越界夹到第 42 页', input.value === '42', 'input=' + input.value);
  input.focus();
  input.value = 'abc';
  input.dispatch('keydown', { key: 'Enter' });
  input.blur();
  check('D3 PDF 非数字忽略、恢复当前页', input.value === '42', 'input=' + input.value);
}

/* ---------------- E. EPUB 仍显示百分比 ---------------- */
async function testEpubNoJump() {
  console.log('\n-- E. EPUB 仍显示百分比 --');
  const scenario = {
    book: { id: 'epub1', title: '电子书', format: 'epub', folder: 'f' },
    savedLoc: 0, total: 1,
  };
  const { byId } = await loadReader(scenario);
  check('E1 EPUB 不出页码框', byId['pos-jump'].classList.contains('hidden'),
    'pos-jump hidden=' + byId['pos-jump'].classList.contains('hidden'));
  check('E2 EPUB 仍显示已读百分比', (byId['pos-label'].textContent || '').indexOf('已读') !== -1,
    'pos=' + byId['pos-label'].textContent);
}

/* ---------------- F. 顶栏/底栏轻触显隐（1.0.15） ---------------- */
async function testBarsToggle() {
  console.log('\n-- F. 顶栏/底栏轻触显隐 --');
  // 静态检查：HTML 默认隐藏、CSS 里有滑入滑出过渡
  const html = fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'reader.html'), 'utf-8');
  const css = fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'style.css'), 'utf-8');
  check('F0a reader.html 里 body 默认带 bars-hidden',
    html.indexOf('class="reader-page bars-hidden"') !== -1);
  check('F0b CSS 里顶栏/底栏有滑入滑出 + 淡入淡出过渡',
    css.indexOf('bars-hidden') !== -1
    && css.indexOf('translateY(-100%)') !== -1
    && css.indexOf('translateY(105%)') !== -1
    && css.indexOf('transition: transform') !== -1);

  const scenario = {
    book: { id: 'img1', title: '漫画', format: 'img', folder: 'f' },
    savedLoc: 5, total: 10,
  };
  const { doc, byId, viewer } = await loadReader(scenario);
  const imgEl = byId['img-page'];
  const slider = byId['img-slider'];
  const bodyEl = byId['body'];
  const barsHidden = () => bodyEl.classList.contains('bars-hidden');
  const tapDoc = (x0, y0, x1, y1, target) => {
    doc.dispatch('touchstart', { touches: [{ clientX: x0, clientY: y0 }], target: target || imgEl });
    if (x1 !== undefined) doc.dispatch('touchmove', { touches: [{ clientX: x1, clientY: y1 }] });
    doc.dispatch('touchend', { changedTouches: [{ clientX: x1 === undefined ? x0 : x1, clientY: y1 === undefined ? y0 : y1 }] });
  };
  const clickDoc = (x0, y0, x1, y1, target) => {
    doc.dispatch('mousedown', { button: 0, clientX: x0, clientY: y0, target: target || imgEl });
    doc.dispatch('mouseup', { button: 0, clientX: x1 === undefined ? x0 : x1, clientY: y1 === undefined ? y0 : y1, target: target || imgEl });
  };

  check('F0 初始默认隐藏', barsHidden() === true
    && doc.body.attributes['data-test-bars'] === 'hidden',
    'bars=' + doc.body.attributes['data-test-bars']);

  // 纯鼠标点按（场景里还没碰过触摸）：点按切换显隐，拖动不切换
  clickDoc(100, 200);
  check('F1a 鼠标点按内容区弹出顶栏/底栏', barsHidden() === false);
  clickDoc(100, 200);
  check('F1b 再点按一次收起', barsHidden() === true);
  clickDoc(100, 200, 300, 200);
  check('F1c 鼠标拖动不切换显隐', barsHidden() === true);

  // 轻触切换显隐两次
  tapDoc(100, 200);
  check('F2a 轻触弹出', barsHidden() === false);
  tapDoc(100, 200);
  check('F2b 再轻触收起', barsHidden() === true);

  // 轻触后立即来的合成鼠标事件不重复切换
  tapDoc(100, 200); // 弹出
  check('F3a 轻触弹出', barsHidden() === false);
  clickDoc(100, 200); // 触摸后 800ms 内的鼠标事件是合成的，应忽略
  check('F3b 合成鼠标事件不重复切换', barsHidden() === false);
  tapDoc(100, 200); // 收起，回到隐藏
  check('F3c 再轻触收起', barsHidden() === true);

  // 滑动翻页时顶栏/底栏不动（先弹出，再左滑翻页）
  tapDoc(100, 200);
  check('F4a 先轻触弹出', barsHidden() === false);
  tapDoc(100, 200, -100, 200); // 左滑 200px：位移大，不算轻触
  check('F4b 左滑不切换显隐', barsHidden() === false);
  viewer.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  viewer.dispatch('touchend', { changedTouches: [{ clientX: -100, clientY: 200 }] });
  check('F4c 左滑照常翻到第 6 页', imgPageOf(byId) === 6, 'got ' + imgPageOf(byId));
  check('F4d 翻页后顶栏/底栏仍显示', barsHidden() === false);

  // 点按钮 / 顶栏 / 底栏 / 滑块不切换
  const btn = doc.createElement('button');
  tapDoc(100, 200, undefined, undefined, btn);
  check('F5a 点按钮不切换显隐', barsHidden() === false);
  const topbar = doc.createElement('header');
  topbar.classList.add('topbar');
  tapDoc(100, 20, undefined, undefined, topbar);
  check('F5b 点顶栏不切换显隐', barsHidden() === false);
  const toolbar = doc.createElement('footer');
  toolbar.classList.add('toolbar');
  tapDoc(100, 600, undefined, undefined, toolbar);
  check('F5c 点底栏不切换显隐', barsHidden() === false);
  tapDoc(100, 20, undefined, undefined, slider);
  check('F5d 点滑块不切换显隐', barsHidden() === false);
  tapDoc(100, 200); // 收起
  check('F5e 轻触收起恢复隐藏', barsHidden() === true);

  // 长按、多指不切换
  doc.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  await sleep(600);
  doc.dispatch('touchend', { changedTouches: [{ clientX: 100, clientY: 200 }] });
  check('F6a 长按 600ms 不切换显隐', barsHidden() === true);
  doc.dispatch('touchstart', { touches: [{ clientX: 100, clientY: 200 }], target: imgEl });
  doc.dispatch('touchmove', { touches: [{ clientX: 100, clientY: 200 }, { clientX: 150, clientY: 200 }] });
  doc.dispatch('touchend', { changedTouches: [{ clientX: 100, clientY: 200 }] });
  check('F6b 多指触摸不切换显隐', barsHidden() === true);

  // EPUB：iframe 里的轻触也能切换（父文档收不到 iframe 里的触摸）
  const epubScenario = {
    book: { id: 'epub1', title: '电子书', format: 'epub', folder: 'f' },
    savedLoc: 0, total: 1,
  };
  const epub = await loadReader(epubScenario);
  const epubBody = epub.byId['body'];
  const epubHidden = () => epubBody.classList.contains('bars-hidden');
  check('F7a EPUB 场景初始也是隐藏', epubHidden() === true);
  epub.epubDoc.dispatch('touchstart',
    { touches: [{ clientX: 100, clientY: 200 }], target: epub.epubDoc.documentElement });
  epub.epubDoc.dispatch('touchend', { changedTouches: [{ clientX: 100, clientY: 200 }] });
  check('F7b EPUB 里轻触弹出顶栏/底栏', epubHidden() === false);
  epub.epubDoc.dispatch('touchstart',
    { touches: [{ clientX: 100, clientY: 200 }], target: epub.epubDoc.documentElement });
  epub.epubDoc.dispatch('touchend', { changedTouches: [{ clientX: 100, clientY: 200 }] });
  check('F7c EPUB 里再轻触收起', epubHidden() === true);
}

(async () => {
  try {
    await testImgSwipe();
    await testImgPageInput();
    await testTxtPageInput();
    await testPdfPageInput();
    await testEpubNoJump();
    await testBarsToggle();
  } catch (e) {
    FAIL++;
    console.log('FAIL 未捕获异常：' + (e && e.stack || e));
  }
  console.log('\n' + PASS + ' passed, ' + FAIL + ' failed');
  process.exit(FAIL ? 1 : 0);
})();
