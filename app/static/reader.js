/* 可乐阅读 — 阅读器：PDF / EPUB / TXT / AZW3 */
(function () {
  'use strict';

  try {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(function () {});
    }
  } catch (e) { /* 忽略 */ }

  var params = new URLSearchParams(window.location.search);
  var bookId = params.get('book') || '';

  var body = document.getElementById('body');
  var viewer = document.getElementById('viewer');
  var titleEl = document.getElementById('book-title');
  var badgeEl = document.getElementById('book-badge');
  var errorBox = document.getElementById('error-box');
  var loadingEl = document.getElementById('loading');
  var posLabel = document.getElementById('pos-label');
  var posJump = document.getElementById('pos-jump');
  var pageInput = document.getElementById('page-input');
  var pageTotalEl = document.getElementById('page-total');
  var posChapterEl = document.getElementById('pos-chapter');
  var prevBtn = document.getElementById('prev-btn');
  var nextBtn = document.getElementById('next-btn');
  var prevChapterBtn = document.getElementById('prev-chapter-btn');
  var nextChapterBtn = document.getElementById('next-chapter-btn');
  var chapterLabel = document.getElementById('chapter-label');
  var fontMinus = document.getElementById('font-minus');
  var fontPlus = document.getElementById('font-plus');
  var zoomOut = document.getElementById('zoom-out');
  var zoomIn = document.getElementById('zoom-in');
  var zoomFit = document.getElementById('zoom-fit');

  var book = null;          // {id,title,format,...}
  var allBooks = [];        // /api/books 全量，用于算上一章/下一章
  var chapterPrev = null;   // 上一本 {id,...} 或 null
  var chapterNext = null;   // 下一本 {id,...} 或 null
  var savedLoc = null;      // 恢复用的 loc
  var savedTotal = null;
  var saveTimer = null;
  var lastSavedKey = '';

  function showError(msg) {
    errorBox.textContent = msg;
    errorBox.classList.remove('hidden');
    loadingEl.classList.add('hidden');
  }
  function setPos(text) { posLabel.textContent = text; }

  /* ---------- 底部页码可输入跳转（1.0.14） ---------- */
  // PDF / TXT / 图片漫画有页码概念：页码框平时显示当前页，输页码回车
  // 或失焦就跳过去；越界夹到 1..总页数；非数字忽略、恢复当前页。
  // EPUB / AZW3 是连续滚动、没有页码概念，仍用原来的“已读 N%”显示。
  function currentPageNum() {
    if (!book) return 1;
    var fmt = (book.format || '').toLowerCase();
    if (fmt === 'pdf') return pdfCurrent;
    if (fmt === 'txt') return txtCurrent + 1;
    if (fmt === 'img') return imgCurrent;
    return 1;
  }
  function currentPageTotal() {
    if (!book) return 0;
    var fmt = (book.format || '').toLowerCase();
    if (fmt === 'pdf') return pdfTotal;
    if (fmt === 'txt') return txtPages.length;
    if (fmt === 'img') return imgTotal;
    return 0;
  }
  // 输入框里的数字跟着当前页走；正在输入时别抢（否则刚输一半就被改掉）。
  function syncPageInput() {
    if (!pageInput) return;
    if (document.activeElement === pageInput) return;
    pageInput.value = String(currentPageNum());
  }
  function updatePageJump(cur, total, chapter) {
    if (!posJump || !pageInput || !pageTotalEl) return;
    if (!total || total <= 0) {
      posJump.classList.add('hidden');
      posLabel.classList.remove('hidden');
      return;
    }
    posLabel.classList.add('hidden');
    posJump.classList.remove('hidden');
    pageTotalEl.textContent = String(total);
    if (posChapterEl) {
      if (chapter) { posChapterEl.textContent = chapter; posChapterEl.classList.remove('hidden'); }
      else posChapterEl.classList.add('hidden');
    }
    syncPageInput();
  }
  function jumpToPage(num) {
    if (!book) return;
    var total = currentPageTotal() || 1;
    num = Math.max(1, Math.min(total, num));
    var fmt = (book.format || '').toLowerCase();
    if (fmt === 'pdf') { pdfCurrent = num; scrollToPdfPage(num, true); updatePdfPos(); scheduleSave(num, pdfTotal); }
    else if (fmt === 'txt') { showTxtPage(num - 1); }
    else if (fmt === 'img') { showImgPage(num); }
  }
  function commitPageJump() {
    if (!pageInput) return;
    var n = parseInt((pageInput.value || '').trim(), 10);
    if (isNaN(n)) { syncPageInput(); return; } // 非数字：忽略，恢复当前页
    jumpToPage(n);
    syncPageInput();
  }
  function setTitle(t) {
    titleEl.textContent = t;
    document.title = t + ' — 可乐阅读';
  }

  /* ---------- 顶栏/底栏轻触显隐（1.0.15） ---------- */
  // 平时隐藏，轻触内容区切换显示/隐藏；滑入滑出 + 淡入淡出 250ms
  // （样式在 style.css，由 body 上的 bars-hidden 控制）。
  // 轻触判定：单指、按下到松开 ≤500ms、横向与纵向位移都 <10px。
  // 滑动翻页、滚动、选字、多指、长按都不触发；触点落在 input /
  // button / 链接 / 滑块 / 顶栏 / 底栏 / 目录上时，按控件本身
  // 行为走，不切换显隐。没有自动隐藏计时器：在底栏输页码时
  // 不会被突然藏起来。桌面鼠标也支持：点按内容区同样切换
  // （与触摸同一套判定；触摸后浏览器合成的鼠标事件要忽略，
  // 否则一次轻触会切换两次、等于没切）。
  var BARS_TAP_MAX_MOVE = 10;
  var BARS_TAP_MAX_MS = 500;
  var lastTouchEndAt = 0; // 上次触摸结束时间：800ms 内的鼠标事件视为合成事件
  function barsVisible() { return !body.classList.contains('bars-hidden'); }
  function setBarsHidden(hidden) {
    body.classList.toggle('bars-hidden', hidden);
    document.body.setAttribute('data-test-bars', hidden ? 'hidden' : 'shown');
  }
  function toggleBars() { setBarsHidden(barsVisible()); }
  function barsTapIgnored(target) {
    if (!target || !target.closest) return false;
    return !!target.closest(
      'input,button,a,select,textarea,.page-slider,.topbar,.toolbar,#toc-panel,#toc-backdrop');
  }
  // 给一个文档挂轻触/点按监听：主文档 + EPUB/AZW3 的 iframe 文档
  // （iframe 里的触摸不会冒泡到父文档，必须在里面也挂一份）。
  function attachBarsTap(doc) {
    if (!doc || typeof doc.addEventListener !== 'function') return;
    if (doc.__barsTapAttached) return;
    doc.__barsTapAttached = true;
    var t = { x: 0, y: 0, t: 0, maxDx: 0, maxDy: 0, multi: false, active: false };
    var m = { x: 0, y: 0, t: 0, down: false };
    doc.addEventListener('touchstart', function (e) {
      if (!e.touches || e.touches.length !== 1) { t.active = false; t.multi = true; return; }
      if (barsTapIgnored(e.target)) { t.active = false; return; }
      t.active = true; t.multi = false;
      t.x = e.touches[0].clientX; t.y = e.touches[0].clientY;
      t.t = Date.now(); t.maxDx = 0; t.maxDy = 0;
    }, { passive: true });
    doc.addEventListener('touchmove', function (e) {
      if (!t.active) return;
      if (!e.touches || e.touches.length !== 1) { t.multi = true; return; }
      var dx = Math.abs(e.touches[0].clientX - t.x);
      var dy = Math.abs(e.touches[0].clientY - t.y);
      if (dx > t.maxDx) t.maxDx = dx;
      if (dy > t.maxDy) t.maxDy = dy;
    }, { passive: true });
    doc.addEventListener('touchend', function (e) {
      lastTouchEndAt = Date.now();
      if (!t.active) return;
      t.active = false;
      if (t.multi) return;
      if (Date.now() - t.t > BARS_TAP_MAX_MS) return;
      var dx = t.maxDx, dy = t.maxDy;
      if (e.changedTouches && e.changedTouches.length) {
        dx = Math.max(dx, Math.abs(e.changedTouches[0].clientX - t.x));
        dy = Math.max(dy, Math.abs(e.changedTouches[0].clientY - t.y));
      }
      if (dx >= BARS_TAP_MAX_MOVE || dy >= BARS_TAP_MAX_MOVE) return;
      toggleBars();
    }, { passive: true });
    doc.addEventListener('touchcancel', function () { t.active = false; }, { passive: true });
    doc.addEventListener('mousedown', function (e) {
      if (Date.now() - lastTouchEndAt < 800) return;
      if (e.button !== 0) return;
      if (barsTapIgnored(e.target)) { m.down = false; return; }
      m.down = true; m.x = e.clientX; m.y = e.clientY; m.t = Date.now();
    });
    doc.addEventListener('mouseup', function (e) {
      if (Date.now() - lastTouchEndAt < 800) return;
      if (!m.down) return;
      m.down = false;
      if (Date.now() - m.t > BARS_TAP_MAX_MS) return;
      if (Math.abs(e.clientX - m.x) >= BARS_TAP_MAX_MOVE) return;
      if (Math.abs(e.clientY - m.y) >= BARS_TAP_MAX_MOVE) return;
      toggleBars();
    });
  }
  attachBarsTap(document);
  // 初始状态：默认隐藏（reader.html 里 body 已带 bars-hidden，
  // 这里只同步测试标记；横竖屏切换不碰状态，不会乱弹）。
  setBarsHidden(body.classList.contains('bars-hidden'));

  /* ---------- 进度保存（2 秒节流 + 页面隐藏时保存） ---------- */
  // 会话过期（401）直接回登录页，登录后按 next 回到这本书。
  function redirectToLogin() {
    window.location.href = '/login?next=' +
      encodeURIComponent(window.location.pathname + window.location.search);
  }
  function apiFetch(url, opts) {
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) {
        redirectToLogin();
        var err = new Error('unauthorized');
        err.unauthorized = true;
        throw err;
      }
      return r;
    });
  }

  function saveProgress(loc, total) {
    if (!bookId) return;
    var key = JSON.stringify([loc, total]);
    if (key === lastSavedKey) return;
    lastSavedKey = key;
    fetch('/api/progress', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ book: bookId, loc: loc, total: total }),
      keepalive: true
    }).then(function (r) {
      if (r.status === 401) redirectToLogin();
    }).catch(function () { /* 保存失败不打扰阅读 */ });
  }
  var pendingSave = null;
  function scheduleSave(loc, total) {
    pendingSave = { loc: loc, total: total };
    if (saveTimer) return;
    saveTimer = setTimeout(function () {
      saveTimer = null;
      if (pendingSave) saveProgress(pendingSave.loc, pendingSave.total);
    }, 2000);
  }
  function flushSave() {
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    if (pendingSave) { saveProgress(pendingSave.loc, pendingSave.total); pendingSave = null; }
  }
  window.addEventListener('pagehide', flushSave);
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden') flushSave();
  });
  window.addEventListener('beforeunload', flushSave);

  /* ---------- 入口：找书 + 恢复进度 ---------- */
  if (!bookId) {
    showError('没有指定要打开的书');
    setTitle('可乐阅读');
  } else {
    apiFetch('/api/books')
      .then(function (r) { return r.json().catch(function () { return { books: [] }; }); })
      .then(function (data) {
        var list = Array.isArray(data.books) ? data.books : [];
        allBooks = list;
        book = null;
        for (var i = 0; i < list.length; i++) {
          if (list[i].id === bookId) { book = list[i]; break; }
        }
        if (!book) { showError('找不到这本书'); setTitle('找不到这本书'); return null; }
        setTitle(book.title || '未命名');
        var fmt0 = (book.format || '').toLowerCase();
        badgeEl.textContent = fmt0 === 'img' ? '图片' : fmt0.toUpperCase();
        badgeEl.classList.add(fmt0);
        updateChapterNav();
        return apiFetch('/api/progress')
          .then(function (r) { return r.json().catch(function () { return {}; }); })
          .catch(function (e) {
            if (e && e.unauthorized) return {};
            return {};
          })
          .then(function (pdata) {
            var p = (pdata.progress || {})[bookId];
            if (p) { savedLoc = p.loc; savedTotal = p.total; }
            openBook();
          });
      })
      .catch(function (e) {
        if (e && e.unauthorized) return;
        showError('打开失败，请检查网络后重试');
      });
  }

  function openBook() {
    var fmt = (book.format || '').toLowerCase();
    // EPUB 由 initEpub 自己管理加载提示（解包要几秒，不能先藏起来留白屏）
    if (fmt === 'epub') { initEpub(); return; }
    loadingEl.classList.add('hidden');
    if (fmt === 'pdf') initPdf();
    else if (fmt === 'txt') initTxt();
    else if (fmt === 'img') initImg();
    else if (fmt === 'azw3' || fmt === 'mobi') initAzw3();
    else showError('暂不支持这种格式');
  }

  /* ================= 上一章 / 下一章 ================= */
  // 同文件夹内的书按书名排（与书架默认排序同一口径，系列编号
  // 001/002/003 的顺序就是对的）。点上一章/下一章直接跳到那本书，
  // 跳过去由现有的 openBook + 进度恢复逻辑接管：读过的回到上次的
  // 位置，没读过的从头开始。
  function chapterSiblings() {
    var folder = (book && book.folder) || '';
    var sibs = allBooks.filter(function (b) { return ((b.folder || '') === folder); });
    sibs.sort(function (a, b) { return (a.title || '').localeCompare(b.title || '', 'zh'); });
    var idx = -1;
    for (var i = 0; i < sibs.length; i++) { if (sibs[i].id === bookId) { idx = i; break; } }
    return { list: sibs, idx: idx };
  }

  function updateChapterNav() {
    var s = chapterSiblings();
    chapterPrev = (s.idx > 0) ? s.list[s.idx - 1] : null;
    chapterNext = (s.idx >= 0 && s.idx < s.list.length - 1) ? s.list[s.idx + 1] : null;
    if (prevChapterBtn) {
      prevChapterBtn.disabled = !chapterPrev;
      prevChapterBtn.setAttribute('data-target', chapterPrev ? chapterPrev.id : '');
    }
    if (nextChapterBtn) {
      nextChapterBtn.disabled = !chapterNext;
      nextChapterBtn.setAttribute('data-target', chapterNext ? chapterNext.id : '');
    }
    if (chapterLabel) {
      chapterLabel.textContent = s.idx >= 0
        ? ('第 ' + (s.idx + 1) + ' / ' + s.list.length + ' 章') : '—';
    }
    // 供测试读取的标记：当前章序号/同文件夹总数
    document.body.setAttribute('data-test-chapter',
      s.idx >= 0 ? ((s.idx + 1) + '/' + s.list.length) : '');
  }

  function goToChapter(id) {
    if (!id) return;
    // 先把当前这本的进度落盘（pagehide/beforeunload 也会兜底），再跳。
    flushSave();
    window.location.href = '/read?book=' + encodeURIComponent(id);
  }

  /* ================= PDF ================= */
  var pdfDoc = null, pdfTotal = 0, pdfCurrent = 1, pdfZoom = 1;
  var pdfRendered = {};   // pageNum -> true
  var pdfRendering = {};
  var pdfObserver = null;
  var pdfAspectRatio = ''; // "宽 / 高"，取第 1 页，用于占位高度

  function initPdf() {
    body.classList.add('pdf-mode');
    zoomOut.classList.remove('hidden');
    zoomIn.classList.remove('hidden');
    zoomFit.classList.remove('hidden');
    document.getElementById('pdf-viewer').classList.remove('hidden');
    if (typeof pdfjsLib === 'undefined') { showError('PDF 阅读组件加载失败'); return; }
    pdfjsLib.GlobalWorkerOptions.workerSrc = '/static/pdf.worker.min.js';
    setPos('加载中…');
    pdfjsLib.getDocument('/api/file/' + encodeURIComponent(bookId)).promise
      .then(function (pdf) {
        pdfDoc = pdf;
        pdfTotal = pdf.numPages;
        document.body.setAttribute('data-test-pdf', String(pdfTotal));
        pdfCurrent = (typeof savedLoc === 'number' && savedLoc >= 1 && savedLoc <= pdfTotal) ? savedLoc : 1;
        buildPdfPlaceholders();
        // 先按第 1 页的宽高比给所有占位定高：否则占位只有 200px，
        // 跳到恢复页会落错位置，未渲染的页也会挤在顶部被一次性全渲染。
        pdfDoc.getPage(1).then(function (page) {
          var vp = page.getViewport({ scale: 1 });
          pdfAspectRatio = vp.width + ' / ' + vp.height;
          document.querySelectorAll('.pdf-page').forEach(function (el) {
            el.style.aspectRatio = pdfAspectRatio;
          });
          afterPdfSized();
        }).catch(function () { afterPdfSized(); });
      })
      .catch(function () { showError('这本 PDF 打不开'); });
  }

  function afterPdfSized() {
    observePdfPages();
    updatePdfPos();
    // 打开即记一次进度：哪怕只看第 1 页不翻页，这本书也会进历史；
    // 之前只在滚动/点上一页下一页时才保存，纯翻页阅读以外的进度全丢了。
    scheduleSave(pdfCurrent, pdfTotal);
    // 跳到恢复页
    requestAnimationFrame(function () { scrollToPdfPage(pdfCurrent, false); });
  }

  function buildPdfPlaceholders() {
    var container = document.getElementById('pdf-viewer');
    container.innerHTML = '';
    for (var i = 1; i <= pdfTotal; i++) {
      var div = document.createElement('div');
      div.className = 'pdf-page';
      div.setAttribute('data-page', i);
      div.innerHTML = '<div class="ph">第 ' + i + ' 页</div>';
      container.appendChild(div);
    }
  }

  function pdfScaleFor(page) {
    var container = document.getElementById('pdf-viewer');
    var avail = container.clientWidth - 16; // 左右 padding
    var viewport = page.getViewport({ scale: 1 });
    return (avail / viewport.width) * pdfZoom;
  }

  function renderPdfPage(num) {
    if (!pdfDoc || pdfRendered[num] || pdfRendering[num]) return;
    var el = document.querySelector('.pdf-page[data-page="' + num + '"]');
    if (!el) return;
    pdfRendering[num] = true;
    pdfDoc.getPage(num).then(function (page) {
      var dpr = Math.min(window.devicePixelRatio || 1, 2);
      var scale = pdfScaleFor(page) * dpr;
      var viewport = page.getViewport({ scale: scale });
      var canvas = document.createElement('canvas');
      canvas.width = Math.floor(viewport.width);
      canvas.height = Math.floor(viewport.height);
      canvas.style.width = '100%';
      var ctx = canvas.getContext('2d');
      return page.render({ canvasContext: ctx, viewport: viewport }).promise.then(function () {
        el.innerHTML = '';
        el.appendChild(canvas);
        if (num === 1) document.body.setAttribute('data-test-pdf-page1', '1');
        // 渲染后用画布真实高度，不再用第 1 页的宽高比占位
        el.style.aspectRatio = '';
        pdfRendered[num] = true;
        delete pdfRendering[num];
      });
    }).catch(function () { delete pdfRendering[num]; });
  }

  function observePdfPages() {
    if (pdfObserver) pdfObserver.disconnect();
    pdfObserver = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        var num = parseInt(en.target.getAttribute('data-page'), 10);
        if (en.isIntersecting) renderPdfPage(num);
      });
    }, { root: viewer, rootMargin: '600px 0px' });
    document.querySelectorAll('.pdf-page').forEach(function (el) { pdfObserver.observe(el); });
  }

  function updatePdfPos() {
    updatePageJump(pdfCurrent, pdfTotal, '');
  }

  function scrollToPdfPage(num, smooth) {
    num = Math.max(1, Math.min(pdfTotal, num));
    var el = document.querySelector('.pdf-page[data-page="' + num + '"]');
    if (!el) return;
    renderPdfPage(num);
    var top = viewer.scrollTop + el.getBoundingClientRect().top - viewer.getBoundingClientRect().top;
    viewer.scrollTo({ top: top, behavior: smooth === false ? 'auto' : 'smooth' });
  }

  // 滚动时判定最上方可见页（页按顺序排，第一个底部越过顶栏的就是）。
  // 抽成共用函数：viewer 滚动和 window 滚动都走它——如果 .viewer 因
  // 某些浏览器没成为滚动容器、实际是整页在滚，window 滚动也能兜底。
  function detectPdfCurrentPage() {
    if (!pdfDoc) return;
    var vRect = viewer.getBoundingClientRect();
    var pages = document.querySelectorAll('.pdf-page');
    for (var i = 0; i < pages.length; i++) {
      var r = pages[i].getBoundingClientRect();
      if (r.bottom > vRect.top + 60) {
        var num = parseInt(pages[i].getAttribute('data-page'), 10);
        if (num !== pdfCurrent) {
          pdfCurrent = num;
          updatePdfPos();
          scheduleSave(pdfCurrent, pdfTotal);
        }
        break;
      }
    }
  }

  var pdfScrollTimer = null;
  function onPdfScroll() {
    if (pdfScrollTimer) return;
    pdfScrollTimer = setTimeout(function () {
      pdfScrollTimer = null;
      detectPdfCurrentPage();
    }, 200);
  }
  viewer.addEventListener('scroll', onPdfScroll);
  window.addEventListener('scroll', onPdfScroll, { passive: true });

  function rerenderPdfVisible() {
    pdfRendered = {};
    pdfRendering = {};
    var vRect = viewer.getBoundingClientRect();
    document.querySelectorAll('.pdf-page').forEach(function (el) {
      var num = parseInt(el.getAttribute('data-page'), 10);
      var r = el.getBoundingClientRect();
      if (r.top > vRect.bottom + 600) return; // 已过视口下方，后面的更远
      if (r.bottom >= vRect.top - 600 && r.top <= vRect.bottom + 600) {
        el.innerHTML = '<div class="ph">第 ' + num + ' 页</div>';
        if (pdfAspectRatio) el.style.aspectRatio = pdfAspectRatio;
        renderPdfPage(num);
      } else {
        el.innerHTML = '<div class="ph">第 ' + num + ' 页</div>';
        if (pdfAspectRatio) el.style.aspectRatio = pdfAspectRatio;
      }
    });
  }

  /* ================= EPUB ================= */
  // 服务端解包（与 AZW3 同一套路）：浏览器只拉解包后的 HTML 和滚动
  // 到的图片，不用先下载、解压整本 EPUB。99 MB 的大书也能秒开。
  // 进度存为 0..1 的滚动小数（与 AZW3 一致）；旧版存的 CFI 字符串
  // 无法对应到滚动位置，忽略，从头开始读。
  var epubFrame = null;
  var epubScrollTimer = null;
  var epubRestored = false;

  function initEpub() {
    epubFrame = document.getElementById('epub-frame');
    epubFrame.classList.remove('hidden');
    epubFrame.style.height = '100%';
    // 服务端解包大文件要几秒，加载状态要如实显示，不要白屏。
    var sizeText = (book && book.size_text) ? ('（' + book.size_text + '）') : '';
    loadingEl.textContent = '正在解包 EPUB' + sizeText + '，请稍候…';
    loadingEl.classList.remove('hidden');
    setPos('加载中…');
    var loaded = false;
    epubFrame.addEventListener('load', function () {
      loaded = true;
      loadingEl.classList.add('hidden');
      var doc = null;
      try { doc = epubFrame.contentDocument || (epubFrame.contentWindow && epubFrame.contentWindow.document); } catch (e) { doc = null; }
      if (!doc) { showEpubError(); return; }
      // 后端出错时 iframe 里是错误页（带 data-epub-error）
      var errEl = null;
      try { errEl = doc.querySelector('[data-epub-error]'); } catch (e) { errEl = null; }
      if (errEl) { showEpubError(); return; }
      var bodyText = '';
      try { bodyText = (doc.body && doc.body.innerText || '').trim(); } catch (e) { bodyText = ''; }
      if (bodyText && (bodyText.indexOf('"ok":false') !== -1 || bodyText.indexOf('"ok": false') !== -1)) {
        showEpubError();
        return;
      }
      var de = doc.documentElement;
      var scrollEl = doc.scrollingElement || de;
      document.body.setAttribute('data-test-epub', '1');
      // EPUB 内容在 iframe 里：父文档收不到里面的触摸，轻触显隐
      // 也要在这里挂一份（attachBarsTap 自带防重复）。
      attachBarsTap(doc);
      // 恢复滚动位置（只认新模型存的小数；旧 CFI 忽略）
      if (!epubRestored && typeof savedLoc === 'number' && savedLoc > 0 && savedLoc < 1) {
        epubRestored = true;
        var max = scrollEl.scrollHeight - scrollEl.clientHeight;
        if (max > 0) scrollEl.scrollTop = Math.round(savedLoc * max);
      }
      updateEpubPos();
      // 监听 iframe 内滚动
      var win = epubFrame.contentWindow;
      if (win) {
        win.addEventListener('scroll', function () {
          if (epubScrollTimer) return;
          epubScrollTimer = setTimeout(function () {
            epubScrollTimer = null;
            updateEpubPos();
          }, 300);
        }, { passive: true });
      }
    });
    // 大文件解包要时间，超时放宽到 60 秒
    setTimeout(function () { if (!loaded) showEpubError(); }, 60000);
    epubFrame.src = '/api/epub/' + encodeURIComponent(bookId) + '/';
  }

  function updateEpubPos() {
    var doc = null;
    try { doc = epubFrame.contentDocument; } catch (e) { return; }
    if (!doc) return;
    var el = doc.scrollingElement || doc.documentElement;
    var max = el.scrollHeight - el.clientHeight;
    var frac = max > 0 ? (el.scrollTop / max) : 0;
    frac = Math.max(0, Math.min(1, frac));
    setPos('已读 ' + Math.round(frac * 100) + '%');
    scheduleSave(frac, 1);
  }

  function showEpubError() {
    loadingEl.classList.add('hidden');
    epubFrame.classList.add('hidden');
    showError('这本 EPUB 打不开（文件可能已损坏，或解包失败）');
    setPos('—');
  }

  function epubScrollBy(fracScreens) {
    if (!epubFrame) return;
    try {
      var doc = epubFrame.contentDocument;
      if (!doc) return;
      var el = doc.scrollingElement || doc.documentElement;
      el.scrollTop += fracScreens * el.clientHeight;
      updateEpubPos();
    } catch (e) { /* 忽略 */ }
  }


  /* ================= TXT ================= */
  var txtPages = [];   // {start, text}
  var txtTotalChars = 0;
  var txtCurrent = 0;  // 0-based 页下标
  var txtFontPx = 18;
  var CHUNK = 200 * 1024;
  var PAGE_CHARS = 1800;

  function initTxt() {
    document.getElementById('txt-viewer').classList.remove('hidden');
    setPos('加载中…');
    fetchTxtChunks()
      .then(function (bytes) {
        var text = decodeBytes(bytes);
        txtTotalChars = text.length;
        // 先识章再分页：分页在章节标题前断开，章节从新页开始。
        txtChapters = detectTxtChapters(text);
        txtPages = paginateTxt(text, txtChapters);
        if (!txtPages.length) { showError('这本 TXT 是空的'); return; }
        if (txtChapters.length) {
          buildToc();
          document.getElementById('toc-btn').classList.remove('hidden');
        }
        var startPage = 0;
        if (typeof savedLoc === 'number' && savedLoc > 0) {
          for (var i = 0; i < txtPages.length; i++) {
            if (txtPages[i].start <= savedLoc) startPage = i; else break;
          }
        }
        showTxtPage(startPage, false);
        document.body.setAttribute('data-test-txt', String(txtPages.length));
        document.body.setAttribute('data-test-txt-chapters', String(txtChapters.length));
        var slider = document.getElementById('txt-slider');
        slider.max = txtPages.length;
        document.getElementById('txt-slider-wrap').classList.remove('hidden');
      })
      .catch(function () { showError('这本 TXT 打不开'); });
  }

  function fetchTxtChunks() {
    var parts = [];
    var total = null;
    function fetchRange(start) {
      return fetch('/api/file/' + encodeURIComponent(bookId), {
        headers: { Range: 'bytes=' + start + '-' + (start + CHUNK - 1) }
      }).then(function (r) {
        if (!r.ok && r.status !== 206 && r.status !== 200) throw new Error('http ' + r.status);
        var cr = r.headers.get('Content-Range');
        if (cr) {
          var m = /\/(\d+)\s*$/.exec(cr);
          if (m) total = parseInt(m[1], 10);
        }
        return r.arrayBuffer();
      }).then(function (buf) {
        parts.push(new Uint8Array(buf));
        var got = parts.reduce(function (n, p) { return n + p.length; }, 0);
        if (total == null) {
          // 服务器不支持 Range：一次已取完全部
          return concatBytes(parts);
        }
        if (got >= total) return concatBytes(parts);
        return fetchRange(got);
      });
    }
    return fetchRange(0);
  }

  function concatBytes(parts) {
    var len = parts.reduce(function (n, p) { return n + p.length; }, 0);
    var out = new Uint8Array(len);
    var off = 0;
    parts.forEach(function (p) { out.set(p, off); off += p.length; });
    return out;
  }

  function decodeBytes(bytes) {
    try {
      return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    } catch (e) {
      try {
        return new TextDecoder('gbk').decode(bytes);
      } catch (e2) {
        return new TextDecoder('utf-8').decode(bytes);
      }
    }
  }

  /* ================= TXT 小说章节 ================= */
  // 章节标题只认行首的短行（<=60 字），避免把正文里提到“第一章”
  // 的段落误当成章节。常见写法：第X章/回/节/卷/部/篇（X 为阿拉伯
  // 数字或中文数字）、Chapter N、序章/楔子/前言/引子/后记/尾声/番外。
  var txtChapters = [];  // {title, offset}，offset 为全文字符下标
  var TXT_CH_RE = /^第[0-9一二三四五六七八九十百千万两零〇]+[章节回节卷部篇集]/;
  var TXT_EN_RE = /^Chapter\s*\d+/i;
  var TXT_SPECIAL_RE = /^(序章|楔子|前言|引子|后记|尾声|番外)/;

  function detectTxtChapters(text) {
    var chapters = [];
    var pos = 0;
    var lines = text.split('\n');
    for (var i = 0; i < lines.length; i++) {
      var raw = lines[i];
      var line = raw.replace(/\r$/, '');
      var trimmed = line.replace(/^\s+/, '').replace(/\s+$/, '');
      if (trimmed.length > 0 && trimmed.length <= 60 &&
          (TXT_CH_RE.test(trimmed) || TXT_EN_RE.test(trimmed) ||
           TXT_SPECIAL_RE.test(trimmed))) {
        chapters.push({ title: trimmed, offset: pos });
      }
      pos += raw.length + 1;
    }
    return chapters;
  }

  // 当前页属于哪一章（取 offset <= 页首的最后一章；没有章节返回 -1）
  function currentTxtChapterIdx() {
    if (!txtChapters.length || !txtPages.length) return -1;
    var start = txtPages[txtCurrent].start;
    var idx = -1;
    for (var i = 0; i < txtChapters.length; i++) {
      if (txtChapters[i].offset <= start) idx = i; else break;
    }
    return idx;
  }

  // 章节所在的页（取 start <= 章节 offset 的最后一页）
  function txtPageForOffset(offset) {
    var page = 0;
    for (var i = 0; i < txtPages.length; i++) {
      if (txtPages[i].start <= offset) page = i; else break;
    }
    return page;
  }

  function buildToc() {
    var list = document.getElementById('toc-list');
    list.innerHTML = '';
    txtChapters.forEach(function (ch, i) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'toc-item';
      b.textContent = ch.title;
      b.setAttribute('data-chapter', String(i));
      b.addEventListener('click', function () {
        jumpToTxtChapter(i);
        hideToc();
      });
      list.appendChild(b);
    });
    document.getElementById('toc-title').textContent =
      '目录（' + txtChapters.length + ' 章）';
  }

  function jumpToTxtChapter(i) {
    if (i < 0 || i >= txtChapters.length) return;
    showTxtPage(txtPageForOffset(txtChapters[i].offset));
  }

  function highlightToc() {
    var cur = currentTxtChapterIdx();
    var items = document.querySelectorAll('#toc-list .toc-item');
    for (var i = 0; i < items.length; i++) {
      items[i].classList.toggle('current', i === cur);
    }
  }

  function showToc() {
    document.getElementById('toc-panel').classList.remove('hidden');
    document.getElementById('toc-backdrop').classList.remove('hidden');
    highlightToc();
    // 当前章滚到可见位置
    var cur = document.querySelector('#toc-list .toc-item.current');
    if (cur) cur.scrollIntoView({ block: 'nearest' });
  }

  function hideToc() {
    document.getElementById('toc-panel').classList.add('hidden');
    document.getElementById('toc-backdrop').classList.add('hidden');
  }

  function paginateTxt(text, chapters) {
    var pages = [];
    var i = 0;
    while (i < text.length) {
      var end = Math.min(text.length, i + PAGE_CHARS);
      if (end < text.length) {
        // 尽量在行边界断开
        var cut = text.lastIndexOf('\n', end);
        if (cut > i + 200) end = cut + 1;
      }
      // 章节处断页：章节标题落在页中时，在标题前断开，让章节从新页
      // 开始，跳章才落得准、位置栏的章名才对。标题离页首太近（<200
      // 字）时不另起页，标题本就在页首附近。
      if (chapters) {
        for (var j = 0; j < chapters.length; j++) {
          var off = chapters[j].offset;
          if (off > i + 200 && off < end) { end = off; break; }
        }
      }
      pages.push({ start: i, text: text.slice(i, end) });
      i = end;
    }
    return pages;
  }

  function showTxtPage(idx, save) {
    idx = Math.max(0, Math.min(txtPages.length - 1, idx));
    txtCurrent = idx;
    var content = document.getElementById('txt-content');
    content.style.fontSize = txtFontPx + 'px';
    content.textContent = txtPages[idx].text;
    var slider = document.getElementById('txt-slider');
    slider.value = idx + 1;
    var chIdx = currentTxtChapterIdx();
    var chTitle = chIdx >= 0 ? txtChapters[chIdx].title : '';
    // 章标题太长只取前 12 字，避免把页码挤掉
    if (chTitle.length > 12) chTitle = chTitle.slice(0, 12) + '…';
    updatePageJump(idx + 1, txtPages.length, chTitle);
    viewer.scrollTop = 0;
    highlightToc();
    if (save !== false) scheduleSave(txtPages[idx].start, txtTotalChars);
  }

  /* ================= 图片文件夹 ================= */
  // 一整个文件夹的散图当一本漫画：单页显示，上一页/下一页、滑块、
  // 左右滑动都能翻页；进度按页码记（1 起，和 PDF 同一口径）。
  var imgTotal = 0, imgCurrent = 1;   // 1-based 页码

  function initImg() {
    document.getElementById('img-viewer').classList.remove('hidden');
    setPos('加载中…');
    apiFetch('/api/imgbook/' + encodeURIComponent(bookId) + '/pages')
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (data) {
        imgTotal = data.total || 0;
        if (!imgTotal) { showError('这个文件夹里没有图片'); return; }
        var start = 1;
        if (typeof savedLoc === 'number' && savedLoc >= 1 && savedLoc <= imgTotal) start = savedLoc;
        var slider = document.getElementById('img-slider');
        slider.max = imgTotal;
        document.getElementById('img-slider-wrap').classList.remove('hidden');
        showImgPage(start, false);
        document.body.setAttribute('data-test-img', String(imgTotal));
      })
      .catch(function (e) {
        if (e && e.unauthorized) return;
        showError('这本漫画打不开');
      });
  }

  function showImgPage(num, save) {
    num = Math.max(1, Math.min(imgTotal, num));
    imgCurrent = num;
    var img = document.getElementById('img-page');
    img.src = '/api/imgbook/' + encodeURIComponent(bookId) + '/page/' + (num - 1);
    img.alt = '第 ' + num + ' 页';
    document.getElementById('img-slider').value = num;
    updatePageJump(num, imgTotal, '');
    viewer.scrollTop = 0;
    // 预载下一页，翻页不卡顿。
    if (num < imgTotal) {
      var pre = new Image();
      pre.src = '/api/imgbook/' + encodeURIComponent(bookId) + '/page/' + num;
    }
    if (save !== false) scheduleSave(num, imgTotal);
  }

  // 左右滑动翻页（只在图片书上生效；其它格式不碰触摸事件）。
  // 误翻页的三处旧毛病（1.0.14 修）：
  // 1) 只看横向位移：漫画长图竖着滑时拇指一斜就翻页。现要求横向
  //    位移占优（|dx| > |dy|）且 |dx| >= 50 才翻，竖向占优视为滚动。
  // 2) 滑块拖动、按钮点按的触摸也进了翻页判断：触点落在 input /
  //    button / 滑块区上直接不记起点；多指触摸（捏合缩放）取消本次手势。
  // 3) 滑动结束手指落在底部工具栏上，浏览器合成的 click 会再翻一页
  //    （先跳过去又跳回来）：滑动翻页后 300ms 内忽略工具栏按钮点击。
  var imgTouchX = null, imgTouchY = null, imgTouchMaxDy = 0, imgTouchMulti = false;
  var imgSwipeAt = 0; // 上次滑动翻页的时间戳（毫秒）
  function imgTouchReset() {
    imgTouchX = null; imgTouchY = null; imgTouchMaxDy = 0; imgTouchMulti = false;
  }
  viewer.addEventListener('touchstart', function (e) {
    if (!book || (book.format || '').toLowerCase() !== 'img') return;
    if (e.target && e.target.closest && e.target.closest('input,button,.page-slider')) return;
    if (e.touches.length !== 1) { imgTouchReset(); imgTouchMulti = true; return; }
    imgTouchMulti = false;
    imgTouchX = e.touches[0].clientX;
    imgTouchY = e.touches[0].clientY;
    imgTouchMaxDy = 0;
  }, { passive: true });
  viewer.addEventListener('touchmove', function (e) {
    if (imgTouchX === null || imgTouchY === null) return;
    if (e.touches.length !== 1) { imgTouchMulti = true; return; }
    var dy = Math.abs(e.touches[0].clientY - imgTouchY);
    if (dy > imgTouchMaxDy) imgTouchMaxDy = dy;
  }, { passive: true });
  viewer.addEventListener('touchend', function (e) {
    if (imgTouchX === null) return;
    var startX = imgTouchX, maxDy = imgTouchMaxDy, multi = imgTouchMulti;
    imgTouchReset();
    if (multi) return;
    if (!e.changedTouches || !e.changedTouches.length) return;
    var dx = e.changedTouches[0].clientX - startX;
    if (Math.abs(dx) < 50) return;
    if (Math.abs(dx) <= maxDy) return; // 竖向位移占优：是在滚动看长图
    imgSwipeAt = Date.now();
    if (dx < 0) showImgPage(imgCurrent + 1);
    else showImgPage(imgCurrent - 1);
  }, { passive: true });
  viewer.addEventListener('touchcancel', function () { imgTouchReset(); }, { passive: true });

  /* ================= AZW3 ================= */
  var azw3Frame = null;
  var azw3ScrollTimer = null;
  var azw3Restored = false;

  function initAzw3() {
    azw3Frame = document.getElementById('azw3-frame');
    azw3Frame.classList.remove('hidden');
    azw3Frame.style.height = '100%';
    setPos('加载中…');
    var loaded = false;
    azw3Frame.addEventListener('load', function () {
      loaded = true;
      var doc = null;
      try { doc = azw3Frame.contentDocument || (azw3Frame.contentWindow && azw3Frame.contentWindow.document); } catch (e) { doc = null; }
      if (!doc) { showAzw3Error(); return; }
      var bodyText = '';
      try { bodyText = (doc.body && doc.body.innerText || '').trim(); } catch (e) { bodyText = ''; }
      // 后端出错时 iframe 里可能是 JSON 错误体
      if (bodyText && (bodyText.indexOf('"ok":false') !== -1 || bodyText.indexOf('"ok": false') !== -1)) {
        showAzw3Error();
        return;
      }
      var de = doc.documentElement;
      var scrollEl = doc.scrollingElement || de;
      document.body.setAttribute('data-test-azw3', '1');
      // 与 EPUB 同理：iframe 里的轻触也要能切换顶栏/底栏。
      attachBarsTap(doc);
      // 恢复滚动位置
      if (!azw3Restored && typeof savedLoc === 'number' && savedLoc > 0 && savedLoc < 1) {
        azw3Restored = true;
        var max = scrollEl.scrollHeight - scrollEl.clientHeight;
        if (max > 0) scrollEl.scrollTop = Math.round(savedLoc * max);
      }
      updateAzw3Pos();
      // 监听 iframe 内滚动
      var win = azw3Frame.contentWindow;
      if (win) {
        win.addEventListener('scroll', function () {
          if (azw3ScrollTimer) return;
          azw3ScrollTimer = setTimeout(function () {
            azw3ScrollTimer = null;
            updateAzw3Pos();
          }, 300);
        }, { passive: true });
      }
    });
    // 超时仍未 load 视为失败
    setTimeout(function () { if (!loaded) showAzw3Error(); }, 15000);
    azw3Frame.src = '/api/azw3/' + encodeURIComponent(bookId) + '/';
  }

  function updateAzw3Pos() {
    var doc = null;
    try { doc = azw3Frame.contentDocument; } catch (e) { return; }
    if (!doc) return;
    var el = doc.scrollingElement || doc.documentElement;
    var max = el.scrollHeight - el.clientHeight;
    var frac = max > 0 ? (el.scrollTop / max) : 0;
    frac = Math.max(0, Math.min(1, frac));
    setPos('已读 ' + Math.round(frac * 100) + '%');
    scheduleSave(frac, 1);
  }

  function showAzw3Error() {
    azw3Frame.classList.add('hidden');
    showError('这本 AZW3 打不开（可能带 DRM 或解析失败）');
    setPos('—');
  }

  /* ================= 工具栏 ================= */
  // TXT 小说章节目录：只有检测到章节时才显示目录按钮
  document.getElementById('toc-btn').addEventListener('click', showToc);
  document.getElementById('toc-close').addEventListener('click', hideToc);
  document.getElementById('toc-backdrop').addEventListener('click', hideToc);
  // 上一章 / 下一章：跳到同文件夹的上一本/下一本（按书名顺序）。
  // 按钮置灰时 chapterPrev/Next 为 null，点它什么也不做。
  prevChapterBtn.addEventListener('click', function () {
    if (chapterPrev) goToChapter(chapterPrev.id);
  });
  nextChapterBtn.addEventListener('click', function () {
    if (chapterNext) goToChapter(chapterNext.id);
  });

  prevBtn.addEventListener('click', function () {
    if (!book) return;
    var fmt = (book.format || '').toLowerCase();
    if (fmt === 'pdf') { pdfCurrent = Math.max(1, pdfCurrent - 1); scrollToPdfPage(pdfCurrent, true); updatePdfPos(); scheduleSave(pdfCurrent, pdfTotal); }
    else if (fmt === 'epub') { epubScrollBy(-0.9); }
    else if (fmt === 'txt') { showTxtPage(txtCurrent - 1); }
    else if (fmt === 'img') { if (Date.now() - imgSwipeAt < 300) return; showImgPage(imgCurrent - 1); }
    else if (fmt === 'azw3' || fmt === 'mobi') { azw3ScrollBy(-0.9); }
  });

  nextBtn.addEventListener('click', function () {
    if (!book) return;
    var fmt = (book.format || '').toLowerCase();
    if (fmt === 'pdf') { pdfCurrent = Math.min(pdfTotal, pdfCurrent + 1); scrollToPdfPage(pdfCurrent, true); updatePdfPos(); scheduleSave(pdfCurrent, pdfTotal); }
    else if (fmt === 'epub') { epubScrollBy(0.9); }
    else if (fmt === 'txt') { showTxtPage(txtCurrent + 1); }
    else if (fmt === 'img') { if (Date.now() - imgSwipeAt < 300) return; showImgPage(imgCurrent + 1); }
    else if (fmt === 'azw3' || fmt === 'mobi') { azw3ScrollBy(0.9); }
  });

  function azw3ScrollBy(fracScreens) {
    if (!azw3Frame) return;
    try {
      var doc = azw3Frame.contentDocument;
      if (!doc) return;
      var el = doc.scrollingElement || doc.documentElement;
      el.scrollTop += fracScreens * el.clientHeight;
      updateAzw3Pos();
    } catch (e) { /* 忽略 */ }
  }

  fontMinus.addEventListener('click', function () { changeFont(-2); });
  fontPlus.addEventListener('click', function () { changeFont(2); });

  function changeFont(delta) {
    if (!book) return;
    var fmt = (book.format || '').toLowerCase();
    if (fmt === 'epub' || fmt === 'azw3' || fmt === 'mobi') {
      // EPUB / AZW3 / MOBI：改 iframe 内根字号
      var frame = fmt === 'epub' ? epubFrame : azw3Frame;
      try {
        var doc = frame && frame.contentDocument;
        if (doc && doc.documentElement) {
          var cur = parseInt(doc.documentElement.style.fontSize || '18', 10) || 18;
          doc.documentElement.style.fontSize = Math.max(12, Math.min(32, cur + delta)) + 'px';
        }
      } catch (e) { /* 跨域时忽略 */ }
    } else if (fmt === 'txt') {
      txtFontPx = Math.max(12, Math.min(32, txtFontPx + delta));
      document.getElementById('txt-content').style.fontSize = txtFontPx + 'px';
    }
  }

  zoomOut.addEventListener('click', function () {
    pdfZoom = Math.max(0.7, +(pdfZoom - 0.2).toFixed(2));
    rerenderPdfVisible();
  });
  zoomIn.addEventListener('click', function () {
    pdfZoom = Math.min(2.0, +(pdfZoom + 0.2).toFixed(2));
    rerenderPdfVisible();
  });
  zoomFit.addEventListener('click', function () {
    pdfZoom = 1;
    rerenderPdfVisible();
    scrollToPdfPage(pdfCurrent, false);
  });

  document.getElementById('txt-slider').addEventListener('input', function (e) {
    showTxtPage(parseInt(e.target.value, 10) - 1);
  });

  document.getElementById('img-slider').addEventListener('input', function (e) {
    showImgPage(parseInt(e.target.value, 10));
  });

  // 页码输入跳转：回车即跳并收起键盘；只改了值就离开也跳（change）。
  if (pageInput) {
    pageInput.addEventListener('focus', function () { pageInput.select(); });
    pageInput.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { commitPageJump(); pageInput.blur(); }
    });
    pageInput.addEventListener('change', function () { commitPageJump(); });
  }
})();
