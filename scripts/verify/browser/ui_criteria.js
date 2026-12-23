// SPECIFICATIONS.md §10.4 — Web UI, plus the Transfer and help pages.
//
// Selectors here are deliberately precise. Loose ones have produced false
// results in both directions: a collections dropdown once matched as the
// chunking-strategy selector, `input[type=text]` missed an input with no type
// attribute, and a row's delete link matched a class test meant for the modal's
// confirm button.
const { sleep, makeReporter, launch, session, credentialsFor, bodyText, setValue, clickByText, readNav, chooseFromMenu } = require('./lib');

const BASE = process.env.RAG_UI_BASE || 'http://localhost';
const STRATEGIES = ['fixed', 'overlap', 'language', 'context_aware', 'semantic'];
// nginx's refusal of a login beyond its rate (#577), as the login page shows it.
const LOGIN_RATE_LIMITED = 'Too many login attempts. Wait a minute and try again.';

(async () => {
  const browser = await launch();
  const r = makeReporter();
  await require('./chunking_config').runChunkingConfigTests(browser, BASE, r);

  await require('./query_config').runQueryConfigTests(browser, BASE, r);
  await require('./qa_page').runQaPageTests(browser, BASE, r);

  await require('./health_page').runHealthPageTests(browser, BASE, r);
  await require('./transfer_page').runTransferPageTests(browser, BASE, r);

  await require('./goldstandard_page').runGoldStandardPageTests(browser, BASE, r);

  await require('./ui_controls').runUiControlTests(browser, BASE, r);

  await require('./ui_pages').runUiPageTests(browser, BASE, r);

  // ── login, persistence and logout against the real API (#25) ─────────────
  r.section('§10.4 login and session');
  {
    const s = await session(browser, BASE, null);
    // The retry below is forced (#598): this context's first login is answered here with nginx's own refusal
    // (proxy/locations.conf, @login_rate_limited). It never reaches nginx, so it uses no slot; the second goes through.
    let stubbed = 0, retried = false;
    const stubFirstLogin = async request => {
      try {
        if (stubbed === 0 && request.method() === 'POST' && new URL(request.url()).pathname === '/api/auth/login') {
          stubbed = 1;
          await request.respond({ status: 429, contentType: 'application/json',
            body: JSON.stringify({ error: { code: 'LOGIN_RATE_LIMITED', message: LOGIN_RATE_LIMITED, detail: null } }) });
        } else {
          await request.continue();
        }
      } catch { /* seen while interception is switched off below */ }
    };
    await s.page.setRequestInterception(true);
    s.page.on('request', stubFirstLogin);
    await s.page.goto(BASE + '/qa', { waitUntil: 'networkidle2' });
    r.check('logged out, the UI shows the login page', /Log in to continue/.test(await bodyText(s.page)) && new URL(s.page.url()).pathname === '/login');
    const { username, password } = credentialsFor('engineer');
    const submit = async () => {                    // a failed login clears the password: both are set each time
      await setValue(s.page, "() => document.querySelector('#login-username')", username);
      await setValue(s.page, "() => document.querySelector('#login-password')", password);
      await clickByText(s.page, 'Log in');
      await s.page.waitForFunction(() => (location.pathname === '/qa' && document.querySelectorAll('nav a').length > 0)
        || document.querySelector('p[role=alert]'), { timeout: 10000 }).catch(() => {});
    };
    await submit();
    // nginx allows 10 logins a minute per address, a burst of 5 (#577), and refills a slot every 6 s:
    // a form login it refuses is submitted once more after 6.5 s, as browser/lib.js's login waits.
    // The first answer is this check's own refusal (above), so this branch runs every time (#598).
    if (await s.page.evaluate(() => document.querySelector('p[role=alert]')?.textContent.trim()) === LOGIN_RATE_LIMITED) {
      retried = true;
      console.log("    the login form showed nginx's rate-limit message: submitting it once more after 6.5 s");
      await sleep(6500);
      await submit();
    }
    await s.page.waitForFunction(() => location.pathname === '/qa' && document.querySelectorAll('nav a').length > 0, { timeout: 10000 }).catch(() => {});
    await s.page.setRequestInterception(false);
    s.page.off('request', stubFirstLogin);
    r.check("the form login's retry on nginx's rate-limit message ran (this check answered its first login 429)",
      stubbed === 1 && retried, `stubbed=${stubbed} retried=${retried}`);
    const badge = await s.page.evaluate(() => document.querySelector('nav button[data-menu=account] span.bg-blue-100')?.textContent.trim());
    r.check('logging in through the form opens /qa as the account\'s role', badge === 'AI Engineer', String(badge));
    const cookies = await s.page.cookies();
    const cookie = cookies.find(c => c.name === 'rag_session');
    r.check('the session is an HttpOnly, SameSite=Strict cookie, not script-readable',
      !!cookie && cookie.httpOnly && cookie.sameSite === 'Strict' && !(await s.page.evaluate(() => document.cookie)).includes('rag_session'));
    r.check('nothing about the user or role is kept in browser storage',
      await s.page.evaluate(() => sessionStorage.length === 0 && localStorage.length === 0));
    for (const p of ['/qa', '/collections', '/health', '/qa']) {
      await s.page.goto(BASE + p, { waitUntil: 'networkidle2' }); await sleep(500);
    }
    const pages = (await readNav(s.page).catch(() => ({ pages: [] }))).pages;  // the Engineer's 13: Q&A and the menus' 12 (#616, Prepare #638, Groups #784)
    r.check('the session survives navigation and reloads', pages.length === 13, JSON.stringify(pages));
    await chooseFromMenu(s.page, 'account', 'Log out').catch(() => {});
    await s.page.waitForFunction(() => location.pathname === '/login', { timeout: 10000 }).catch(() => {});
    const me = await s.page.evaluate(async () => (await fetch('/api/auth/me')).status);
    r.check('Log out ends the session at the API and returns to the login page', me === 401 && new URL(s.page.url()).pathname === '/login', `me=${me}`);
    await s.ctx.close();
  }

  // ── owned historical UI fixtures (no persistent backend state) ────────────
  r.section('retained-session UI boundaries');
  {
    const s = await session(browser, BASE, 'engineer');
    const suffix = require('crypto').randomBytes(4).toString('hex');
    const emptyId = 'gs_' + suffix, currentId = 'gs_' + require('crypto').randomBytes(4).toString('hex');
    const missingId = 'gs_' + require('crypto').randomBytes(4).toString('hex');
    const histId = 'gs_' + require('crypto').randomBytes(4).toString('hex');
    const histBodies = [];
    const common = { collection: 'OwnedHistoricalBrowserFixture', status: 'completed', pairs_total: 0, pairs_completed: 0, pairs: [] };
    let exports = 0;
    await s.page.setRequestInterception(true);
    s.page.on('request', async request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/goldstandard/session/' + emptyId) {
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...common, session_id: emptyId, stale: true, stale_reason: 'Synthetic empty history', stale_at: '2026-09-28T00:00:00+00:00', orphaned: true, orphaned_reason: 'Synthetic deleted fixture', orphaned_at: '2026-09-28T00:01:00+00:00' }) });
      }
      if (path === '/api/goldstandard/session/' + currentId) {
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...common, session_id: currentId, pairs_total: 1, pairs_completed: 1, pairs: [{ pair_id: 'fixture', question: 'Owned synthetic question', answer: 'Inert', contexts: ['Inert'], ground_truth: 'Inert', source_file: 'inert.txt', chunk_index: 0, status: 'approved' }] }) });
      }
      if (path === '/api/goldstandard/session/' + missingId) {
        return request.respond({ status: 404, contentType: 'application/json', body: JSON.stringify({ error: { code: 'SESSION_NOT_FOUND', message: 'Unknown fixture session.' } }) });
      }
      if (path === '/api/goldstandard/session/' + histId) {
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...common, session_id: histId, pairs_total: 1, pairs_completed: 1, stale: true, stale_reason: 'Synthetic rechunk with pairs', stale_at: '2026-09-28T00:02:00+00:00', pairs: [{ pair_id: 'hist', question: 'Owned historical question', answer: 'Inert', contexts: ['Inert'], ground_truth: 'Inert', source_file: 'inert.txt', chunk_index: 0, status: 'approved' }] }) });
      }
      if (path === '/api/goldstandard/save' && JSON.parse(request.postData() || '{}').session_id === histId) {
        histBodies.push(JSON.parse(request.postData()));
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ filename: 'owned_hist.json', pairs_saved: 1, pairs_excluded: 0, download_url: '/api/goldstandard/download/owned_hist.json', historical: true, session_validity: { stale: true } }) });
      }
      if (path === '/api/goldstandard/download/owned_hist.json') {
        return request.respond({ status: 200, contentType: 'application/json', body: '[]' });
      }
      if (path === '/api/goldstandard/save') {
        exports++; await sleep(500);
        return request.respond({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: { message: 'Synthetic export failure.' } }) });
      }
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/goldstandard', { waitUntil: 'networkidle2' });
      async function load(id) {
        await s.page.evaluate(value => { const input = document.getElementById('retained-session'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value); input.dispatchEvent(new Event('input', { bubbles: true })); }, id);
        await sleep(100); await clickByText(s.page, 'Load / refresh session'); await sleep(200);
      }
      await load(emptyId);
      const empty = await bodyText(s.page);
      r.check('empty historical session keeps stale/orphaned reasons and timestamps visible', /Historical evaluation data/.test(empty) && /Synthetic empty history/.test(empty) && /Synthetic deleted fixture/.test(empty) && /2026-09-28T00:00/.test(empty));
      r.check('empty historical session has no pair-dependent export button', await s.page.evaluate(() => ![...document.querySelectorAll('button')].some(b => /Export.*Approved/.test(b.textContent))));
      await load(currentId);
      r.check('legacy current fixture remains exportable without warning', await s.page.evaluate(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Export Approved'); return b && !b.disabled && !document.querySelector('[role=alert]'); }));
      await s.page.evaluate(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Export Approved'); b.click(); b.click(); });
      await sleep(100);
      r.check('an export in flight indicates progress and is disabled', await s.page.evaluate(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Exporting…'); return b && b.disabled; }));
      await sleep(700);
      r.check('duplicate clicks issue one export and failure clears pending state', exports===1 && await s.page.evaluate(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Export Approved'); return b && !b.disabled && document.body.innerText.includes('Synthetic export failure.'); }));
      await load(missingId);
      r.check('a failed retained lookup clears prior pairs and export controls', /Unknown fixture session/.test(await bodyText(s.page)) && await s.page.evaluate(() => ![...document.querySelectorAll('button')].some(b=>/Export.*Approved/.test(b.textContent)) && !document.body.innerText.includes('Owned synthetic question')));
      await load(histId);
      const histButton = () => s.page.evaluate(() => { const b=[...document.querySelectorAll('button')].find(x=>x.textContent.trim()==='Export Historical Approved'); return b ? { disabled: b.disabled } : null; });
      const histBox = () => s.page.evaluate(() => { const c=[...document.querySelectorAll('label')].find(l=>/export historical pairs/.test(l.textContent)); const i=c && c.querySelector('input[type=checkbox]'); return i ? i.checked : null; });
      const hist = await bodyText(s.page);
      const lockedButton = await histButton();
      r.check('a stale session with pairs shows the warning and a locked historical export', /Historical evaluation data/.test(hist) && /Synthetic rechunk with pairs/.test(hist) && lockedButton && lockedButton.disabled && (await histBox()) === false, JSON.stringify(lockedButton));
      await s.page.evaluate(() => { const c=[...document.querySelectorAll('label')].find(l=>/export historical pairs/.test(l.textContent)); c.querySelector('input[type=checkbox]').click(); });
      await sleep(100);
      r.check('ticking the historical choice enables export', (await histButton())?.disabled === false);
      await load(histId);
      r.check('refreshing the session resets the historical choice', (await histBox()) === false && (await histButton())?.disabled === true);
      await s.page.evaluate(() => { const c=[...document.querySelectorAll('label')].find(l=>/export historical pairs/.test(l.textContent)); c.querySelector('input[type=checkbox]').click(); });
      await sleep(100);
      await clickByText(s.page, 'Export Historical Approved'); await sleep(400);
      r.check('historical export sends allow_historical:true and labels the result', histBodies.length === 1 && histBodies[0].allow_historical === true && /Historical data; not a current collection baseline/.test(await bodyText(s.page)), JSON.stringify(histBodies));
      r.check('historical UI fixtures cause no React page errors', !s.errors.some(error=>error.startsWith('pageerror:')));
    } finally { await s.ctx.close(); } // All synthetic responses/context owned here.
  }

  // ── role gating ────────────────────────────────────────────────────────────
  r.section('§10.4 role gating');
  {
    const s = await session(browser, BASE, 'end_user');
    await s.page.goto(BASE + '/qa', { waitUntil: 'networkidle2' }); await sleep(1500);
    const shown = await readNav(s.page).catch(e => ({ pages: [], menus: [], error: String(e) }));
    r.check('End User sees only Q&A in the nav, and no Data, Tune or Admin menu',
      JSON.stringify(shown.pages) === '["Q&A"]' && JSON.stringify(shown.menus.map(m => m.key)) === '["account"]', JSON.stringify(shown));
    await s.page.goto(BASE + '/collections', { waitUntil: 'networkidle2' }); await sleep(1200);
    const landed = await s.page.evaluate(() => location.pathname);
    r.check('End User cannot reach a gated route directly', landed === '/qa', `landed on ${landed}`);
    await s.ctx.close();
  }
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.goto(BASE + '/qa', { waitUntil: 'networkidle2' }); await sleep(1500);
    const links = (await readNav(s.page).catch(() => ({ pages: [] }))).pages;  // through the menus (#616)
    for (const want of ['Q&A', 'Import', 'Prepare', 'Chunking', 'Retrieval', 'Gold Standard', 'Transfer', 'Collections', 'Health', 'Users', 'Service keys', 'Groups', 'Audit']) {
      r.check(`Engineer nav includes ${want}`, links.includes(want), JSON.stringify(links));
    }
    await s.ctx.close();
  }

  // ── chunking explainer ─────────────────────────────────────────────────────
  r.section('§10.4 chunking explainer');
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.goto(BASE + '/chunking', { waitUntil: 'networkidle2' }); await sleep(2200);
    let reloads = 0; s.page.on('framenavigated', () => reloads++);
    const options = await s.page.evaluate(K => {
      const sel = [...document.querySelectorAll('select')]
        .find(x => { const v = [...x.options].map(o => o.value); return K.every(k => v.includes(k)); });
      return sel ? [...sel.options].map(o => o.value) : [];
    }, STRATEGIES);
    r.check('the strategy selector offers every strategy', options.length === STRATEGIES.length, JSON.stringify(options));
    const seen = [];
    for (const v of options) {
      await s.page.evaluate(val => {
        const sel = [...document.querySelectorAll('select')].find(x => [...x.options].some(o => o.value === val));
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, val);
        sel.dispatchEvent(new Event('change', { bubbles: true }));
      }, v);
      await sleep(500);
      seen.push(await bodyText(s.page));
    }
    r.check('each strategy renders a distinct explanation',
            options.length > 1 && new Set(seen).size === options.length, `${new Set(seen).size} distinct`);
    r.check('no page reload occurs', reloads === 0, `${reloads} navigations`);
    await s.ctx.close();
  }

  // ── owned retrieval HTTP fixtures; no backend writes/model calls ───────────
  r.section('effective retrieval UI boundaries');
  {
    const s = await session(browser, BASE, 'engineer');
    const name = 'OwnedRetrievalBrowserFixture';
    const row = { name, object_count: 10, index_type: 'hnsw', distance_metric: 'cosine', hnsw_config: { ef: 72, efConstruction: 160, maxConnections: 32 } };
    let lists = 0, failRefresh = false;
    const saves = [];
    await s.page.setRequestInterception(true);
    s.page.on('request', async request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/collections') {
        lists++;
        return request.respond({ status: lists === 1 || failRefresh ? 500 : 200, contentType: 'application/json', body: JSON.stringify(lists === 1 || failRefresh ? { error: { message: 'Synthetic index read failure.' } } : { collections: [row] }) });
      }
      if (path === '/api/retrieval/config/' + name) {
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collection: name, retrieval_mode: 'flat', top_k: 5, alpha: 0.25, ef: 96, response_format: 'engineer', is_default: false }) });
      }
      if (path === '/api/retrieval/config' && request.method() === 'POST') {
        const body = JSON.parse(request.postData()); saves.push(body);
        return request.respond({ status: 201, contentType: 'application/json', body: JSON.stringify({ ...body, is_default: false }) });
      }
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/retrieval', { waitUntil: 'networkidle2' }); await sleep(300);
      r.check('initial metadata failure displays its read warning', /Could not read the current physical index/.test(await bodyText(s.page)));
      r.check('initial metadata failure settles the pending read instead of leaving it stuck', !/Reading index details…/.test(await bodyText(s.page)) && /Index details are unavailable for this collection\./.test(await bodyText(s.page)));
      await clickByText(s.page, 'Refresh index details'); await sleep(500);
      const refreshed = await bodyText(s.page);
      r.check('successful refresh reports backend settings and clears initial warning', /ef: 72/.test(refreshed) && /efConstruction: 160/.test(refreshed) && /maxConnections: 32/.test(refreshed) && !/Could not read/.test(refreshed));
      r.check('three query methods replace inactive build controls and show legacy ef warning', await s.page.evaluate(() => document.querySelectorAll('input[name=mode]').length === 3 && document.querySelectorAll('input[type=range]').length === 1 && document.querySelector('input[value=hnsw]').checked && document.body.innerText.includes('legacy saved ef override (96) is inactive')));
      for (const limit of [1, 50]) {
        await s.page.evaluate(value => { const input = document.querySelector('input[type=range]'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, String(value)); input.dispatchEvent(new Event('input', { bubbles: true })); }, limit);
        await sleep(100); await clickByText(s.page, 'Save for this collection'); await sleep(300);
        r.check('Top-K ' + limit + ' is selected and sent when saving', saves.at(-1)?.top_k === limit && (await bodyText(s.page)).includes('Top-K Results: ' + limit));
      }
      r.check('saving normalizes legacy vector alias and clears inactive ef without changing observed index', saves.length === 2 && saves.every(save => save.retrieval_mode === 'hnsw' && save.ef === null) && /ef: 72/.test(await bodyText(s.page)));
      failRefresh = true;
      await clickByText(s.page, 'Refresh index details'); await sleep(300);
      r.check('failed refresh keeps prior physical details with an explicit warning', /displayed details are from the prior read/.test(await bodyText(s.page)) && /ef: 72/.test(await bodyText(s.page)));
      r.check('retrieval fixture causes no React page errors', !s.errors.some(error => error.startsWith('pageerror:')));
    } finally { await s.ctx.close(); }
  }
  for (const lateFailure of [false, true]) {
    const s = await session(browser, BASE, 'engineer');
    let initial, count = 0;
    await s.page.setRequestInterception(true);
    s.page.on('request', async request => {
      if (new URL(request.url()).pathname === '/api/collections') {
        count++;
        if (count === 1) { initial = request; return; }
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collections: [{ name: 'OwnedLatestIndexFixture', object_count: 0, index_type: 'hnsw', distance_metric: 'cosine', hnsw_config: { ef: 191, efConstruction: 170, maxConnections: 40 } }] }) });
      }
      if (new URL(request.url()).pathname.startsWith('/api/retrieval/config/')) return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collection: 'OwnedLatestIndexFixture', retrieval_mode: 'hnsw', top_k: 5, alpha: 0.75, ef: null, response_format: 'engineer', is_default: true }) });
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/retrieval', { waitUntil: 'domcontentloaded' }); await sleep(300);
      if (!initial) throw new Error('Initial metadata request was not observed');
      if (!lateFailure) {
        const pending = await bodyText(s.page);
        r.check('pending initial read says it is reading, not that details are unavailable', pending.includes('Reading index details…') && !/Index details are unavailable/.test(pending));
      }
      await clickByText(s.page, 'Refresh index details'); await sleep(300);
      const freshVisible = /ef: 191/.test(await bodyText(s.page));
      await initial.respond({ status: lateFailure ? 500 : 200, contentType: 'application/json', body: JSON.stringify(lateFailure ? { error: { message: 'Synthetic obsolete failure.' } } : { collections: [{ name: 'OwnedLatestIndexFixture', object_count: 0, index_type: 'flat', distance_metric: 'dot', hnsw_config: null }] }) });
      await sleep(300);
      const after = await bodyText(s.page);
      r.check('late initial ' + (lateFailure ? 'failure' : 'success') + ' cannot replace refreshed index state', freshVisible && /ef: 191/.test(after) && !/Could not read|Synthetic obsolete failure/.test(after));
    } finally { await s.ctx.close(); }
  }

  // ── Q&A page shares the accurate query-method label ─────────────────────
  r.section('Q&A accurate method label');
  {
    const s = await session(browser, BASE, 'engineer');
    const name = 'OwnedQaLabelFixture';
    await s.page.setRequestInterception(true);
    s.page.on('request', async request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/collections') {
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collections: [{ name, object_count: 4, index_type: 'flat', distance_metric: 'cosine', hnsw_config: null }] }) });
      }
      if (path === '/api/retrieval/config/' + name) {
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collection: name, retrieval_mode: 'flat', top_k: 5, alpha: 0.75, ef: null, response_format: 'engineer', is_default: false }) });
      }
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/qa', { waitUntil: 'networkidle2' }); await sleep(700);
      const labels = await s.page.evaluate(() => [...document.querySelectorAll('select[disabled] option')].map(o => o.textContent));
      r.check('Q&A shows the same "Vector — existing index" label for a saved flat alias', labels.includes('Vector — existing index') && !labels.includes('flat'), JSON.stringify(labels));
    } finally { await s.ctx.close(); }
  }

  // ── delete confirmation ────────────────────────────────────────────────────
  r.section('§10.4 delete confirmation');
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.goto(BASE + '/collections', { waitUntil: 'networkidle2' }); await sleep(2200);
    const opened = await s.page.evaluate(() => {
      const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim() === 'Delete');
      if (!b) return false; b.click(); return true;
    });
    if (!opened) {
      r.skip('delete confirmation', 'no collection present to delete');
    } else {
      await sleep(700);
      const state = await s.page.evaluate(() => {
        const inputs = [...document.querySelectorAll('input')].filter(i => !i.type || i.type === 'text');
        // the modal's confirm button is the solid red one; the row link is not
        const btn = [...document.querySelectorAll('button')]
          .find(b => b.textContent.trim() === 'Delete' && b.className.includes('bg-red-600'));
        return { inputs: inputs.length, disabled: btn ? btn.disabled : null };
      });
      r.check('the modal asks for the name to be typed', state.inputs > 0, JSON.stringify(state));
      r.check('confirm is disabled until it matches', state.disabled === true, JSON.stringify(state));
      const before = s.api.filter(x => x.method === 'DELETE').length;
      await s.page.evaluate(() => {
        const el = [...document.querySelectorAll('input')].find(i => !i.type || i.type === 'text');
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, 'not-the-name');
        el.dispatchEvent(new Event('input', { bubbles: true }));
        const btn = [...document.querySelectorAll('button')]
          .find(b => b.textContent.trim() === 'Delete' && b.className.includes('bg-red-600'));
        if (btn && !btn.disabled) btn.click();
      });
      await sleep(900);
      r.check('a wrong name sends no DELETE',
              s.api.filter(x => x.method === 'DELETE').length === before);

      // A refused delete (409 while a job runs, #40) is shown in the dialog. The
      // page-level error line sits behind the overlay, where it read as nothing.
      // The DELETE is answered here, so no collection is touched.
      const busyMessage = "An ingest job is running for this collection ('Owned', job 0wned40). Delete the collection after the job finishes.";
      await s.page.setRequestInterception(true);
      s.page.on('request', request => {
        if (request.method() === 'DELETE' && new URL(request.url()).pathname.startsWith('/api/collections/')) {
          return request.respond({ status: 409, contentType: 'application/json', body: JSON.stringify({ error: { code: 'COLLECTION_BUSY', message: busyMessage, detail: { job_kind: 'ingest', job_id: '0wned40' } } }) });
        }
        return request.continue();
      });
      const target = await s.page.evaluate(() => {
        const el = [...document.querySelectorAll('input')].find(i => !i.type || i.type === 'text');
        const name = el.placeholder;
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, name);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        return name;
      });
      await sleep(200);
      const deletes = s.api.filter(x => x.method === 'DELETE').length;
      await s.page.evaluate(() => {
        const btn = [...document.querySelectorAll('button')]
          .find(b => b.textContent.trim() === 'Delete' && b.className.includes('bg-red-600'));
        if (btn && !btn.disabled) btn.click();
      });
      await sleep(900);
      const refused = await s.page.evaluate(() => {
        const dialog = [...document.querySelectorAll('h2')].find(h => h.textContent.trim() === 'Delete Collection');
        const box = dialog && dialog.parentElement;
        const alert = box && box.querySelector('[role=alert]');
        return { open: !!dialog, alert: alert ? alert.textContent : null };
      });
      r.check('a refused delete sends one DELETE', s.api.filter(x => x.method === 'DELETE').length === deletes + 1);
      r.check('a refused delete keeps the dialog open and shows the message in it',
              refused.open && refused.alert === busyMessage, JSON.stringify(refused));
      const listed = await s.page.evaluate(t => [...document.querySelectorAll('tbody td')].some(td => td.textContent.trim() === t), target);
      r.check('the refused collection is still listed', listed, target);
      await clickByText(s.page, 'Cancel'); await sleep(200);
      await s.page.evaluate(() => {
        const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim() === 'Delete');
        if (b) b.click();
      });
      await sleep(300);
      r.check('cancelling clears the message for the next attempt',
              await s.page.evaluate(() => !document.querySelector('[role=alert]')));
    }
    await s.ctx.close();
  }

  // ── refused creates and failed collection lists (#379) ───────────────────
  // A refused create went to the page-level error line behind the modal's
  // overlay, so it looked like nothing happened, and a failed GET /collections
  // was swallowed, so an outage looked like "no collections". The POSTs and the
  // failing lists are answered here, so no collection is created.
  r.section('refused creates and failed collection lists (#379)');
  {
    const LIST_FAIL = 'Synthetic list failure (#379).';
    const LIST_MESSAGE = 'Could not load the collections: ' + LIST_FAIL;
    const EXISTS = "Collection 'VfyRefused379' already exists.";
    const listFailure = { status: 503, contentType: 'application/json', body: JSON.stringify({ error: { code: 'SERVICE_UNAVAILABLE', message: LIST_FAIL, detail: null } }) };
    const refusal = { status: 409, contentType: 'application/json', body: JSON.stringify({ error: { code: 'COLLECTION_EXISTS', message: EXISTS, detail: null } }) };
    const accepted = { status: 201, contentType: 'application/json', body: JSON.stringify({ name: 'VfyRefused379', status: 'created' }) };
    // Each alert's text without its buttons: the Q&A and Gold Standard alerts
    // hold a Retry button (#575), and the message is what is checked here.
    const alerts = page => page.evaluate(() => [...document.querySelectorAll('[role=alert]')].map(a => {
      const c = a.cloneNode(true);
      c.querySelectorAll('button').forEach(b => b.remove());
      return c.textContent.trim();
    }));
    // The New Collection modal, and the alert inside it, if any.
    const modal = page => page.evaluate(() => {
      const h = [...document.querySelectorAll('h2')].find(x => x.textContent.trim() === 'New Collection');
      const box = h && h.parentElement;
      const alert = box && box.querySelector('[role=alert]');
      return { open: !!h, alert: alert ? alert.textContent.trim() : null };
    });
    // Answers GET and POST /api/collections as the test's current modes say.
    async function stub(s) {
      const mode = { list: 'pass', post: 'refuse' };
      await s.page.setRequestInterception(true);
      s.page.on('request', request => {
        if (new URL(request.url()).pathname !== '/api/collections') return request.continue();
        if (request.method() === 'GET' && mode.list === 'fail') return request.respond(listFailure);
        if (request.method() === 'POST') return request.respond(mode.post === 'refuse' ? refusal : accepted);
        return request.continue();
      });
      return mode;
    }
    const posts = s => s.api.filter(x => x.method === 'POST' && x.url === '/api/collections').length;

    // A failed list on each page that loads one.
    for (const path of ['/collections', '/import', '/qa', '/goldstandard']) {
      const s = await session(browser, BASE, 'engineer');
      try {
        const mode = await stub(s);
        mode.list = 'fail';
        await s.page.goto(BASE + path, { waitUntil: 'networkidle2' }); await sleep(1500);
        const shown = await alerts(s.page);
        r.check(`${path}: a failed collection list is shown as an alert`, shown.includes(LIST_MESSAGE), JSON.stringify(shown));
        r.check(`${path}: a failed collection list causes no React page errors`, !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
      } finally { await s.ctx.close(); }
    }

    // Collections page: a refused create, then a successful one, which also
    // reloads the list and clears the failed-list message.
    {
      const s = await session(browser, BASE, 'engineer');
      try {
        const mode = await stub(s);
        mode.list = 'fail';
        await s.page.goto(BASE + '/collections', { waitUntil: 'networkidle2' }); await sleep(1500);
        await clickByText(s.page, '+ New Collection'); await sleep(300);
        await setValue(s.page, "() => document.querySelector('input[placeholder=Name]')", 'VfyRefused379');
        const before = posts(s);
        await clickByText(s.page, 'Create'); await sleep(900);
        const refused = await modal(s.page);
        r.check('Collections: a refused create sends one POST', posts(s) === before + 1);
        r.check('Collections: a refused create keeps the modal open and shows the message in it',
                refused.open && refused.alert === EXISTS, JSON.stringify(refused));
        await clickByText(s.page, 'Cancel'); await sleep(200);
        await clickByText(s.page, '+ New Collection'); await sleep(300);
        const reopened = await modal(s.page);
        r.check('Collections: cancelling clears the message for the next attempt', reopened.open && reopened.alert === null, JSON.stringify(reopened));
        await clickByText(s.page, 'Create'); await sleep(900);
        mode.post = 'accept'; mode.list = 'pass';
        await clickByText(s.page, 'Create'); await sleep(1500);
        const done = await modal(s.page);
        r.check('Collections: a successful create closes the modal', !done.open, JSON.stringify(done));
        const after = await alerts(s.page);
        r.check('Collections: the next successful list clears the failed-list message', !after.includes(LIST_MESSAGE), JSON.stringify(after));
        await clickByText(s.page, '+ New Collection'); await sleep(300);
        const fresh = await modal(s.page);
        r.check('Collections: a successful create clears the message for the next attempt', fresh.open && fresh.alert === null, JSON.stringify(fresh));
        r.check('Collections create fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
      } finally { await s.ctx.close(); }
    }

    // Import page "+ New": a refused create, then a successful one whose list
    // reload fails, which is a list error, not a refused create. The new
    // collection stays selected and shown in the selector (#430).
    {
      const s = await session(browser, BASE, 'engineer');
      try {
        const mode = await stub(s);
        await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
        await clickByText(s.page, '+ New'); await sleep(300);
        await setValue(s.page, "() => document.querySelector('input[placeholder=\"Collection name\"]')", 'VfyRefused379');
        const before = posts(s);
        await clickByText(s.page, 'Create'); await sleep(900);
        const refused = await modal(s.page);
        r.check('Import: a refused create sends one POST', posts(s) === before + 1);
        r.check('Import: a refused create keeps the modal open and shows the message in it',
                refused.open && refused.alert === EXISTS, JSON.stringify(refused));
        await clickByText(s.page, 'Cancel'); await sleep(200);
        await clickByText(s.page, '+ New'); await sleep(300);
        const reopened = await modal(s.page);
        r.check('Import: cancelling clears the message for the next attempt', reopened.open && reopened.alert === null, JSON.stringify(reopened));
        await setValue(s.page, "() => document.querySelector('input[placeholder=\"Collection name\"]')", 'VfyRefused379');
        await clickByText(s.page, 'Create'); await sleep(900);
        mode.post = 'accept'; mode.list = 'fail';
        await clickByText(s.page, 'Create'); await sleep(1500);
        const done = await modal(s.page);
        const after = await alerts(s.page);
        r.check('Import: a successful create closes the modal even when the list reload fails', !done.open, JSON.stringify(done));
        r.check('Import: a failed reload after a create is shown as a failed list', after.includes(LIST_MESSAGE), JSON.stringify(after));
        const selected = await s.page.evaluate(() => {
          const label = [...document.querySelectorAll('label')].find(x => x.textContent.trim() === 'Collection');
          const select = label && label.parentElement.querySelector('select');
          return select ? { value: select.value, shown: select.selectedIndex >= 0 ? select.options[select.selectedIndex].text : null } : null;
        });
        r.check('Import: a create whose list reload fails leaves the new collection selected and shown (#430)',
                !!selected && selected.value === 'VfyRefused379' && selected.shown === 'VfyRefused379', JSON.stringify(selected));
        await clickByText(s.page, '+ New'); await sleep(300);
        const fresh = await modal(s.page);
        r.check('Import: a successful create clears the message for the next attempt', fresh.open && fresh.alert === null, JSON.stringify(fresh));
        r.check('Import create fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
      } finally { await s.ctx.close(); }
    }
  }

  // ── retrying a failed collection list (#575) ─────────────────────────────
  // The Q&A and Gold Standard pages load the collection list once on opening;
  // the failed-list alert's Retry loads it again. A successful Retry clears the
  // message and selects the first collection only if none is chosen, so a
  // collection chosen on the Retrieval page stays selected on Q&A. On a freshly
  // opened page the first Retry fails again, with another reason, so the alert
  // must show that reason with its Retry button before the next Retry succeeds
  // (#593). The list and the retrieval settings are answered here, so the cases
  // don't depend on the stack's collections and create nothing.
  r.section('retrying a failed collection list (#575)');
  {
    const FAIL = 'Synthetic list failure (#575).';
    const MESSAGE = 'Could not load the collections: ' + FAIL;
    // A Retry that fails again shows its own reason, which only that Retry's
    // error handler can put in the alert (#593).
    const FAIL_AGAIN = 'Synthetic list failure on Retry (#593).';
    const MESSAGE_AGAIN = 'Could not load the collections: ' + FAIL_AGAIN;
    const FIRST = 'VfyRetry575A', SECOND = 'VfyRetry575B';
    const info = name => ({ name, object_count: 0, index_type: 'hnsw', distance_metric: 'cosine', created_at: null, hnsw_config: null });
    const failed503 = message => ({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: { code: 'SERVICE_UNAVAILABLE', message, detail: null } }) });
    const failure = failed503(FAIL), failureAgain = failed503(FAIL_AGAIN);
    const listed = { status: 200, contentType: 'application/json', body: JSON.stringify({ collections: [info(FIRST), info(SECOND)] }) };
    // Answers GET /api/collections as mode.list says, and the retrieval settings.
    // While mode.hold is set, the list request is kept in mode.held, unanswered.
    async function stub(s) {
      const mode = { list: 'pass', hold: false, held: [] };
      await s.page.setRequestInterception(true);
      s.page.on('request', request => {
        const path = new URL(request.url()).pathname;
        if (request.method() === 'GET' && path === '/api/collections' && mode.hold) { mode.held.push(request); return; }
        if (request.method() === 'GET' && path === '/api/collections') return request.respond(mode.list === 'fail' ? failure : mode.list === 'fail-again' ? failureAgain : listed);
        if (request.method() === 'GET' && path.startsWith('/api/retrieval/config/')) {
          const name = decodeURIComponent(path.split('/').pop());
          return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collection: name, retrieval_mode: 'hnsw', top_k: 5, alpha: 0.75, ef: null, response_format: 'engineer', is_default: true }) });
        }
        return request.continue();
      });
      return mode;
    }
    const lists = s => s.api.filter(x => x.method === 'GET' && x.url === '/api/collections').length;
    // The failed-list alert, if shown, and whether it holds a Retry button.
    const listAlert = (page, message = MESSAGE) => page.evaluate(m => {
      for (const a of document.querySelectorAll('[role=alert]')) {
        const c = a.cloneNode(true);
        c.querySelectorAll('button').forEach(b => b.remove());
        if (c.textContent.trim() === m) return { retry: [...a.querySelectorAll('button')].some(b => b.textContent.trim() === 'Retry') };
      }
      return null;
    }, message);
    const retryShown = page => page.evaluate(() => [...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Retry'));
    // The collection selector: on Q&A (and Retrieval) the first select, on Gold
    // Standard the one next to the Collection label.
    const selection = (page, gold) => page.evaluate(g => {
      let select = document.querySelector('select');
      if (g) {
        const label = [...document.querySelectorAll('label')].find(x => x.textContent.trim() === 'Collection');
        select = label && label.parentElement.querySelector('select');
      }
      return select ? { value: select.value, options: [...select.options].map(o => o.value) } : null;
    }, gold);
    const noPageErrors = (s, name) => r.check(`${name}: the Retry cases cause no React page errors`, !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));

    // A fresh page with nothing chosen: a Retry that fails again keeps the alert
    // and its Retry button (#593), and a later Retry selects the first collection.
    // The "Retry that fails again" check also passes on the UI before #594: it
    // covers existing behaviour and is no regression test for #593. It fails if
    // the catch keeps the first reason.
    // No case checks that Gold Standard keeps a collection already chosen before
    // a Retry (#593): its collection is page-local, starts empty and is set only
    // by this list load and by the selector, which has no options while the list
    // has failed, so that state can't be reached through the page.
    for (const [name, path, gold] of [['Q&A', '/qa', false], ['Gold Standard', '/goldstandard', true]]) {
      const s = await session(browser, BASE, 'engineer');
      try {
        const mode = await stub(s);
        mode.list = 'fail';
        await s.page.goto(BASE + path, { waitUntil: 'networkidle2' }); await sleep(1500);
        const failed = await listAlert(s.page);
        r.check(`${name}: the failed-list alert has a Retry button (#575)`, !!failed && failed.retry, JSON.stringify(failed));
        mode.list = 'fail-again';
        await clickByText(s.page, 'Retry'); await sleep(1200);
        const again = await listAlert(s.page, MESSAGE_AGAIN);
        r.check(`${name}: a Retry that fails again shows the new reason and keeps the Retry button (#593)`, !!again && again.retry, JSON.stringify(again));
        const before = lists(s);
        mode.list = 'pass';
        await clickByText(s.page, 'Retry'); await sleep(1200);
        r.check(`${name}: Retry loads the collection list again`, lists(s) === before + 1, `${lists(s) - before} more`);
        const after = await listAlert(s.page);
        r.check(`${name}: a successful Retry clears the message and the Retry button`, after === null && !(await retryShown(s.page)), JSON.stringify(after));
        const sel = await selection(s.page, gold);
        r.check(`${name}: a successful Retry with nothing chosen selects the first collection`,
                !!sel && sel.value === FIRST && sel.options.join() === [FIRST, SECOND].join(), JSON.stringify(sel));
        noPageErrors(s, name);
      } finally { await s.ctx.close(); }
    }

    // Q&A with a collection chosen on the Retrieval page: the client-side
    // navigation keeps the choice, and a successful Retry keeps it selected.
    {
      const s = await session(browser, BASE, 'engineer');
      try {
        const mode = await stub(s);
        await s.page.goto(BASE + '/retrieval', { waitUntil: 'networkidle2' }); await sleep(1500);
        await setValue(s.page, "() => document.querySelector('select')", SECOND); await sleep(500);
        mode.list = 'fail';
        await clickByText(s.page, 'Q&A'); await sleep(1500);
        const failed = await listAlert(s.page);
        r.check('Q&A after Retrieval: the failed-list alert has a Retry button (#575)', !!failed && failed.retry, JSON.stringify(failed));
        mode.list = 'pass';
        await clickByText(s.page, 'Retry'); await sleep(1200);
        const after = await listAlert(s.page);
        r.check('Q&A after Retrieval: a successful Retry clears the message', after === null, JSON.stringify(after));
        const sel = await selection(s.page, false);
        r.check('Q&A after Retrieval: a successful Retry keeps the collection chosen on the Retrieval page',
                !!sel && sel.value === SECOND, JSON.stringify(sel));
        noPageErrors(s, 'Q&A after Retrieval');
      } finally { await s.ctx.close(); }
    }

    // A Retry still in flight when the user leaves Q&A and picks a collection on
    // the Retrieval page must not select the first collection over that choice
    // (#593): the list load reads the selection when the list arrives.
    {
      const s = await session(browser, BASE, 'engineer');
      try {
        const mode = await stub(s);
        mode.list = 'fail';
        await s.page.goto(BASE + '/qa', { waitUntil: 'networkidle2' }); await sleep(1500);
        mode.list = 'pass'; mode.hold = true;
        await clickByText(s.page, 'Retry'); await sleep(500);
        r.check('Q&A in-flight Retry: the Retry request is held', mode.held.length === 1, `${mode.held.length} held`);
        mode.hold = false;
        await chooseFromMenu(s.page, 'tune', 'Retrieval'); await sleep(1500);
        await setValue(s.page, "() => document.querySelector('select')", SECOND); await sleep(500);
        for (const h of mode.held) h.respond(listed);
        await sleep(1000);
        await clickByText(s.page, 'Q&A'); await sleep(1500);
        const sel = await selection(s.page, false);
        r.check('Q&A in-flight Retry: a collection picked on Retrieval meanwhile is not replaced by the first one (#593)',
                !!sel && sel.value === SECOND, JSON.stringify(sel));
        noPageErrors(s, 'Q&A in-flight Retry');
      } finally { await s.ctx.close(); }
    }
  }

  // ── the created name as stored (#372) ──────────────────────────────────────
  // Weaviate capitalises a collection's first letter, and the list shows that
  // name. The Import page selected the typed name, which matched no option, so
  // React showed the first option instead while uploads went to the typed name.
  // /api/collections is answered here, the list with a decoy first, so that
  // fallback can't pass the check; nothing is created on the stack.
  r.section('the created name as stored (#372)');
  {
    const TYPED = 'vfySpelling372', STORED = 'VfySpelling372', DECOY = 'VfyDecoy372';
    const info = name => ({ name, object_count: 0, index_type: 'hnsw', distance_metric: 'cosine', created_at: null, hnsw_config: null });
    const s = await session(browser, BASE, 'engineer');
    try {
      await s.page.setRequestInterception(true);
      let created = false;
      s.page.on('request', request => {
        if (new URL(request.url()).pathname !== '/api/collections') return request.continue();
        if (request.method() === 'POST') {
          created = true;
          return request.respond({ status: 201, contentType: 'application/json', body: JSON.stringify({ name: STORED, status: 'created' }) });
        }
        const list = created ? [info(DECOY), info(STORED)] : [info(DECOY)];
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collections: list }) });
      });
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      await clickByText(s.page, '+ New'); await sleep(300);
      await setValue(s.page, "() => document.querySelector('input[placeholder=\"Collection name\"]')", TYPED);
      await clickByText(s.page, 'Create'); await sleep(1500);
      const selected = await s.page.evaluate(() => {
        const label = [...document.querySelectorAll('label')].find(x => x.textContent.trim() === 'Collection');
        const select = label && label.parentElement.querySelector('select');
        return select ? { value: select.value, options: [...select.options].map(o => o.value) } : null;
      });
      r.check('Import: after "+ New", the selector holds the created collection as stored',
              !!selected && selected.value === STORED, JSON.stringify(selected));
      r.check('Import stored-name fixture causes no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
    } finally { await s.ctx.close(); }
  }

  // ── upload size limit ──────────────────────────────────────────────────────
  // The Import page refuses a selection over the proxy's limit before sending.
  // The file is sparse: it reports 513 MB but occupies no disk, and the check
  // must stop it before the browser ever reads it. See issue #21.
  r.section('upload size limit');
  {
    const fs = require('fs');
    const big = '/tmp/vfy-oversize-upload.txt';
    fs.closeSync(fs.openSync(big, 'w'));
    fs.truncateSync(big, 513 * 1024 * 1024);
    const s = await session(browser, BASE, 'developer');
    await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
    const hint = await bodyText(s.page);
    r.check('the drop zone states the upload limit', hint.includes('up to 512 MB per upload'));
    const input = await s.page.$('#file-input');
    await input.uploadFile(big);
    await sleep(500);
    const posts = () => s.api.filter(x => x.method === 'POST' && x.url.includes('/ingest/upload')).length;
    const before = posts();
    const clicked = await clickByText(s.page, 'Start Ingest');
    await sleep(900);
    const text = await bodyText(s.page);
    r.check('an oversize selection is refused with the limit named',
            clicked && text.includes('one upload can be at most 512 MB'),
            clicked ? text.slice(0, 160) : 'Start Ingest button not found');
    r.check('an oversize selection sends no upload', posts() === before);
    r.check('no console errors on the import page', s.errors.length === 0, s.errors.slice(0, 2).join(' | '));
    fs.unlinkSync(big);
    await s.ctx.close();
  }

  // ── import file types (#291) ───────────────────────────────────────────────
  // The picker offers JSON Lines, plain and gzipped, and subtitles (#1108), and the hint names them.
  r.section('import file types');
  {
    const s = await session(browser, BASE, 'developer');
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const accept = await s.page.evaluate(() => {
        const input = document.querySelector('#file-input');
        return input ? input.getAttribute('accept') : null;
      });
      r.check('the file picker accepts .jsonl, .jsonl.gz, .srt and .vtt',
              accept === '.pdf,.docx,.txt,.md,.csv,.json,.jsonl,.jsonl.gz,.srt,.vtt,.zip', String(accept));
      const hint = await bodyText(s.page);
      r.check('the drop zone hint names JSONL, SRT and VTT among the types',
              hint.includes('PDF, DOCX, TXT, MD, CSV, JSON, JSONL, SRT, VTT, ZIP · up to 512 MB per upload'),
              hint.slice(0, 200));
    } finally {
      await s.ctx.close();
    }
  }

  // ── corpus preparation rules (#615) ────────────────────────────────────────
  // The Import page offers the rules as a download: a static file of the UI
  // build, served through the proxy. test_corpus_rules.py checks its limits.
  r.section('corpus preparation rules');
  {
    const s = await session(browser, BASE, 'developer');
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const link = await s.page.evaluate(() => {
        const a = [...document.querySelectorAll('a')]
          .find(x => x.textContent.trim() === 'Download corpus preparation rules (.md)');
        return a ? { path: new URL(a.href).pathname, download: a.getAttribute('download') } : null;
      });
      r.check('the Import page links to the corpus preparation rules as a download',
              !!link && link.path === '/corpus-preparation-rules.md'
                && link.download === 'corpus-preparation-rules.md', JSON.stringify(link));
      const served = await s.page.evaluate(async () => {
        const response = await fetch('/corpus-preparation-rules.md');
        return { status: response.status, start: (await response.text()).slice(0, 60) };
      });
      r.check('the rules file is served as markdown through the proxy',
              served.status === 200 && served.start.startsWith('# Preparing files for rag-docker ingest\n'),
              JSON.stringify(served));
    } finally {
      await s.ctx.close();
    }
  }

  // ── import errors (#290) ───────────────────────────────────────────────────
  // A truncated ZIP once ended in a plain-text 500 that the page could only
  // show as "HTTP 500", and a failing status poll was ignored.
  r.section('import error messages');
  {
    const fs = require('fs');
    const truncated = '/tmp/vfy-truncated.zip';
    // A local file header and nothing after it: no central directory.
    fs.writeFileSync(truncated, Buffer.concat([Buffer.from('PK\x03\x04', 'latin1'), Buffer.alloc(64, 0x61)]));
    const s = await session(browser, BASE, 'developer');
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const input = await s.page.$('#file-input');
      await input.uploadFile(truncated);
      await sleep(300);
      const clicked = await clickByText(s.page, 'Start Ingest');
      await sleep(2500);
      const text = await bodyText(s.page);
      r.check("a truncated ZIP shows the API's message, not HTTP 500",
              clicked && text.includes("is damaged and can't be read") && !text.includes('HTTP 500'),
              clicked ? text.slice(0, 200) : 'Start Ingest button not found');
    } finally {
      fs.unlinkSync(truncated);
      await s.ctx.close();
    }
  }
  {
    const fs = require('fs');
    const small = '/tmp/vfy-poll.txt';
    fs.writeFileSync(small, 'Polling fixture.\n');
    const s = await session(browser, BASE, 'developer');
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/ingest/upload' && request.method() === 'POST')
        return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: 'vfypoll1', status: 'queued', files_queued: 1, collection: 'x' }) });
      if (path === '/api/ingest/job/vfypoll1')
        return request.respond({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: { code: 'X', message: 'Synthetic status failure.', detail: null } }) });
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const input = await s.page.$('#file-input');
      await input.uploadFile(small);
      await sleep(300);
      const clicked = await clickByText(s.page, 'Start Ingest');
      await sleep(4500);
      const text = await bodyText(s.page);
      r.check('a failing status poll is shown, not ignored',
              clicked && text.includes("Could not check the import's progress: Synthetic status failure."),
              clicked ? text.slice(0, 200) : 'Start Ingest button not found');
      r.check('import error fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')));
    } finally {
      fs.unlinkSync(small);
      await s.ctx.close();
    }
  }
  // A poll error is cleared by a new ingest and by the next successful poll
  // (#298). Job A's polls always fail; job B's first poll fails, then it
  // completes. Polls run every 3 s.
  {
    const fs = require('fs');
    const small = '/tmp/vfy-poll-clear.txt';
    fs.writeFileSync(small, 'Polling fixture.\n');
    const s = await session(browser, BASE, 'developer');
    const failure = JSON.stringify({ error: { code: 'X', message: 'Synthetic status failure.', detail: null } });
    let uploads = 0, pollsB = 0;
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/ingest/upload' && request.method() === 'POST') {
        uploads += 1;
        const job = uploads === 1 ? 'vfyclrA' : 'vfyclrB';
        return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: job, status: 'queued', files_queued: 1, collection: 'x' }) });
      }
      if (path === '/api/ingest/job/vfyclrA')
        return request.respond({ status: 500, contentType: 'application/json', body: failure });
      if (path === '/api/ingest/job/vfyclrB') {
        pollsB += 1;
        if (pollsB === 1) return request.respond({ status: 500, contentType: 'application/json', body: failure });
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: 'vfyclrB', status: 'completed', files_total: 1, files_completed: 1, files_failed: 0, chunks_stored: 2, chunks_replaced: 0, errors: [], skipped: [] }) });
      }
      return request.continue();
    });
    const shown = text => text.includes("Could not check the import's progress: Synthetic status failure.");
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const input = await s.page.$('#file-input');
      await input.uploadFile(small);
      await sleep(300);
      const first = await clickByText(s.page, 'Start Ingest');
      await sleep(4500);                       // job A's first poll has failed
      const before = shown(await bodyText(s.page));
      const second = await clickByText(s.page, 'Start Ingest');
      await sleep(1000);                       // job B accepted, not yet polled
      const afterNew = await bodyText(s.page);
      r.check('a new ingest clears a poll error',
              first && second && before && uploads === 2 && !shown(afterNew),
              `clicked=${first},${second} shown-before=${before} uploads=${uploads} after: ${afterNew.slice(0, 160)}`);
      await sleep(2700);                       // job B's first poll has failed
      const failedAgain = shown(await bodyText(s.page));
      await sleep(3000);                       // job B's second poll has succeeded
      const afterPoll = await bodyText(s.page);
      r.check('the next successful poll clears a poll error',
              failedAgain && pollsB >= 2 && !shown(afterPoll),
              `shown-after-B's-first-poll=${failedAgain} B-polls=${pollsB} after: ${afterPoll.slice(0, 160)}`);
    } finally {
      fs.unlinkSync(small);
      await s.ctx.close();
    }
  }

  // ── import job feedback (#394) ─────────────────────────────────────────────
  // The job ID was never shown, nothing appeared until the first poll 3 s
  // after the upload was accepted, and "Start Ingest" with no collection
  // selected did nothing. The collection list, the upload and the polls are
  // stubbed: the first poll fails, later ones answer a running job.
  r.section('import job feedback (#394)');
  {
    const fs = require('fs');
    const small = '/tmp/vfy-job-feedback.txt';
    fs.writeFileSync(small, 'Job feedback fixture.\n');
    const jobId = 'vfyjob394';
    const QUEUED = 'Waiting for the first progress update queued';
    const NO_COLLECTION = 'Choose a collection to import into first. Use + New to create one.';
    const POLL_FAIL = "Could not check the import's progress: Synthetic status failure.";
    const polls = s => s.api.filter(x => x.method === 'GET' && x.url === '/api/ingest/job/' + jobId).length;
    const uploads = s => s.api.filter(x => x.method === 'POST' && x.url === '/api/ingest/upload').length;
    async function stub(s, names) {
      let answered = 0;
      const list = names.map(name => ({ name, object_count: 0, index_type: 'hnsw', distance_metric: 'cosine', created_at: null }));
      await s.page.setRequestInterception(true);
      s.page.on('request', request => {
        const path = new URL(request.url()).pathname;
        if (path === '/api/collections' && request.method() === 'GET')
          return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collections: list }) });
        if (path === '/api/ingest/upload' && request.method() === 'POST')
          return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, status: 'queued', files_queued: 1, collection: 'VfyJob394' }) });
        if (path === '/api/ingest/job/' + jobId) {
          answered += 1;
          if (answered === 1)
            return request.respond({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: { code: 'X', message: 'Synthetic status failure.', detail: null } }) });
          return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, status: 'running', files_total: 1, files_completed: 0, files_failed: 0, chunks_stored: 0, errors: [], skipped: [] }) });
        }
        return request.continue();
      });
    }
    try {
      {
        const s = await session(browser, BASE, 'developer');
        try {
          await stub(s, ['VfyJob394']);
          await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
          const input = await s.page.$('#file-input');
          await input.uploadFile(small);
          await sleep(300);
          const clicked = await clickByText(s.page, 'Start Ingest');
          await sleep(1000);                     // accepted, not yet polled
          const accepted = await bodyText(s.page);
          r.check('the job ID and a queued panel show as soon as the upload is accepted, before any poll',
                  clicked && uploads(s) === 1 && polls(s) === 0 && accepted.includes('Job ID: ' + jobId) && accepted.includes(QUEUED),
                  `clicked=${clicked} uploads=${uploads(s)} polls=${polls(s)} text: ${accepted.slice(0, 240)}`);
          await sleep(3500);                     // the first poll has failed
          const failed = await bodyText(s.page);
          r.check('a failed first poll keeps the job ID and the queued panel, with the poll error',
                  polls(s) === 1 && failed.includes('Job ID: ' + jobId) && failed.includes(QUEUED) && failed.includes(POLL_FAIL),
                  `polls=${polls(s)} text: ${failed.slice(0, 300)}`);
          await sleep(3000);                     // the second poll has answered
          const running = await bodyText(s.page);
          r.check('the first answered poll replaces the queued panel with progress, and the job ID stays',
                  polls(s) >= 2 && running.includes('Files: 0/1') && running.includes('running') &&
                  !running.includes('Waiting for the first progress update') && running.includes('Job ID: ' + jobId),
                  `polls=${polls(s)} text: ${running.slice(0, 300)}`);
          r.check('import job feedback fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
        } finally { await s.ctx.close(); }
      }
      {
        const s = await session(browser, BASE, 'developer');
        try {
          await stub(s, []);
          await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
          const input = await s.page.$('#file-input');
          await input.uploadFile(small);
          await sleep(300);
          const clicked = await clickByText(s.page, 'Start Ingest');
          await sleep(900);
          const text = await bodyText(s.page);
          r.check('"Start Ingest" with no collection selected says so and sends no upload',
                  clicked && uploads(s) === 0 && text.includes(NO_COLLECTION),
                  `clicked=${clicked} uploads=${uploads(s)} text: ${text.slice(0, 240)}`);
          r.check('the no-collection fixture causes no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
        } finally { await s.ctx.close(); }
      }
      // The job ID lifecycle of SPECIFICATIONS.md §7.4 (#458): it stays shown
      // after the job ends, an upload the API refuses leaves it as it was, and a
      // later accepted upload replaces it. Uploads answer job A, a refusal, then
      // job B; A's polls answer a completed job.
      {
        const JOB_A = 'vfyjob458a', JOB_B = 'vfyjob458b';
        const REFUSAL = 'Synthetic upload refusal.';
        const pollsA = s => s.api.filter(x => x.method === 'GET' && x.url === '/api/ingest/job/' + JOB_A).length;
        const s = await session(browser, BASE, 'developer');
        try {
          let sent = 0;
          const list = [{ name: 'VfyJob458', object_count: 0, index_type: 'hnsw', distance_metric: 'cosine', created_at: null }];
          const job = (id, status, done, stored) => JSON.stringify({ job_id: id, status, files_total: 1, files_completed: done, files_failed: 0, chunks_stored: stored, errors: [], skipped: [] });
          await s.page.setRequestInterception(true);
          s.page.on('request', request => {
            const path = new URL(request.url()).pathname;
            if (path === '/api/collections' && request.method() === 'GET')
              return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ collections: list }) });
            if (path === '/api/ingest/upload' && request.method() === 'POST') {
              sent += 1;
              if (sent === 2)
                return request.respond({ status: 400, contentType: 'application/json', body: JSON.stringify({ error: { code: 'X', message: REFUSAL, detail: null } }) });
              return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: sent === 1 ? JOB_A : JOB_B, status: 'queued', files_queued: 1, collection: 'VfyJob458' }) });
            }
            if (path === '/api/ingest/job/' + JOB_A)
              return request.respond({ status: 200, contentType: 'application/json', body: job(JOB_A, 'completed', 1, 2) });
            if (path === '/api/ingest/job/' + JOB_B)
              return request.respond({ status: 200, contentType: 'application/json', body: job(JOB_B, 'running', 0, 0) });
            return request.continue();
          });
          await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
          const input = await s.page.$('#file-input');
          await input.uploadFile(small);
          await sleep(300);
          const first = await clickByText(s.page, 'Start Ingest');
          // A's first poll answers completed; on a timeout the check below reports the page.
          await s.page.waitForFunction(() => {
            const text = (document.querySelector('#root')?.innerText || '').replace(/\s+/g, ' ');   // as bodyText reads it
            return text.includes('Files: 1/1') && text.includes('completed');
          }, { timeout: 15000 }).catch(() => {});
          const ended = await bodyText(s.page);
          r.check('the job ID stays shown after the job ends',
                  first && uploads(s) === 1 && pollsA(s) >= 1 && ended.includes('Files: 1/1') && ended.includes('completed') &&
                  ended.includes('Job ID: ' + JOB_A),
                  `clicked=${first} uploads=${uploads(s)} polls=${pollsA(s)} text: ${ended.slice(0, 300)}`);
          const second = await clickByText(s.page, 'Start Ingest');
          await sleep(1000);                     // the upload has been refused
          const refused = await bodyText(s.page);
          r.check('an upload the API refuses leaves the job ID unchanged',
                  second && uploads(s) === 2 && refused.includes(REFUSAL) && refused.includes('Job ID: ' + JOB_A),
                  `clicked=${second} uploads=${uploads(s)} text: ${refused.slice(0, 300)}`);
          const third = await clickByText(s.page, 'Start Ingest');
          await sleep(1000);                     // job B accepted, not yet polled
          const replaced = await bodyText(s.page);
          r.check('a later accepted upload replaces the job ID',
                  third && uploads(s) === 3 && replaced.includes('Job ID: ' + JOB_B) && !replaced.includes(JOB_A),
                  `clicked=${third} uploads=${uploads(s)} text: ${replaced.slice(0, 300)}`);
          r.check('the job ID lifecycle fixture causes no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
        } finally { await s.ctx.close(); }
      }
    } finally {
      fs.unlinkSync(small);
    }
  }

  // ── re-ingest progress (#22) ───────────────────────────────────────────────
  // The progress panel reports replaced chunks, and the skipped heading no
  // longer claims every skip is an unsupported type: a later file with the
  // same name in one upload is skipped too. Job responses are stubbed.
  r.section('re-ingest progress');
  for (const [replaced, label] of [[3, 'Replaced 3 chunks from a previous version'], [1, 'Replaced 1 chunk from a previous version'], [0, null]]) {
    const fs = require('fs');
    const small = '/tmp/vfy-reingest.txt';
    fs.writeFileSync(small, 'Re-ingest fixture.\n');
    const jobId = 'vfyrein' + replaced;
    const skippedEntry = "u.zip:a/r.txt (replaced by r.txt later in this upload, same name 'a/r.txt')";
    // A file over the per-file limits is stored as parts and listed in `split` (#621).
    const splitEntry = "big.jsonl: split into 2 parts, stored as 'big.jsonl (part 1)' to 'big.jsonl (part 2)'";
    const split = replaced === 3 ? [splitEntry] : [];
    const s = await session(browser, BASE, 'developer');
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/ingest/upload' && request.method() === 'POST')
        return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, status: 'queued', files_queued: 1, collection: 'x' }) });
      if (path === '/api/ingest/job/' + jobId)
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, status: 'completed', files_total: 1, files_completed: 1, files_failed: 0, chunks_stored: 2, errors: [], skipped: [skippedEntry], chunks_replaced: replaced, split }) });
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const input = await s.page.$('#file-input');
      await input.uploadFile(small);
      await sleep(300);
      const clicked = await clickByText(s.page, 'Start Ingest');
      await sleep(4500);
      const text = await bodyText(s.page);
      if (label) {
        r.check(`chunks_replaced=${replaced} is shown as "${label}"`, clicked && text.includes(label),
                clicked ? text.slice(0, 240) : 'Start Ingest button not found');
      } else {
        r.check('chunks_replaced=0 shows no replacement line', clicked && text.includes('Chunks stored: 2') && !text.includes('Replaced '),
                clicked ? text.slice(0, 240) : 'Start Ingest button not found');
        r.check('the skipped heading is a plain "1 file skipped:" with the entry\'s own reason',
                text.includes('1 file skipped:') && !text.includes('not a supported type:') && text.includes(skippedEntry),
                text.slice(0, 300));
      }
      if (replaced === 3)
        r.check('a split file is listed under "1 file split into parts:" with its part names (#621)',
                text.includes('1 file split into parts:') && text.includes(splitEntry), text.slice(0, 400));
      if (replaced === 0)
        r.check('an empty split list shows no split heading (#621)', clicked && !text.includes('split into parts'),
                text.slice(0, 300));
      r.check(`re-ingest progress fixture (${replaced}) causes no React page errors`, !s.errors.some(e => e.startsWith('pageerror:')));
    } finally {
      fs.unlinkSync(small);
      await s.ctx.close();
    }
  }

  // ── ingest write counts and a delete in progress (#302) ──────────────────
  // The progress panel shows submitted, accepted and stored chunks only when
  // they differ; a clean job and an older record without the counts look as
  // before. An upload refused while its collection is being deleted shows the
  // API's message. Responses are stubbed.
  r.section('ingest write counts');
  const countCases = [
    ['differing counts', { chunks_submitted: 10, chunks_accepted: 10, chunks_stored: 0, status: 'failed', files_completed: 0, files_failed: 1 }, 'Submitted 10 · accepted 10 · stored 0'],
    ['equal counts', { chunks_submitted: 2, chunks_accepted: 2, chunks_stored: 2, status: 'completed', files_completed: 1, files_failed: 0 }, null],
    ['a record without the counts', { chunks_stored: 5, status: 'completed', files_completed: 1, files_failed: 0 }, null],
  ];
  for (const [label, fields, line] of countCases) {
    const fs = require('fs');
    const small = '/tmp/vfy-counts.txt';
    fs.writeFileSync(small, 'Write counts fixture.\n');
    const jobId = 'vfycnt' + countCases.findIndex(c => c[0] === label);
    const s = await session(browser, BASE, 'developer');
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/ingest/upload' && request.method() === 'POST')
        return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, status: 'queued', files_queued: 1, collection: 'x' }) });
      if (path === '/api/ingest/job/' + jobId)
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, files_total: 1, errors: [], skipped: [], chunks_replaced: 0, ...fields }) });
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const input = await s.page.$('#file-input');
      await input.uploadFile(small);
      await sleep(300);
      const clicked = await clickByText(s.page, 'Start Ingest');
      await sleep(4500);
      const text = await bodyText(s.page);
      if (line) {
        r.check(`${label}: the panel shows "${line}"`, clicked && text.includes(line),
                clicked ? text.slice(0, 240) : 'Start Ingest button not found');
      } else {
        r.check(`${label}: the panel shows no submitted/accepted line`,
                clicked && text.includes(`Chunks stored: ${fields.chunks_stored}`) && !text.includes('Submitted '),
                clicked ? text.slice(0, 240) : 'Start Ingest button not found');
      }
      r.check(`write counts fixture (${label}) causes no React page errors`, !s.errors.some(e => e.startsWith('pageerror:')));
    } finally {
      fs.unlinkSync(small);
      await s.ctx.close();
    }
  }
  {
    const fs = require('fs');
    const small = '/tmp/vfy-deleting.txt';
    fs.writeFileSync(small, 'Deleting fixture.\n');
    const message = "Collection 'VfyGone' is being deleted. Start the job again once the delete finishes; the collection must be created again first.";
    const s = await session(browser, BASE, 'developer');
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/ingest/upload' && request.method() === 'POST')
        return request.respond({ status: 409, contentType: 'application/json', body: JSON.stringify({ error: { code: 'COLLECTION_DELETING', message, detail: { collection: 'VfyGone' } } }) });
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
      const input = await s.page.$('#file-input');
      await input.uploadFile(small);
      await sleep(300);
      const clicked = await clickByText(s.page, 'Start Ingest');
      await sleep(1500);
      const text = await bodyText(s.page);
      r.check('an upload refused with 409 COLLECTION_DELETING shows its message', clicked && text.includes(message),
              clicked ? text.slice(0, 300) : 'Start Ingest button not found');
    } finally {
      fs.unlinkSync(small);
      await s.ctx.close();
    }
  }

  // ── ingest time estimate (#614) ─────────────────────────────────────────────
  // While a job runs, the progress panel shows the measured rate and the time
  // left ("No estimate yet" before any measurement, "At least ..." when more
  // work may follow) and each file's chunk count; a finished job keeps the
  // per-file counts only. Responses are stubbed.
  r.section('ingest time estimate');
  {
    const fp = (file, chunks, stored, extra) => ({ file, chunks, chunks_stored: stored, characters: chunks * 100,
      characters_stored: stored * 100, chunked: true, failed: false, seconds_left: null, ...extra });
    const estimateCases = [
      ['no rate yet', { status: 'running', files_total: 3, files_completed: 0, files_failed: 0, chunks_stored: 0,
        file_progress: [fp('a.txt', 10, 0, { chunked: false })], files_not_chunked: 2,
        rate_characters_per_second: null, seconds_left: null, seconds_left_is_minimum: true },
        ['No estimate yet', 'a.txt', '10 chunks so far · 0 stored'], ['Embedding rate', 'At least ', 'About ']],
      ['a measured rate', { status: 'running', files_total: 2, files_completed: 1, files_failed: 0, chunks_stored: 15,
        file_progress: [fp('a.txt', 5, 5, { seconds_left: 0 }), fp('b.txt', 20, 10, { seconds_left: 1800 })], files_not_chunked: 0,
        rate_characters_per_second: 500, seconds_left: 5400, seconds_left_is_minimum: false },
        ['Embedding rate: 500 characters/s', 'About 1 h 30 min left', '5 chunks · 5 stored · done',
         '20 chunks · 10 stored · about 30 min left'], ['No estimate yet', 'At least ']],
      ['files not reached', { status: 'running', files_total: 3, files_completed: 0, files_failed: 0, chunks_stored: 0,
        file_progress: [fp('a.txt', 12, 0, { seconds_left: 120 })], files_not_chunked: 2,
        rate_characters_per_second: 500, seconds_left: 120, seconds_left_is_minimum: true },
        ['At least 2 min left (2 files not chunked yet)', 'about 2 min left'], ['No estimate yet', 'About 2 min']],
      ['a split file with more parts', { status: 'running', files_total: 1, files_completed: 0, files_failed: 0, chunks_stored: 40,
        file_progress: [fp('big.jsonl', 50, 40, { chunked: false, seconds_left: 30 })], files_not_chunked: 0,
        rate_characters_per_second: 500, seconds_left: 30, seconds_left_is_minimum: true },
        ['At least under a minute left (more parts may follow)', '50 chunks so far · 40 stored · under a minute left'],
        ['No estimate yet', 'about under a minute']],
      // Under a minute reads without "about" (#896).
      ['under a minute left', { status: 'running', files_total: 1, files_completed: 0, files_failed: 0, chunks_stored: 10,
        file_progress: [fp('a.txt', 12, 10, { seconds_left: 20 })], files_not_chunked: 0,
        rate_characters_per_second: 500, seconds_left: 20, seconds_left_is_minimum: false },
        ['Under a minute left', '12 chunks · 10 stored · under a minute left'],
        ['About under a minute', 'about under a minute', 'At least ', 'No estimate yet']],
      ['a finished job', { status: 'partial', files_total: 5, files_completed: 4, files_failed: 1, chunks_stored: 3,
        file_progress: [fp('bad.txt', 4, 0, { chunked: false, failed: true }), fp('good.txt', 3, 3)], file_progress_omitted: 3,
        files_not_chunked: 0, rate_characters_per_second: null, seconds_left: null, seconds_left_is_minimum: false },
        ['3 earlier files not shown', '4 chunks so far · failed', '3 chunks · 3 stored · done'],
        ['No estimate yet', 'Embedding rate', 'At least ', 'About ']],
    ];
    for (const [label, fields, present, absent] of estimateCases) {
      const fs = require('fs');
      const small = '/tmp/vfy-estimate.txt';
      fs.writeFileSync(small, 'Estimate fixture.\n');
      const jobId = 'vfyest' + estimateCases.findIndex(c => c[0] === label);
      const s = await session(browser, BASE, 'developer');
      await s.page.setRequestInterception(true);
      s.page.on('request', request => {
        const path = new URL(request.url()).pathname;
        if (path === '/api/ingest/upload' && request.method() === 'POST')
          return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, status: 'queued', files_queued: 1, collection: 'x' }) });
        if (path === '/api/ingest/job/' + jobId)
          return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: jobId, errors: [], skipped: [], chunks_replaced: 0, split: [], ...fields }) });
        return request.continue();
      });
      try {
        await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
        const input = await s.page.$('#file-input');
        await input.uploadFile(small);
        await sleep(300);
        const clicked = await clickByText(s.page, 'Start Ingest');
        await sleep(4500);
        const text = await bodyText(s.page);
        const missing = present.filter(t => !text.includes(t));
        const extra = absent.filter(t => text.includes(t));
        r.check(`${label}: the panel shows ${present.map(t => `"${t}"`).join(', ')} and not ${absent.map(t => `"${t}"`).join(', ')} (#614)`,
                clicked && missing.length === 0 && extra.length === 0,
                clicked ? `missing ${JSON.stringify(missing)} unexpected ${JSON.stringify(extra)}: ${text.slice(0, 400)}` : 'Start Ingest button not found');
        r.check(`estimate fixture (${label}) causes no React page errors`, !s.errors.some(e => e.startsWith('pageerror:')));
      } finally {
        fs.unlinkSync(small);
        await s.ctx.close();
      }
    }
  }

  // ── health dashboard ───────────────────────────────────────────────────────
  r.section('§10.4 health dashboard');
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.goto(BASE + '/health', { waitUntil: 'networkidle2' }); await sleep(2500);
    const body = await bodyText(s.page);
    const latencies = body.match(/\d+\s*ms/g) || [];
    r.check('per-service latency is shown', latencies.length >= 3, latencies.slice(0, 5).join(' '));
    // Services are labelled by role and model, not by the word "Ollama".
    for (const want of ['Weaviate', 'LLM', 'Embed']) {
      r.check(`the dashboard names ${want}`, new RegExp(want, 'i').test(body));
    }
    if (process.env.RAG_SKIP_SLOW === '1') {
      r.skip('30s auto-refresh', 'needs a 70s observation window');
    } else {
      const t0 = Date.now(); s.api.length = 0;
      await sleep(70000);
      const hits = s.api.filter(x => x.url.includes('/health')).map(x => Math.round((x.at - t0) / 1000));
      const gaps = hits.slice(1).map((v, i) => v - hits[i]);
      r.check('the dashboard refreshes on its own', hits.length >= 2, `polled at t+${hits.join('s, t+')}s`);
      r.check('the interval is about 30s', gaps.length > 0 && gaps.every(g => g >= 25 && g <= 35), `gaps: ${gaps.join(', ')}s`);
    }
    r.check('no console errors on the health page', s.errors.length === 0, s.errors.slice(0, 2).join(' | '));
    await s.ctx.close();
  }

  // ── degraded and unreachable health (#375) ─────────────────────────────────
  // /health/details answers 503 with its per-service body when a dependency is down. The
  // page must show that body, red for the failing service, keep loading the
  // latency metrics, and say so when health can't be read at all. Each load is
  // driven by hand through the captured 30s refresh, with the answers stubbed.
  r.section('degraded and unreachable health (#375)');
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.evaluateOnNewDocument(() => {
      const original = window.setInterval;
      window.setInterval = (fn, delay, ...args) => {
        if (delay === 30000) { window.__ownedHealthRefresh = fn; return 45002; }
        return original(fn, delay, ...args);
      };
    });
    const service = (status, latency_ms, model) => model ? { status, latency_ms, model } : { status, latency_ms };
    const healthBody = (status, embed) => ({
      status,
      services: {
        weaviate: service('ok', 11),
        ollama: { llm: service('ok', 22, 'phi3.5'), build_llm: service('ok', 22, 'phi3.5'), embed: service(embed, 33, 'nomic-embed-text'), same_model: true },
      },
      resources: { memory: { status: 'ok', allocated_gb: 11.67, recommended_minimum_gb: 12.0 } },
    });
    const proxyPage = code => `<html><head><title>${code}</title></head><body><center><h1>${code}</h1></center><hr><center>nginx</center></body></html>`;
    const metricsBody = n => ({
      total_records: n,
      retrieval_latency: { p50: 10, p95: 20, p99: 30 },
      llm_latency: { p50: 100, p95: 200, p99: 300 },
      total_latency: { p50: 110, p95: 220, p99: 330 },
      history: Array.from({ length: n }, (_, i) => ({ timestamp: new Date(Date.UTC(2026, 9, 1, 0, 0, i)).toISOString(), collection: 'OwnedFixture', retrieval_mode: 'hybrid', retrieval_ms: 10, llm_ms: 100, total_ms: 110 })),
    });
    let mode = 'degraded', loads = 0;
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path === '/api/health/details') {
        if (mode === 'refused') return request.abort('connectionrefused');
        if (mode === 'proxy502') return request.respond({ status: 502, contentType: 'text/html', body: proxyPage('502 Bad Gateway') });
        if (mode === 'html503') return request.respond({ status: 503, contentType: 'text/html', body: proxyPage('503 Service Temporarily Unavailable') });
        const degraded = mode === 'degraded';
        return request.respond({ status: degraded ? 503 : 200, contentType: 'application/json', body: JSON.stringify(healthBody(degraded ? 'degraded' : 'ok', degraded ? 'error' : 'ok')) });
      }
      if (path === '/api/metrics/latency') {
        loads++;
        return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(metricsBody(loads)) });
      }
      return request.continue();
    });
    // Each service card's label and dot colour; the latency tiles have no dot.
    const cards = () => s.page.evaluate(() => [...document.querySelectorAll('span.rounded-full.w-2')].map(dot => ({
      label: (dot.parentElement.textContent || '').trim(),
      red: dot.classList.contains('bg-red-500'), green: dot.classList.contains('bg-green-500'),
    })));
    const colours = list => list.map(c => `${c.label}=${c.red ? 'red' : c.green ? 'green' : '?'}`).join(', ');
    const healthAlert = text => (text.match(/Service health could not be read:.{0,80}/) || [''])[0];
    const refresh = async next => { mode = next; await s.page.evaluate(() => window.__ownedHealthRefresh()); await sleep(700); };
    const metricsShown = (text, n) => text.includes(`Latency Trends (${n} queries in ring buffer)`);
    try {
      await s.page.goto(BASE + '/health', { waitUntil: 'networkidle2' }); await sleep(700);
      let text = await bodyText(s.page), list = await cards();
      const by = label => list.find(c => c.label.startsWith(label)) || {};
      r.check('a degraded 503 shows the failing service red', list.length === 3 && by('Embed').red, colours(list));
      r.check('a degraded 503 shows the services that are ok green', by('Weaviate').green && by('LLM').green, colours(list));
      r.check('a degraded 503 shows each service latency', ['11ms', '22ms', '33ms'].every(ms => text.includes(ms)), text.slice(0, 200));
      r.check('a degraded 503 is not reported as unreadable', !healthAlert(text), healthAlert(text));
      r.check('latency metrics load while health answers 503', metricsShown(text, 1), text.slice(0, 300));

      await refresh('ok'); list = await cards(); text = await bodyText(s.page);
      r.check('a 200 shows every service green', list.length === 3 && list.every(c => c.green), colours(list));

      await refresh('proxy502'); list = await cards(); text = await bodyText(s.page);
      r.check('an API down behind the proxy (502) shows a message',
              /Service health could not be read: The API is not responding/.test(text), text.slice(0, 300));
      r.check('a failed health load removes the earlier green cards', list.length === 0, colours(list));
      r.check('latency metrics load while the health call fails', metricsShown(text, 3), text.slice(0, 300));

      await refresh('ok'); list = await cards(); text = await bodyText(s.page);
      r.check('the next good health load clears the message and shows the cards',
              !healthAlert(text) && list.length === 3 && list.every(c => c.green), healthAlert(text) || colours(list));

      await refresh('refused'); list = await cards(); text = await bodyText(s.page);
      r.check('an unreachable API shows a message',
              /Service health could not be read: The API could not be reached/.test(text), text.slice(0, 300));
      r.check('an unreachable API shows no service cards', list.length === 0, colours(list));
      r.check('latency metrics load while the API is unreachable for health', metricsShown(text, 5), text.slice(0, 300));

      await refresh('html503'); list = await cards(); text = await bodyText(s.page);
      r.check('a 503 without a health body shows a message, not cards',
              /Service health could not be read: HTTP 503/.test(text) && list.length === 0, text.slice(0, 300));
      r.check('degraded and unreachable health cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')),
              s.errors.filter(e => e.startsWith('pageerror:')).slice(0, 2).join(' | '));
    } finally { await s.ctx.close(); }
  }

  // ── owned session-recovery diagnostic HTTP fixtures ───────────────────────
  r.section('session recovery diagnostics');
  for (const failure of [false, true]) {
    const s = await session(browser, BASE, 'engineer');
    await s.page.setRequestInterception(true);
    s.page.on('request', async request => {
      if (new URL(request.url()).pathname === '/api/goldstandard/diagnostics') {
        return request.respond({ status: failure ? 503 : 200, contentType: 'application/json', body: JSON.stringify(failure ? { error: { message: 'Synthetic diagnostic read failure' } } : { issues: [{ filename: 'gs_ownedfixture.json', code: 'SESSION_READ_FAILED', message: 'Owned unreadable snapshot preserved.' }] }) });
      }
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/health', { waitUntil: 'networkidle2' }); await sleep(500);
      const text = await bodyText(s.page);
      if (failure) {
        r.check('diagnostic refresh failure is visible', /Session recovery diagnostics could not be refreshed/.test(text));
      } else {
        r.check('retained-session recovery warning is visible on Health', /Evaluation session recovery needs attention/.test(text));
        r.check('recovery warning exposes filename, code and preservation message', /gs_ownedfixture.json/.test(text) && /SESSION_READ_FAILED/.test(text) && /Owned unreadable snapshot preserved/.test(text));
      }
      r.check('diagnostic ' + (failure ? 'failure' : 'warning') + ' does not cause React page errors', !s.errors.some(error => error.startsWith('pageerror:')));
    } finally { await s.ctx.close(); }
  }

  // Controlled refresh timing exercises visible pending, failure and ordering.
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.evaluateOnNewDocument(() => {
      const original = window.setInterval;
      window.setInterval = (fn, delay, ...args) => {
        if (delay === 30000) { window.__ownedHealthRefresh = fn; return 45001; }
        return original(fn, delay, ...args);
      };
    });
    const pending = [];
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      if (new URL(request.url()).pathname === '/api/goldstandard/diagnostics') pending.push(request);
      else request.continue();
    });
    const next = async () => {
      for (let i = 0; i < 100 && !pending.length; i++) await sleep(50);
      if (!pending.length) throw new Error('Owned diagnostic refresh did not arrive');
      return pending.shift();
    };
    const respond = (request, filename, status = 200) => request.respond({ status, contentType: 'application/json', body: JSON.stringify(status === 200 ? { issues: [{ filename, code: 'SESSION_READ_FAILED', message: 'Owned retained result.' }] } : { error: { message: 'Owned refresh failure' } }) });
    const refresh = () => s.page.evaluate(() => window.__ownedHealthRefresh());
    try {
      await s.page.goto(BASE + '/health', { waitUntil: 'domcontentloaded' });
      const initial = await next(); await sleep(150);
      r.check('initial diagnostic pending state is visible', /Refreshing session recovery diagnostics/.test(await bodyText(s.page)));
      await respond(initial, 'gs_previousfixture.json'); await sleep(250);
      await refresh(); const failed = await next(); await sleep(100);
      let text = await bodyText(s.page);
      r.check('pending refresh labels retained diagnostics as previous results', /Previous evaluation session recovery results/.test(text) && /gs_previousfixture.json/.test(text));
      await respond(failed, '', 503); await sleep(250); text = await bodyText(s.page);
      r.check('failed refresh removes old current-issue claims and clears pending state', /could not be refreshed/.test(text) && !/gs_previousfixture.json|Refreshing session recovery diagnostics/.test(text));
      await refresh(); const recovered = await next(); await respond(recovered, 'gs_currentfixture.json'); await sleep(250); text = await bodyText(s.page);
      r.check('successful refresh clears the error and pending indicators', /gs_currentfixture.json/.test(text) && !/could not be refreshed|Refreshing session recovery diagnostics/.test(text));
      await refresh(); const older = await next(); await refresh(); const newer = await next();
      await respond(newer, 'gs_latestfixture.json'); await sleep(200);
      await respond(older, '', 503); await sleep(250); text = await bodyText(s.page);
      r.check('late failed response cannot overwrite newer diagnostic success', /gs_latestfixture.json/.test(text) && !/could not be refreshed/.test(text));
      await refresh(); const olderSuccess = await next(); await refresh(); const newerSuccess = await next();
      await respond(newerSuccess, 'gs_finalfixture.json'); await sleep(150);
      await respond(olderSuccess, 'gs_stalefixture.json'); await sleep(250); text = await bodyText(s.page);
      r.check('late successful response cannot replace newer diagnostic results', /gs_finalfixture.json/.test(text) && !/gs_stalefixture.json/.test(text));
      r.check('refresh error and timing fixtures do not cause React page errors', !s.errors.some(error => error.startsWith('pageerror:')));
    } finally { await s.ctx.close(); }
  }

  // Imported identities are exposed through the existing visible job notes.
  r.section('imported session lookup IDs');
  {
    const s = await session(browser, BASE, 'engineer');
    const filename = 'ragpkg-owned-session.tar.gz';
    const sourceId = 'gs_460abcde', localId = 'gs_460abcdf';
    const submissions = [];
    await s.page.setRequestInterception(true);
    s.page.on('request', request => {
      const path = new URL(request.url()).pathname;
      let body;
      if (path === '/api/packages') body = { packages: [{ filename, size_bytes: 100, collection: 'OwnedOriginal', chunk_count: 1, fidelity: 'chunks-only', created_at: '2026-09-28T00:00:00Z', readable: true }] };
      else if (path === '/api/import' && request.method() === 'POST') {
        submissions.push(JSON.parse(request.postData()));
        return request.respond({ status: 202, contentType: 'application/json', body: JSON.stringify({ job_id: 'owned-identity-job', status: 'queued', filename }) });
      } else if (path === '/api/import/job/owned-identity-job') body = { job_id: 'owned-identity-job', status: 'completed', filename, on_conflict: 'rename', collection: 'OwnedImported', original_collection: 'OwnedOriginal', chunks_written: 1, fidelity: 'chunks-only', renamed: true, notes: ["evaluation session '" + sourceId + "' restored as local '" + localId + "' for 'OwnedImported'"], restored_sessions: [{ source_session_id: sourceId, session_id: localId, collection: 'OwnedImported' }], error: null, error_code: null, error_detail: null };
      if (body) return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
      return request.continue();
    });
    try {
      await s.page.goto(BASE + '/transfer', { waitUntil: 'networkidle2' }); await sleep(250);
      await s.page.evaluate(value => {
        const selector = [...document.querySelectorAll('select')].find(el => [...el.options].some(option => option.value === value));
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(selector, value);
        selector.dispatchEvent(new Event('change', { bubbles: true }));
        document.querySelector('input[name="conflict"][value="rename"]').click();
      }, filename);
      await s.page.evaluate(() => [...document.querySelectorAll('button')].find(button => button.textContent.trim() === 'Import').click()); await sleep(600);
      const text = await bodyText(s.page);
      r.check('rename import submits selected package and explicit policy', submissions.length === 1 && submissions[0].filename === filename && submissions[0].on_conflict === 'rename');
      r.check('completed import displays original and allocated session IDs for lookup', text.includes(sourceId) && text.includes(localId) && text.includes('OwnedImported'));
      r.check('import identity notes do not cause React page errors', !s.errors.some(error => error.startsWith('pageerror:')));
    } finally { await s.ctx.close(); }
  }

  // ── transfer help page ─────────────────────────────────────────────────────
  r.section('transfer help page');
  {
    const s = await session(browser, BASE, 'engineer');
    await s.page.goto(BASE + '/help/transfer', { waitUntil: 'networkidle2' }); await sleep(2500);
    const info = await s.page.evaluate(() => {
      const h1 = document.querySelector('h1');
      const p = document.querySelector('article p');
      return {
        chars: (document.querySelector('#root')?.innerText || '').length,
        headings: [...document.querySelectorAll('h2')].map(e => e.textContent.trim()),
        tables: document.querySelectorAll('table').length,
        h1Size: h1 ? parseFloat(getComputedStyle(h1).fontSize) : 0,
        pSize: p ? parseFloat(getComputedStyle(p).fontSize) : 0,
      };
    });
    r.check('the help page renders substantive content', info.chars > 3000, `${info.chars} chars`);
    r.check('markdown tables render', info.tables >= 3, `${info.tables} tables`);
    r.check('headings are styled (typography plugin present)', info.h1Size > info.pSize,
            `h1=${info.h1Size}px p=${info.pSize}px`);
    for (const want of ['Where packages live', 'Naming', 'What a package contains',
                        'Fidelity', 'embedding model rule', 'name collision', 'Tuning after import']) {
      r.check(`§10 topic covered: ${want}`,
              info.headings.some(h => h.toLowerCase().includes(want.toLowerCase())),
              info.headings.join(' | ').slice(0, 80));
    }
    r.check('no console errors on the help page', s.errors.length === 0, s.errors.slice(0, 2).join(' | '));
    await s.ctx.close();
  }

  // ── running and recent jobs (#617) ────────────────────────────────────────
  // Each page lists the caller's running and recent jobs, read from the API when
  // the page opens, and opens the newest by itself; leaving the page and coming
  // back finds the job again. The first check uses the real API; the rest stub
  // the lists and lookups so states and timing are fixed.
  r.section('running and recent jobs (#617)');
  {
    const fs = require('fs');
    const crypto = require('crypto');
    const json = body => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    const now = Date.now();
    const at = secondsAgo => new Date(now - secondsAgo * 1000).toISOString();
    const opened = page => page.evaluate(() =>
      [...document.querySelectorAll('section[aria-label="Running and recent jobs"] button[aria-current="true"]')]
        .map(b => b.innerText.replace(/\s+/g, ' ').trim()));
    const rows = page => page.evaluate(() =>
      [...document.querySelectorAll('section[aria-label="Running and recent jobs"] li button')]
        .map(b => b.innerText.replace(/\s+/g, ' ').trim()));
    const clickRowAt = (page, n) => page.evaluate(i => {
      const b = document.querySelectorAll('section[aria-label="Running and recent jobs"] li button')[i];
      if (!b) return false; b.click(); return true;
    }, n);
    const clickRow = (page, text) => page.evaluate(t => {
      const b = [...document.querySelectorAll('section[aria-label="Running and recent jobs"] li button')]
        .find(x => x.innerText.includes(t));
      if (!b) return false; b.click(); return true;
    }, text);
    const leaveAndReturn = async (page, path) => {
      await page.goto(BASE + '/qa', { waitUntil: 'networkidle2' }); await sleep(500);
      await page.goto(BASE + path, { waitUntil: 'networkidle2' }); await sleep(1500);
    };

    // Import, real API: start an ingest, leave at once, come back.
    {
      const small = '/tmp/vfy-jobs-617.txt';
      fs.writeFileSync(small, 'A note for the running and recent jobs check.\n'.repeat(20));
      const s = await session(browser, BASE, 'developer');
      try {
        const name = await s.page.evaluate(async n => {
          const res = await fetch('/api/collections', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: n, index_type: 'hnsw', distance_metric: 'cosine' }) });
          return res.ok ? (await res.json()).name : null;
        }, 'VfyUiJobs' + crypto.randomBytes(3).toString('hex'));
        await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
        await setValue(s.page, `() => [...document.querySelectorAll('select')].find(x => [...x.options].some(o => o.value === ${JSON.stringify(name)}))`, name);
        const input = await s.page.$('#file-input');
        await input.uploadFile(small);
        await sleep(300);
        // The job ID from the upload's answer: the page may already show an
        // earlier job it opened by itself.
        const accepted = s.page.waitForResponse(res => new URL(res.url()).pathname === '/api/ingest/upload', { timeout: 30000 })
          .then(res => res.json()).catch(() => ({}));
        const clicked = await clickByText(s.page, 'Start Ingest');
        const jobId = (await accepted).job_id;
        await leaveAndReturn(s.page, '/import');
        const back = await bodyText(s.page);
        const open = await opened(s.page);
        r.check('Import: an ingest started, the page left and opened again, is listed and opened by itself',
          !!name && clicked && !!jobId && back.includes('Job ID: ' + jobId) && open.length === 1 && open[0].includes(name)
            && open[0].startsWith('Ingest'),
          `name=${name} clicked=${clicked} job=${jobId} open=${JSON.stringify(open)} text: ${back.slice(0, 200)}`);
        await s.page.waitForFunction(() => /Files: 1\/1/.test(document.body.innerText) &&
          [...document.querySelectorAll('span')].some(x => x.textContent.trim() === 'completed'), { timeout: 180000 }).catch(() => {});
        const done = await bodyText(s.page);
        r.check('Import: the job found again shows its result once it has finished',
          done.includes('Job ID: ' + jobId) && done.includes('Files: 1/1') && /completed/.test(done), done.slice(0, 300));
        r.check('Import: nothing about jobs is kept in browser storage',
          await s.page.evaluate(() => sessionStorage.length === 0 && localStorage.length === 0));
      } finally { await s.ctx.close(); fs.unlinkSync(small); }
    }

    // Import, stubbed: a running job and a finished one; the running one opens,
    // survives leaving the page, then ends; clicking the other switches.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        let finished = false;
        const job = (id, status, done) => ({ job_id: id, status, files_total: 2, files_completed: done, files_failed: 0,
          chunks_stored: done * 3, errors: [], skipped: [] });
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/ingest/jobs') return request.respond(json({ jobs: [
            { ...job('vfy617a', finished ? 'completed' : 'running', finished ? 2 : 1), collection: 'StubRunning617', files: ['a.txt', 'b.txt'],
              owner: { name: 'vfy-developer', kind: 'user' }, created_at: at(60), finished_at: finished ? at(1) : null },
            { ...job('vfy617b', 'completed', 2), collection: 'StubFinished617', files: ['c.txt'],
              owner: { name: 'vfy-developer', kind: 'user' }, created_at: at(3600), finished_at: at(3500) }] }));
          if (path === '/api/ingest/job/vfy617a') return request.respond(json(job('vfy617a', finished ? 'completed' : 'running', finished ? 2 : 1)));
          if (path === '/api/ingest/job/vfy617b') return request.respond(json(job('vfy617b', 'completed', 2)));
          return request.continue();
        });
        await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
        const listed = await rows(s.page);
        r.check('Import: the list shows kind, collection, status, progress and start time for each job',
          listed.length === 2 && /^Ingest StubRunning617 running 1\/2 files Started /.test(listed[0])
            && /^Ingest StubFinished617 completed 2\/2 files Started /.test(listed[1]), JSON.stringify(listed));
        r.check('Import: the newest running job opens by itself',
          (await opened(s.page)).join() .includes('StubRunning617') && (await bodyText(s.page)).includes('Job ID: vfy617a'));
        r.check('Import: a Developer sees no owner column',
          await s.page.evaluate(() => document.querySelectorAll('.job-owner').length === 0));
        await leaveAndReturn(s.page, '/import');
        r.check('Import: after leaving and coming back the running job is open again',
          (await bodyText(s.page)).includes('Job ID: vfy617a') && (await opened(s.page)).join().includes('StubRunning617'));
        finished = true;
        await sleep(4000);
        const ended = await bodyText(s.page);
        r.check('Import: its result shows once it has finished', ended.includes('Files: 2/2') && ended.includes('Job ID: vfy617a'), ended.slice(0, 300));
        const clicked = await clickRow(s.page, 'StubFinished617');
        await sleep(300);
        r.check('Import: clicking another row switches to that job',
          clicked && (await bodyText(s.page)).includes('Job ID: vfy617b') && (await opened(s.page)).join().includes('StubFinished617'));
        r.check('Import list fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
      } finally { await s.ctx.close(); }
    }

    // Gold Standard, stubbed: a generating session opens, survives leaving the
    // page, then completes; clicking another row loads it.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        let finished = false;
        const pair = n => ({ pair_id: 'p' + n, question: `Stub question ${n}?`, answer: 'Inert', contexts: ['Inert'],
          ground_truth: 'Inert', source_file: 'inert.txt', chunk_index: n, status: 'pending' });
        const G1 = 'gs_617a0001', G2 = 'gs_617a0002';
        const one = () => ({ session_id: G1, collection: 'StubGenerating617', status: finished ? 'completed' : 'generating',
          pairs_total: 2, pairs_attempted: finished ? 2 : 1, pairs_completed: finished ? 2 : 1, pairs_failed: 0, errors: [],
          pairs: finished ? [pair(1), pair(2)] : [pair(1)] });
        const two = { session_id: G2, collection: 'StubGenerated617', status: 'completed', pairs_total: 1, pairs_attempted: 1,
          pairs_completed: 1, pairs_failed: 0, errors: [], pairs: [pair(3)] };
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          const listed = ({ pairs, ...rest }) => ({ ...rest, owner: { name: 'vfy-developer', kind: 'user' } });
          if (path === '/api/goldstandard/sessions') return request.respond(json({ sessions: [
            { ...listed(one()), created_at: at(60), finished_at: finished ? at(1) : null },
            { ...listed(two), created_at: at(7200), finished_at: at(7000) }] }));
          if (path === '/api/goldstandard/session/' + G1) return request.respond(json(one()));
          if (path === '/api/goldstandard/session/' + G2) return request.respond(json(two));
          return request.continue();
        });
        await s.page.goto(BASE + '/goldstandard', { waitUntil: 'networkidle2' }); await sleep(1500);
        const first = await bodyText(s.page);
        r.check('Gold Standard: the generating session is listed and opens by itself',
          first.includes('Generating… 1/2 pairs') && first.includes('Session ' + G1) && (await opened(s.page)).join().includes('StubGenerating617')
            && (await rows(s.page)).length === 2, first.slice(0, 300));
        await leaveAndReturn(s.page, '/goldstandard');
        r.check('Gold Standard: after leaving and coming back the generation is open again',
          (await bodyText(s.page)).includes('Generating… 1/2 pairs'));
        finished = true;
        await sleep(3000);
        const ended = await bodyText(s.page);
        r.check('Gold Standard: its outcome shows once the generation has finished',
          ended.includes('Generation completed: 2 of 2 pairs generated.') && ended.includes('Stub question 2?'), ended.slice(0, 300));
        const clicked = await clickRow(s.page, 'StubGenerated617');
        await sleep(800);
        const other = await bodyText(s.page);
        r.check('Gold Standard: clicking another row loads that session',
          clicked && other.includes('Session ' + G2) && other.includes('Stub question 3?')
            && await s.page.evaluate(id => document.getElementById('retained-session').value === id, G2), other.slice(0, 300));
        r.check('Gold Standard list fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
      } finally { await s.ctx.close(); }
    }

    // Transfer, stubbed: one list for both kinds; each panel opens its own
    // newest job; a running export survives leaving the page, then ends.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        let finished = false;
        const exportJob = (id, done) => ({ job_id: id, status: done ? 'completed' : 'running', collection: 'StubExport617',
          chunks_written: done ? 9 : 5, filename: done ? `ragpkg-${id}.tar.gz` : null, size_bytes: done ? 2048 : null,
          source_document_count: done ? 1 : null, fidelity: done ? 'with-sources' : null, models_bundled: done ? false : null,
          retrieve_script: done ? true : null, warnings: [], error: null, error_code: null, error_detail: null });
        const importJob = { job_id: 'vfy617i', status: 'completed', filename: 'ragpkg-stub617.tar.gz', on_conflict: 'rename',
          collection: 'StubImported617', original_collection: 'StubImported617', chunks_written: 4, fidelity: 'with-sources',
          renamed: false, notes: [], restored_sessions: [], error: null, error_code: null, error_detail: null };
        const mine = { name: 'vfy-developer', kind: 'user' };
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/export/jobs') return request.respond(json({ jobs: [
            { ...exportJob('vfy617e', finished), owner: mine, created_at: at(30), finished_at: finished ? at(1) : null },
            { ...exportJob('vfy617d', true), owner: mine, created_at: at(9000), finished_at: at(8900) }] }));
          if (path === '/api/import/jobs') return request.respond(json({ jobs: [
            { ...importJob, owner: mine, created_at: at(600), finished_at: at(500) }] }));
          if (path === '/api/export/job/vfy617e') return request.respond(json(exportJob('vfy617e', finished)));
          if (path === '/api/import/job/vfy617i') return request.respond(json(importJob));
          return request.continue();
        });
        await s.page.goto(BASE + '/transfer', { waitUntil: 'networkidle2' }); await sleep(1500);
        const listed = await rows(s.page);
        const text = await bodyText(s.page);
        r.check('Transfer: one list holds exports and imports, newest first, with their kind',
          listed.length === 3 && listed[0].startsWith('Export StubExport617 running') && listed[1].startsWith('Import ragpkg-stub617.tar.gz completed')
            && listed[2].startsWith('Export StubExport617 completed'), JSON.stringify(listed));
        r.check('Transfer: the newest export opens in the export panel and the newest import in the import panel',
          text.includes('Writing… 5 chunks so far.') && text.includes('Imported as StubImported617') && (await opened(s.page)).length === 2,
          text.slice(0, 400));
        await leaveAndReturn(s.page, '/transfer');
        r.check('Transfer: after leaving and coming back the running export is open again',
          (await bodyText(s.page)).includes('Writing… 5 chunks so far.'));
        finished = true;
        await sleep(3000);
        const ended = await bodyText(s.page);
        r.check('Transfer: the export\'s result shows once it has finished',
          ended.includes('ragpkg-vfy617e.tar.gz') && ended.includes('Imported as StubImported617'), ended.slice(0, 400));
        // Rows: the export that just ended, the import, then the older export.
        const clicked = await clickRowAt(s.page, 2);
        await sleep(300);
        r.check('Transfer: clicking an export row opens it in the export panel, leaving the import panel as it was',
          clicked && (await bodyText(s.page)).includes('ragpkg-vfy617d.tar.gz') && (await bodyText(s.page)).includes('Imported as StubImported617'));
        r.check('Transfer list fixtures cause no React page errors', !s.errors.some(e => e.startsWith('pageerror:')), s.errors.slice(0, 2).join(' | '));
      } finally { await s.ctx.close(); }
    }

    // Transfer, stubbed: reopening the job a panel is polling, while its poll is
    // in flight, keeps one poll chain (#629). The stub holds every lookup of the
    // job until the test releases it, so "in flight when the row is clicked" is
    // true by construction, not by a race with a timer. After the reopen the
    // test releases the held lookups, the old chain's first and the new chain's,
    // and counts the lookups that follow: one chain makes exactly one (after its
    // 2 s wait), and an old chain that the reopen did not stop makes a second.
    // No wall-clock window is counted, so a slow machine cannot change the result.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        const mine = { name: 'vfy-developer', kind: 'user' };
        const exportJob = { job_id: 'vfy629e', status: 'running', collection: 'StubExport629', chunks_written: 3,
          filename: null, size_bytes: null, source_document_count: null, fidelity: null, models_bundled: null,
          retrieve_script: null, warnings: [], error: null, error_code: null, error_detail: null };
        const importJob = { job_id: 'vfy629i', status: 'running', filename: 'ragpkg-stub629.tar.gz', on_conflict: 'rename',
          collection: null, original_collection: null, chunks_written: 2, fidelity: null, renamed: false, notes: [],
          restored_sessions: [], error: null, error_code: null, error_detail: null };
        const lookups = { '/api/export/job/vfy629e': [], '/api/import/job/vfy629i': [] };
        // Answers a held lookup. A request the page has already dropped is ignored.
        const release = lookup => {
          lookup.answered = true;
          lookup.request.respond(json(lookup.path.includes('/export/') ? exportJob : importJob)).catch(() => {});
        };
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/export/jobs') return request.respond(json({ jobs: [
            { ...exportJob, owner: mine, created_at: at(60), finished_at: null }] }));
          if (path === '/api/import/jobs') return request.respond(json({ jobs: [
            { ...importJob, owner: mine, created_at: at(30), finished_at: null }] }));
          if (path in lookups) {
            lookups[path].push({ path, request, answered: false });
            return;
          }
          return request.continue();
        });
        // Held lookups keep connections open, so the page is not waited on to go idle.
        await s.page.goto(BASE + '/transfer', { waitUntil: 'domcontentloaded' });
        // Waits for a condition, polling every 50 ms, for at most limit ms.
        const until = async (condition, limit = 8000) => {
          for (let waited = 0; waited < limit && !condition(); waited += 50) await sleep(50);
          return condition();
        };
        const check629 = async (kind, path, text) => {
          // Each panel opens its running job on load and makes its first lookup, which is held.
          const arrived = await until(() => lookups[path].length >= 1);
          const before = lookups[path].length;
          const first = lookups[path][0];
          const clicked = arrived && await clickRow(s.page, text);
          // The reopen starts a new chain with a lookup at once: exactly one more.
          await until(() => lookups[path].length > before);
          await sleep(300);
          const started = lookups[path].length - before;
          const inFlight = !!clicked && !!first && !first.answered && started === 1;
          // Release the old chain's lookup, then the new chain's.
          for (const lookup of lookups[path]) if (!lookup.answered) release(lookup);
          const released = lookups[path].length;
          await until(() => lookups[path].length > released);
          // A second chain would make its lookup at the same moment; allow for it.
          await sleep(1500);
          const after = lookups[path].length - released;
          r.check(`Transfer: reopening the polled ${kind} while its poll is in flight keeps one poll chain (#629)`,
            inFlight && after === 1, `inFlight=${inFlight} new lookups after release=${after}`);
        };
        await check629('export', '/api/export/job/vfy629e', 'StubExport629');
        await check629('import', '/api/import/job/vfy629i', 'ragpkg-stub629.tar.gz');
      } finally { await s.ctx.close(); }
    }

    // Transfer, stubbed: a poll that fails retries on the same chain, and
    // opening another export stops the running export's chain (#629). The
    // first two lookups of the running export fail; the third answers.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        const mine = { name: 'vfy-developer', kind: 'user' };
        const job = (id, done, collection) => ({ job_id: id, status: done ? 'completed' : 'running', collection,
          chunks_written: done ? 9 : 3, filename: done ? `ragpkg-${id}.tar.gz` : null, size_bytes: done ? 2048 : null,
          source_document_count: done ? 1 : null, fidelity: done ? 'with-sources' : null, models_bundled: done ? false : null,
          retrieve_script: done ? true : null, warnings: [], error: null, error_code: null, error_detail: null });
        const lookups = [];
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/export/jobs') return request.respond(json({ jobs: [
            { ...job('vfy629r', false, 'StubRetry629'), owner: mine, created_at: at(60), finished_at: null },
            { ...job('vfy629f', true, 'StubDone629'), owner: mine, created_at: at(9000), finished_at: at(8900) }] }));
          if (path === '/api/import/jobs') return request.respond(json({ jobs: [] }));
          if (path === '/api/export/job/vfy629r') {
            lookups.push(Date.now());
            if (lookups.length <= 2) return request.respond({ status: 500, contentType: 'application/json',
              body: JSON.stringify({ error: { code: 'STUB_OUTAGE', message: 'stub outage 629' } }) });
            return request.respond(json(job('vfy629r', false, 'StubRetry629')));
          }
          if (path === '/api/export/job/vfy629f') return request.respond(json(job('vfy629f', true, 'StubDone629')));
          return request.continue();
        });
        await s.page.goto(BASE + '/transfer', { waitUntil: 'networkidle2' }); await sleep(500);
        const failing = await bodyText(s.page);
        for (let i = 0; i < 100 && lookups.length < 3; i++) await sleep(100);
        await sleep(500);
        const recovered = await bodyText(s.page);
        r.check('Transfer: a failed export poll shows the retry message and retries on the same chain (#629)',
          failing.includes("Could not check the export's progress, retrying") && failing.includes('stub outage 629')
            && lookups.length >= 3 && !recovered.includes("Could not check the export's progress")
            && recovered.includes('Writing… 3 chunks so far.'),
          `lookups=${lookups.length} first=${failing.slice(0, 200)}`);
        const clicked = await clickRow(s.page, 'StubDone629');
        const clickedAt = Date.now();
        await sleep(5000);
        const after = lookups.filter(t => t > clickedAt + 100).length;
        r.check('Transfer: opening another export stops polling the running one (#629)',
          clicked && after === 0 && (await bodyText(s.page)).includes('ragpkg-vfy629f.tar.gz'), `clicked=${clicked} lookups after=${after}`);
      } finally { await s.ctx.close(); }
    }

    // The same for the import panel (#629): the first two lookups of the
    // running import fail, the third answers; then an older import is opened.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        const mine = { name: 'vfy-developer', kind: 'user' };
        const job = (id, done, filename) => ({ job_id: id, status: done ? 'completed' : 'running', filename, on_conflict: 'rename',
          collection: done ? 'StubDone629i' : null, original_collection: done ? 'StubDone629i' : null, chunks_written: done ? 4 : 2,
          fidelity: done ? 'with-sources' : null, renamed: false, notes: [], restored_sessions: [], error: null, error_code: null,
          error_detail: null });
        const lookups = [];
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/export/jobs') return request.respond(json({ jobs: [] }));
          if (path === '/api/import/jobs') return request.respond(json({ jobs: [
            { ...job('vfy629ir', false, 'ragpkg-retry629.tar.gz'), owner: mine, created_at: at(60), finished_at: null },
            { ...job('vfy629if', true, 'ragpkg-done629.tar.gz'), owner: mine, created_at: at(9000), finished_at: at(8900) }] }));
          if (path === '/api/import/job/vfy629ir') {
            lookups.push(Date.now());
            if (lookups.length <= 2) return request.respond({ status: 500, contentType: 'application/json',
              body: JSON.stringify({ error: { code: 'STUB_OUTAGE', message: 'stub outage 629' } }) });
            return request.respond(json(job('vfy629ir', false, 'ragpkg-retry629.tar.gz')));
          }
          if (path === '/api/import/job/vfy629if') return request.respond(json(job('vfy629if', true, 'ragpkg-done629.tar.gz')));
          return request.continue();
        });
        await s.page.goto(BASE + '/transfer', { waitUntil: 'networkidle2' }); await sleep(500);
        const failing = await bodyText(s.page);
        for (let i = 0; i < 100 && lookups.length < 3; i++) await sleep(100);
        await sleep(500);
        const recovered = await bodyText(s.page);
        r.check('Transfer: a failed import poll shows the retry message and retries on the same chain (#629)',
          failing.includes("Could not check the import's progress, retrying") && failing.includes('stub outage 629')
            && lookups.length >= 3 && !recovered.includes("Could not check the import's progress")
            && recovered.includes('Importing… 2 chunks so far.'),
          `lookups=${lookups.length} first=${failing.slice(0, 200)}`);
        const clicked = await clickRow(s.page, 'ragpkg-done629.tar.gz');
        const clickedAt = Date.now();
        await sleep(5000);
        const after = lookups.filter(t => t > clickedAt + 100).length;
        r.check('Transfer: opening another import stops polling the running one (#629)',
          clicked && after === 0 && (await bodyText(s.page)).includes('Imported as StubDone629i'), `clicked=${clicked} lookups after=${after}`);
      } finally { await s.ctx.close(); }
    }

    // Transfer, stubbed: leaving the page through the app's own navigation,
    // while a lookup is in flight, stops both panels' polling (#629). Each
    // lookup answers after 1 s; an answer that still polled would start a new
    // lookup within about 3 s of leaving.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        const mine = { name: 'vfy-developer', kind: 'user' };
        const exportJob = { job_id: 'vfy629le', status: 'running', collection: 'StubLeave629', chunks_written: 3,
          filename: null, size_bytes: null, source_document_count: null, fidelity: null, models_bundled: null,
          retrieve_script: null, warnings: [], error: null, error_code: null, error_detail: null };
        const importJob = { job_id: 'vfy629li', status: 'running', filename: 'ragpkg-leave629.tar.gz', on_conflict: 'rename',
          collection: null, original_collection: null, chunks_written: 2, fidelity: null, renamed: false, notes: [],
          restored_sessions: [], error: null, error_code: null, error_detail: null };
        const lookups = { '/api/export/job/vfy629le': [], '/api/import/job/vfy629li': [] };
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/export/jobs') return request.respond(json({ jobs: [
            { ...exportJob, owner: mine, created_at: at(60), finished_at: null }] }));
          if (path === '/api/import/jobs') return request.respond(json({ jobs: [
            { ...importJob, owner: mine, created_at: at(30), finished_at: null }] }));
          if (path in lookups) {
            const lookup = { start: Date.now(), answered: false };
            lookups[path].push(lookup);
            setTimeout(() => {
              lookup.answered = true;
              request.respond(json(path.includes('/export/') ? exportJob : importJob)).catch(() => {});
            }, 1000);
            return;
          }
          return request.continue();
        });
        await s.page.goto(BASE + '/transfer', { waitUntil: 'networkidle2' });
        const exports = lookups['/api/export/job/vfy629le'];
        const before = exports.length;
        for (let i = 0; i < 100 && exports.length === before; i++) await sleep(50);
        const inflight = exports[exports.length - 1];
        const clicked = await s.page.evaluate(() => {
          window.__vfy629Leave = true;
          const a = document.querySelector('nav a[href="/qa"]');
          if (!a) return false; a.click(); return true;
        });
        const leftAt = Date.now();
        const inFlight = clicked && exports.length > before && !!inflight && !inflight.answered;
        await sleep(5000);
        const after = Object.values(lookups).flat().filter(l => l.start > leftAt + 100).length;
        const where = await s.page.evaluate(() => ({ path: location.pathname, marker: window.__vfy629Leave === true }));
        r.check('Transfer: leaving the page stops polling, with a lookup in flight (#629)',
          inFlight && where.path === '/qa' && where.marker && after === 0,
          `inFlight=${inFlight} path=${where.path} sameDocument=${where.marker} lookups after=${after}`);
      } finally { await s.ctx.close(); }
    }

    // Transfer, stubbed: opening a finished job while the running job's lookup
    // is in flight stops that chain too, in both panels (#629). Each lookup of
    // a running job answers after 1 s; a chain that went on would show the
    // running job again and look it up again within about 3 s.
    {
      const s = await session(browser, BASE, 'developer');
      try {
        const mine = { name: 'vfy-developer', kind: 'user' };
        const exp = (id, done, collection) => ({ job_id: id, status: done ? 'completed' : 'running', collection,
          chunks_written: done ? 9 : 3, filename: done ? `ragpkg-${id}.tar.gz` : null, size_bytes: done ? 2048 : null,
          source_document_count: done ? 1 : null, fidelity: done ? 'with-sources' : null, models_bundled: done ? false : null,
          retrieve_script: done ? true : null, warnings: [], error: null, error_code: null, error_detail: null });
        const imp = (id, done, filename) => ({ job_id: id, status: done ? 'completed' : 'running', filename, on_conflict: 'rename',
          collection: done ? 'StubDone629w' : null, original_collection: done ? 'StubDone629w' : null, chunks_written: done ? 4 : 2,
          fidelity: done ? 'with-sources' : null, renamed: false, notes: [], restored_sessions: [], error: null, error_code: null,
          error_detail: null });
        const slow = { '/api/export/job/vfy629we': exp('vfy629we', false, 'StubSlow629'),
          '/api/import/job/vfy629wi': imp('vfy629wi', false, 'ragpkg-slow629.tar.gz') };
        const lookups = { '/api/export/job/vfy629we': [], '/api/import/job/vfy629wi': [] };
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/export/jobs') return request.respond(json({ jobs: [
            { ...slow['/api/export/job/vfy629we'], owner: mine, created_at: at(60), finished_at: null },
            { ...exp('vfy629wf', true, 'StubDone629w'), owner: mine, created_at: at(9000), finished_at: at(8900) }] }));
          if (path === '/api/import/jobs') return request.respond(json({ jobs: [
            { ...slow['/api/import/job/vfy629wi'], owner: mine, created_at: at(30), finished_at: null },
            { ...imp('vfy629wj', true, 'ragpkg-done629w.tar.gz'), owner: mine, created_at: at(9100), finished_at: at(9000) }] }));
          if (path in lookups) {
            const lookup = { start: Date.now(), answered: false };
            lookups[path].push(lookup);
            setTimeout(() => { lookup.answered = true; request.respond(json(slow[path])).catch(() => {}); }, 1000);
            return;
          }
          if (path === '/api/export/job/vfy629wf') return request.respond(json(exp('vfy629wf', true, 'StubDone629w')));
          if (path === '/api/import/job/vfy629wj') return request.respond(json(imp('vfy629wj', true, 'ragpkg-done629w.tar.gz')));
          return request.continue();
        });
        await s.page.goto(BASE + '/transfer', { waitUntil: 'networkidle2' });
        for (const [kind, path, row, shown, running] of [
          ['export', '/api/export/job/vfy629we', 'StubDone629w', 'ragpkg-vfy629wf.tar.gz', 'Writing… 3 chunks so far.'],
          ['import', '/api/import/job/vfy629wi', 'ragpkg-done629w.tar.gz', 'Imported as StubDone629w', 'Importing… 2 chunks so far.']]) {
          const list = lookups[path];
          const before = list.length;
          for (let i = 0; i < 100 && list.length === before; i++) await sleep(50);
          const inflight = list[list.length - 1];
          const clicked = await clickRow(s.page, row);
          const clickedAt = Date.now();
          const inFlight = clicked && list.length > before && !!inflight && !inflight.answered;
          await sleep(5000);
          const after = list.filter(l => l.start > clickedAt + 100).length;
          const text = await bodyText(s.page);
          r.check(`Transfer: opening another ${kind} while the running one's lookup is in flight stops its polling (#629)`,
            inFlight && after === 0 && text.includes(shown) && !text.includes(running),
            `inFlight=${inFlight} lookups after=${after} shown=${text.includes(shown)} running=${text.includes(running)}`);
        }
      } finally { await s.ctx.close(); }
    }

    // Import, stubbed: the Import page polls the job it shows on one chain, and
    // an answer that arrives after that chain ended changes nothing (#316). The
    // stub holds every lookup of the jobs named until the check answers it, so
    // "in flight" is true by construction, as in the #629 checks above. A
    // chain's first lookup comes 3 s after its job opens.
    {
      const mine = { name: 'vfy-developer', kind: 'user' };
      const ingest = (id, status, done) => ({ job_id: id, status, files_total: 2, files_completed: done, files_failed: 0,
        chunks_stored: done * 3, errors: [], skipped: [] });
      const listed = (id, status, done, collection, secondsAgo) => ({ ...ingest(id, status, done), collection,
        files: ['a.txt', 'b.txt'], owner: mine, created_at: at(secondsAgo),
        finished_at: status === 'running' ? null : at(secondsAgo - 10) });
      const outage = { status: 500, contentType: 'application/json',
        body: JSON.stringify({ error: { code: 'STUB_OUTAGE', message: 'stub outage 316' } }) };
      const until = async (condition, limit = 8000) => {
        for (let waited = 0; waited < limit && !condition(); waited += 50) await sleep(50);
        return condition();
      };
      // Answers a held lookup. A request the page has already dropped is ignored.
      const answer = (lookup, body) => { lookup.answered = true; lookup.request.respond(body).catch(() => {}); };
      // Opens the Import page with this job list. Lookups of the `held` jobs are
      // kept for the check; the others answer their job's status at once.
      const open316 = async (jobs, held) => {
        const s = await session(browser, BASE, 'developer');
        const lookups = {};
        for (const id of held) lookups[id] = [];
        const listReads = [];
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          const path = new URL(request.url()).pathname;
          if (path === '/api/ingest/jobs') { listReads.push(Date.now()); return request.respond(json({ jobs })); }
          const id = path.startsWith('/api/ingest/job/') ? path.slice('/api/ingest/job/'.length) : null;
          if (id && id in lookups) { lookups[id].push({ request, start: Date.now(), answered: false }); return; }
          const entry = id && jobs.find(j => j.job_id === id);
          if (entry) return request.respond(json(ingest(entry.job_id, entry.status, entry.files_completed)));
          return request.continue();
        });
        // Held lookups keep connections open, so the page is not waited on to go idle.
        await s.page.goto(BASE + '/import', { waitUntil: 'domcontentloaded' });
        return { s, lookups, listReads };
      };

      // Two answers for the same job that complete in reverse order, and a
      // stale failure that arrives after success: A is opened, then a finished
      // job, then A again, so A's first chain still has its lookup in flight
      // when the second chain's lookup answers "completed".
      for (const [name, stale] of [
        ['of two answers that complete in reverse order, the older one is ignored', json(ingest('vfy316a', 'running', 1))],
        ['a stale failure that arrives after success is ignored', outage]]) {
        const { s, lookups } = await open316([listed('vfy316a', 'running', 1, 'StubRunning316', 60),
          listed('vfy316f', 'completed', 2, 'StubFinished316', 3600)], ['vfy316a']);
        try {
          const a = lookups.vfy316a;
          const first = await until(() => a.length >= 1);
          let reopened = first && await clickRow(s.page, 'StubFinished316');
          await sleep(200);
          reopened = reopened && await clickRow(s.page, 'StubRunning316');
          const second = await until(() => a.length >= 2);
          if (second) answer(a[1], json(ingest('vfy316a', 'completed', 2)));
          await s.page.waitForFunction(() => document.body.innerText.includes('Files: 2/2'), { timeout: 5000 }).catch(() => {});
          if (first) answer(a[0], stale);
          // A chain that went on would look A up again within 3 s.
          await sleep(4000);
          const text = await bodyText(s.page);
          r.check(`Import: ${name} (#316)`,
            !!reopened && second && a.length === 2 && text.includes('Job ID: vfy316a') && text.includes('Files: 2/2')
              && !text.includes('Files: 1/2') && !text.includes("Could not check the import's progress"),
            `reopened=${reopened} lookups=${a.length} text: ${text.slice(0, 300)}`);
        } finally { await s.ctx.close(); }
      }

      // A change of job while a poll is in flight: A's lookup is held, B is
      // opened, then A's lookup answers with A's result.
      {
        const { s, lookups } = await open316([listed('vfy316o', 'running', 1, 'StubOld316', 30),
          listed('vfy316n', 'running', 0, 'StubNew316', 600)], ['vfy316o']);
        try {
          const a = lookups.vfy316o;
          const inFlight = await until(() => a.length >= 1);
          const clicked = inFlight && await clickRow(s.page, 'StubNew316');
          await sleep(300);
          if (inFlight) answer(a[0], json(ingest('vfy316o', 'completed', 2)));
          await sleep(500);
          const text = await bodyText(s.page);
          r.check('Import: an answer for a job no longer shown is ignored, with a change of job while its poll is in flight (#316)',
            !!clicked && text.includes('Job ID: vfy316n') && text.includes('Files: 0/2') && !text.includes('Job ID: vfy316o')
              && !text.includes('Files: 2/2'),
            `inFlight=${inFlight} clicked=${clicked} text: ${text.slice(0, 300)}`);
        } finally { await s.ctx.close(); }
      }

      // Unmount while a poll is in flight: the page is left through the app's
      // navigation (same document), then the held lookup answers "completed".
      // An answer still acted on would reload the job list or look A up again.
      {
        const { s, lookups, listReads } = await open316([listed('vfy316l', 'running', 1, 'StubLeave316', 30)], ['vfy316l']);
        try {
          const a = lookups.vfy316l;
          const inFlight = await until(() => a.length >= 1);
          const clicked = inFlight && await s.page.evaluate(() => {
            window.__vfy316Leave = true;
            const link = document.querySelector('nav a[href="/qa"]');
            if (!link) return false; link.click(); return true;
          });
          const leftAt = Date.now();
          await sleep(300);
          if (inFlight) answer(a[0], json(ingest('vfy316l', 'completed', 2)));
          await sleep(5000);
          const lookupsAfter = a.filter(l => l.start > leftAt + 100).length;
          const readsAfter = listReads.filter(t => t > leftAt + 100).length;
          const where = await s.page.evaluate(() => ({ path: location.pathname, marker: window.__vfy316Leave === true }));
          r.check('Import: leaving the page with a poll in flight stops polling, and its answer changes nothing (#316)',
            !!clicked && where.path === '/qa' && where.marker && lookupsAfter === 0 && readsAfter === 0
              && !s.errors.some(e => e.startsWith('pageerror:')),
            `inFlight=${inFlight} path=${where.path} sameDocument=${where.marker} lookups after=${lookupsAfter} list reads after=${readsAfter}`);
        } finally { await s.ctx.close(); }
      }
    }

    // An Engineer sees the owner of each job: a user, an API key, or unknown.
    {
      const s = await session(browser, BASE, 'engineer');
      try {
        const job = (id, owner) => ({ job_id: id, status: 'completed', files_total: 1, files_completed: 1, files_failed: 0,
          chunks_stored: 1, errors: [], skipped: [], collection: 'StubOwners617', files: ['a.txt'], owner,
          created_at: at(Number(id.slice(-1)) * 10), finished_at: at(1) });
        await s.page.setRequestInterception(true);
        s.page.on('request', request => {
          if (new URL(request.url()).pathname === '/api/ingest/jobs') return request.respond(json({ jobs: [
            job('own1', { name: 'vfy-developer', kind: 'user' }), job('own2', { name: 'vfy-s-svc', kind: 'service' }), job('own3', null)] }));
          return request.continue();
        });
        await s.page.goto(BASE + '/import', { waitUntil: 'networkidle2' }); await sleep(1500);
        const owners = await s.page.evaluate(() => [...document.querySelectorAll('.job-owner')].map(x => x.textContent.trim()));
        r.check('Import as an Engineer: each row shows its owner, an API key\'s marked, an unknown one as "owner unknown"',
          JSON.stringify(owners) === JSON.stringify(['vfy-developer', 'vfy-s-svc (API key)', 'owner unknown']), JSON.stringify(owners));
        r.check('nothing about jobs is kept in browser storage after the list checks',
          await s.page.evaluate(() => sessionStorage.length === 0 && localStorage.length === 0));
      } finally { await s.ctx.close(); }
    }
  }

  // ── nginx's login rate limit on the login page (#577) ─────────────────────
  // Last in suite 06: it uses up the browser address's burst, so any login
  // after it would wait for a slot.
  r.section('login rate limit on the login page (#577)');
  {
    const s = await session(browser, BASE, null);
    try {
      await s.page.goto(BASE + '/login', { waitUntil: 'networkidle2' });
      const suffix = require('crypto').randomBytes(3).toString('hex');
      const seen = [];
      for (let n = 0; n < 12; n++) {
        await setValue(s.page, "() => document.querySelector('#login-username')", `vfy-ui-rate-${n}-${suffix}`);
        await setValue(s.page, "() => document.querySelector('#login-password')", 'not-a-password-' + suffix);
        const answer = s.page.waitForResponse(res => new URL(res.url()).pathname === '/api/auth/login', { timeout: 15000 });
        await clickByText(s.page, 'Log in');
        const res = await answer;
        await s.page.waitForFunction(() => document.querySelector('button[type=submit]')?.textContent.trim() === 'Log in'
          && document.querySelector('p[role=alert]'), { timeout: 10000 }).catch(() => {});
        const alert = await s.page.evaluate(() => document.querySelector('p[role=alert]')?.textContent.trim() || '');
        seen.push(`${res.status()}:${alert.slice(0, 30)}`);
        if (res.status() === 429) {
          r.check('a login nginx refuses shows its LOGIN_RATE_LIMITED message on the login page',
            alert === LOGIN_RATE_LIMITED && new URL(s.page.url()).pathname === '/login', seen.join(' | '));
          break;
        }
        if (n === 11) r.check('a login nginx refuses shows its LOGIN_RATE_LIMITED message on the login page', false,
          '12 failed logins were never refused: ' + seen.join(' | '));
      }
    } finally { await s.ctx.close(); }
  }

  await browser.close();
  process.exit(r.summary() ? 0 : 1);
})().catch(e => { console.log('  HARNESS FAILURE: ' + e.message); process.exit(2); });
