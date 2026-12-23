// UI controls that had no browser check (#400): Collections, Import, navigation
// and roles, Q&A, Retrieval, and the client's handling of the proxy's own error
// pages. Every API call is answered by the check (see stub.js), so nothing here
// touches the backend or a model. Non-ASCII UI text is written as \u escapes.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const S = require('./stub');
const { json, apiError, html, hold, callsTo, text, waitFor, waitText, press, fill, fillNth, forms, buttonState, nav, readNav, openMenu, chooseFromMenu, waitPath } = S;

const A = 'VfyUiA', B = 'VfyUiB';
const DASH = '\u2014', DOT = '\u00b7', ELLIPSIS = '\u2026', CROSS = '\u2715';
const COLS = [
  { name: A, object_count: 12, index_type: 'hnsw', distance_metric: 'cosine', created_at: '2026-01-02T12:00:00Z', hnsw_config: { ef: 64, efConstruction: 128, maxConnections: 64 } },
  { name: B, object_count: 0, index_type: 'flat', distance_metric: 'dot', created_at: null, hnsw_config: null },
];
const retrievalConfig = (name, over = {}) => ({ collection: name, retrieval_mode: 'hnsw', top_k: 5, alpha: 0.75, ef: null, response_format: 'engineer', is_default: true, ...over });
const queryReply = (over = {}) => ({ answer: 'A plain answer.', citations: null, retrieval_latency_ms: 12, llm_latency_ms: 34, chunks_retrieved: 2, ...over });
const CITATIONS = [
  { source_file: 'alpha.txt', chunk_index: 2, score: 0.12345, excerpt: 'First excerpt.' },
  { source_file: 'beta.txt', chunk_index: 0, score: null, excerpt: 'Second excerpt.' },
];
// Answers for the pages a case may pass through; a case adds or overrides routes.
const OPEN = { restricted: false, users: [], service_principals: [], groups: [] };
const base = (extra = {}) => ({
  'GET /api/collections': json(200, { collections: COLS }),
  // Each collection's access on the Collections page (#606): open unless a case says otherwise.
  'GET /api/collections/*': json(200, OPEN),
  // The groups the Access dialog offers (#784): none unless a case says otherwise.
  'GET /api/auth/groups': json(200, { groups: [] }),
  'GET /api/retrieval/config/*': call => json(200, retrievalConfig(call.path.split('/').pop())),
  'GET /api/packages': json(200, { packages: [] }),
  'GET /api/tune/*': call => json(200, { collection: call.path.split('/').pop(), fidelity: 'with-sources', source_document_count: 2, can_rechunk: true, can_reembed: true, can_reindex: true, note: '' }),
  'GET /api/help/transfer': json(200, { topic: 'transfer', markdown: '# Help\n\nSome text.' }),
  ...extra,
});

const bodyHas = (page, want) => page.evaluate(w => document.body.innerText.replace(/\s+/g, ' ').includes(w), want);
const labels = page => page.evaluate(() => [...document.querySelectorAll('label')].map(l => l.textContent.trim()));
const rangeAttrs = (page, i) => page.evaluate(n => { const r = document.querySelectorAll('input[type=range]')[n]; return r ? { min: r.min, max: r.max, step: r.step, value: r.value } : null; }, i);
const selectOptions = (page, i) => page.evaluate(n => [...(document.querySelectorAll('select')[n]?.options || [])].map(o => o.value), i);
const selected = (page, i) => page.evaluate(n => document.querySelectorAll('select')[n]?.value, i);
const modalOpen = page => page.evaluate(() => !!document.querySelector('.fixed.inset-0'));
const waitSelected = (page, i, why) => waitFor(page, n => !!document.querySelectorAll('select')[n]?.value, why || 'the collection select to be filled', i);

// The folders tempFiles made. They go after each section, not after uploadFile:
// the browser reads a file only when its form is sent.
const tempDirs = [];
const removeTempDirs = () => tempDirs.splice(0).forEach(d => fs.rmSync(d, { recursive: true, force: true }));
function tempFiles(names) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'vfyui-'));
  tempDirs.push(dir);
  return names.map(n => { const f = path.join(dir, n); fs.writeFileSync(f, 'inert test file\n'); return f; });
}
async function queueFiles(page, names) {
  const input = await page.$('#file-input');
  await input.uploadFile(...tempFiles(names));
  await waitText(page, names[names.length - 1]);
}

// Ctrl+Enter in the question box.
async function ctrlEnter(page) {
  await page.focus('textarea');
  await page.keyboard.down('Control'); await page.keyboard.press('Enter'); await page.keyboard.up('Control');
}
async function askQuestion(page, question = 'What is inert?') {
  await waitSelected(page, 0);
  await fill(page, 'textarea', question);
  await ctrlEnter(page);
}
const qaOpen = (role, routes = {}) => ({ role, path: '/qa', routes: base({ 'POST /api/query': json(200, queryReply()), ...routes }) });

function collectionsCases() {
  const open = (routes = {}) => ({ role: 'engineer', path: '/collections', routes: base(routes) });
  return [
    { name: 'Collections table shows its columns, each collection and a dash for a null created date', open: open(), async run(s) {
      await waitText(s.page, A);
      const heads = await s.page.evaluate(() => [...document.querySelectorAll('thead th')].map(t => t.textContent.trim()));
      assert.deepEqual(heads, ['Name', 'Objects', 'Index', 'Distance', 'Created', 'Access', '']);
      const rows = await s.page.evaluate(() => [...document.querySelectorAll('tbody tr')].map(r => [...r.querySelectorAll('td')].map(c => c.textContent.trim())));
      const date = await s.page.evaluate(v => new Date(v).toLocaleDateString(), COLS[0].created_at);
      assert.deepEqual(rows[0].slice(0, 5), [A, '12', 'hnsw', 'cosine', date]);
      assert.notEqual(date, DASH);
      assert.deepEqual(rows[1].slice(0, 5), [B, '0', 'flat', 'dot', DASH]);
      await waitFor(s.page, () => [...document.querySelectorAll('tbody tr')].every(r => r.cells[5].textContent.trim() !== '\u2014'), 'the access column');
      const access = await s.page.evaluate(() => [...document.querySelectorAll('tbody tr')].map(r => r.cells[5].textContent.trim()));
      assert.deepEqual(access, ['Open', 'Open']);
    } },
    { name: 'Access (#606): a restricted collection shows its grant count; the dialog restricts to the ticked accounts and PUTs them; a refused save stays open with the message', open: (() => {
      let saves = 0;
      return open({
        ['GET /api/collections/' + A + '/access']: json(200, { restricted: true, users: ['vfy-developer'], service_principals: [] }),
        'GET /api/auth/users': json(200, { users: [{ username: 'vfy-developer', role: 'developer', enabled: true, must_change_password: false, created_at: '2026-01-02T12:00:00Z' }, { username: 'vfy-off', role: 'end_user', enabled: false, must_change_password: false, created_at: '2026-01-02T12:00:00Z' }] }),
        'GET /api/auth/service-principals': json(200, { principals: [{ name: 'vfy-svc', role: 'end_user', enabled: true, created_at: '2026-01-02T12:00:00Z', keys: [] }] }),
        'PUT /api/collections/*': call => (++saves === 1 ? apiError(422, 'INVALID_PARAMETER', 'no person is named \'x\'') : json(200, call.body)),
      });
    })(), async run(s) {
      await waitText(s.page, 'Restricted (1)');
      const accessButtons = () => s.page.$$('tbody button');
      await (await accessButtons())[2].click();   // row B: Access, Delete; row A first
      await waitText(s.page, 'Access to ' + B);
      await waitText(s.page, 'Open: everyone whose role allows it');
      await waitFor(s.page, () => [...document.querySelectorAll('.fixed button')].some(b => b.textContent.trim() === 'Save' && !b.disabled), 'Save to be enabled once the state is read');
      await s.page.click('input[type=radio]:not(:checked)');
      await waitText(s.page, 'vfy-off (disabled)');
      await waitText(s.page, 'vfy-svc');
      const boxes = await s.page.$$('input[type=checkbox]');
      await boxes[0].click();   // vfy-developer
      await boxes[2].click();   // vfy-svc
      await press(s.page, 'Save');
      await waitText(s.page, "no person is named 'x'");
      assert.equal(await modalOpen(s.page), true);
      await press(s.page, 'Save');
      await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
      const puts = callsTo(s, 'PUT', '/api/collections/' + B + '/access');
      assert.equal(puts.length, 2);
      assert.deepEqual(puts[1].body, { restricted: true, users: ['vfy-developer'], service_principals: ['vfy-svc'], groups: [] });
      await waitText(s.page, 'Restricted (2)');
    } },
    { name: 'Access (#606): when the dialog cannot read the state, the choice stays unknown and Save is disabled', open: open({
      ['GET /api/collections/' + B + '/access']: apiError(500, 'INTERNAL_ERROR', 'Synthetic read failure.'),
      'GET /api/auth/users': json(200, { users: [] }),
      'GET /api/auth/service-principals': json(200, { principals: [] }),
    }), async run(s) {
      await waitText(s.page, A);
      await (await s.page.$$('tbody button'))[2].click();
      await waitText(s.page, 'Synthetic read failure.');
      const state = await s.page.evaluate(() => ({
        save: [...document.querySelectorAll('.fixed button')].find(b => b.textContent.trim() === 'Save').disabled,
        checked: [...document.querySelectorAll('.fixed input[type=radio]')].filter(r => r.checked).length,
      }));
      assert.deepEqual(state, { save: true, checked: 0 });
      assert.equal(callsTo(s, 'PUT', '/api/collections/' + B + '/access').length, 0);
    } },
    (() => {
      // The page's own read of A answers at once; the dialog's read of A is held
      // until B's dialog has read B (#788).
      const late = hold();
      let readsOfA = 0;
      return { name: 'Access (#788): a late answer for an earlier opening does not fill another collection\'s dialog', open: open({
        ['GET /api/collections/' + A + '/access']: () => (++readsOfA === 1 ? json(200, OPEN) : late),
        ['GET /api/collections/' + B + '/access']: json(200, { restricted: true, users: ['vfy-developer'], service_principals: [] }),
        'GET /api/auth/users': json(200, { users: [] }),
        'GET /api/auth/service-principals': json(200, { principals: [] }),
        'PUT /api/collections/*': call => json(200, call.body),
      }), async run(s) {
        await waitText(s.page, A);
        await waitFor(s.page, () => [...document.querySelectorAll('tbody tr')].every(r => r.cells[5].textContent.trim() !== '\u2014'), 'the access column');
        await (await s.page.$$('tbody button'))[0].click();   // row A: Access
        await waitText(s.page, 'Access to ' + A);
        await press(s.page, 'Cancel');
        await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
        await (await s.page.$$('tbody button'))[2].click();   // row B: Access
        await waitText(s.page, 'Access to ' + B);
        await waitFor(s.page, () => [...document.querySelectorAll('.fixed button')].some(b => b.textContent.trim() === 'Save' && !b.disabled), 'Save to be enabled once B is read');
        late.release(json(200, { restricted: true, users: ['vfy-a-only'], service_principals: [] }));
        await new Promise(r => setTimeout(r, 300));
        await press(s.page, 'Save');
        await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
        const puts = s.calls.filter(call => call.method === 'PUT');
        assert.equal(puts.length, 1);
        assert.equal(puts[0].path, '/api/collections/' + B + '/access');
        assert.deepEqual(puts[0].body, { restricted: true, users: ['vfy-developer'], service_principals: [], groups: [] });
      } };
    })(),
    (() => {
      // As above, but the dialog's held read of A later fails: its error must
      // not reach B's dialog (#792).
      const late = hold();
      let readsOfA = 0;
      return { name: 'Access (#792): a failed read for an earlier opening does not show its error in another collection\'s dialog', open: open({
        ['GET /api/collections/' + A + '/access']: () => (++readsOfA === 1 ? json(200, OPEN) : late),
        ['GET /api/collections/' + B + '/access']: json(200, { restricted: true, users: ['vfy-developer'], service_principals: [] }),
        'GET /api/auth/users': json(200, { users: [] }),
        'GET /api/auth/service-principals': json(200, { principals: [] }),
        'PUT /api/collections/*': call => json(200, call.body),
      }), async run(s) {
        await waitText(s.page, A);
        await waitFor(s.page, () => [...document.querySelectorAll('tbody tr')].every(r => r.cells[5].textContent.trim() !== '\u2014'), 'the access column');
        await (await s.page.$$('tbody button'))[0].click();   // row A: Access
        await waitText(s.page, 'Access to ' + A);
        await press(s.page, 'Cancel');
        await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
        await (await s.page.$$('tbody button'))[2].click();   // row B: Access
        await waitText(s.page, 'Access to ' + B);
        await waitFor(s.page, () => [...document.querySelectorAll('.fixed button')].some(b => b.textContent.trim() === 'Save' && !b.disabled), 'Save to be enabled once B is read');
        late.release(apiError(500, 'INTERNAL_ERROR', 'Synthetic late failure.'));
        await new Promise(r => setTimeout(r, 300));
        const state = await s.page.evaluate(() => ({
          error: document.body.textContent.includes('Synthetic late failure.'),
          save: [...document.querySelectorAll('.fixed button')].find(b => b.textContent.trim() === 'Save').disabled,
        }));
        assert.deepEqual(state, { error: false, save: false });
        assert.equal(s.calls.filter(call => call.method === 'PUT').length, 0);
      } };
    })(),
    (() => {
      // A's opening's lists of people and service principals are held until B's
      // dialog has its own: the late people list and the late principals error
      // must not reach B's dialog (#792).
      const lateUsers = hold(), latePrincipals = hold();
      let usersReads = 0, principalsReads = 0;
      const user = name => ({ username: name, role: 'developer', enabled: true, must_change_password: false, created_at: '2026-01-02T12:00:00Z' });
      return { name: 'Access (#792): an earlier opening\'s late lists of people and service principals do not reach another collection\'s dialog', open: open({
        ['GET /api/collections/' + B + '/access']: json(200, { restricted: true, users: ['vfy-developer'], service_principals: [] }),
        'GET /api/auth/users': () => (++usersReads === 1 ? lateUsers : json(200, { users: [user('vfy-developer')] })),
        'GET /api/auth/service-principals': () => (++principalsReads === 1 ? latePrincipals : json(200, { principals: [] })),
        'PUT /api/collections/*': call => json(200, call.body),
      }), async run(s) {
        await waitText(s.page, A);
        await (await s.page.$$('tbody button'))[0].click();   // row A: Access
        await waitText(s.page, 'Access to ' + A);
        await press(s.page, 'Cancel');
        await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
        await (await s.page.$$('tbody button'))[2].click();   // row B: Access
        await waitText(s.page, 'Access to ' + B);
        await waitText(s.page, 'vfy-developer');
        lateUsers.release(json(200, { users: [user('vfy-stale')] }));
        latePrincipals.release(apiError(500, 'INTERNAL_ERROR', 'Synthetic late principals failure.'));
        await new Promise(r => setTimeout(r, 300));
        const state = await s.page.evaluate(() => ({
          error: document.body.textContent.includes('Synthetic late principals failure.'),
          people: [...document.querySelectorAll('.fixed fieldset')][0].textContent.trim(),
          save: [...document.querySelectorAll('.fixed button')].find(b => b.textContent.trim() === 'Save').disabled,
        }));
        assert.deepEqual(state, { error: false, people: 'Peoplevfy-developer', save: false });
        assert.equal(usersReads, 2);
        assert.equal(principalsReads, 2);
      } };
    })(),
    { name: 'Access (#784): groups are offered with their member counts, counted in the column, and a ticked group is sent', open: open({
      ['GET /api/collections/' + A + '/access']: json(200, { restricted: true, users: ['vfy-developer'], service_principals: [], groups: ['vfy-team'] }),
      'GET /api/auth/users': json(200, { users: [] }),
      'GET /api/auth/service-principals': json(200, { principals: [] }),
      'GET /api/auth/groups': json(200, { groups: [
        { name: 'vfy-solo', created_at: '2026-01-02T12:00:00Z', users: ['vfy-developer'], service_principals: [] },
        { name: 'vfy-team', created_at: '2026-01-02T12:00:00Z', users: ['vfy-developer', 'vfy-off'], service_principals: ['vfy-svc'] },
      ] }),
      'PUT /api/collections/*': call => json(200, call.body),
    }), async run(s) {
      await waitText(s.page, 'Restricted (2)');
      await (await s.page.$$('tbody button'))[0].click();   // row A: Access
      await waitText(s.page, 'Access to ' + A);
      await waitText(s.page, 'vfy-solo (1 member)');
      await waitText(s.page, 'vfy-team (3 members)');
      const groups = () => s.page.evaluate(() => [...[...document.querySelectorAll('.fixed fieldset')][2].querySelectorAll('input[type=checkbox]')].map(b => b.checked));
      assert.deepEqual(await groups(), [false, true]);
      await (await s.page.$$('.fixed fieldset'))[2].$$('input[type=checkbox]').then(b => b[0].click());
      assert.deepEqual(await groups(), [true, true]);
      await press(s.page, 'Save');
      await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
      const puts = callsTo(s, 'PUT', '/api/collections/' + A + '/access');
      assert.deepEqual(puts.map(c => c.body), [{ restricted: true, users: ['vfy-developer'], service_principals: [], groups: ['vfy-team', 'vfy-solo'] }]);
      await waitText(s.page, 'Restricted (3)');
    } },
    { name: 'Access (#784): a failed groups read shows its message in the dialog', open: open({
      'GET /api/auth/users': json(200, { users: [] }),
      'GET /api/auth/service-principals': json(200, { principals: [] }),
      'GET /api/auth/groups': apiError(500, 'INTERNAL_ERROR', 'Synthetic groups failure.'),
    }), async run(s) {
      await waitText(s.page, A);
      await (await s.page.$$('tbody button'))[0].click();
      await waitText(s.page, 'Could not load the groups: Synthetic groups failure.');
    } },
    { name: 'New Collection modal starts with HNSW, Cosine and the three HNSW sliders at their defaults and bounds', open: open(), async run(s) {
      await waitText(s.page, A);
      await press(s.page, '+ New Collection');
      await waitFor(s.page, () => !!document.querySelector('.fixed.inset-0'), 'the modal');
      assert.equal(await s.page.evaluate(() => document.querySelector('.fixed input:not([type=range])').value), '');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('.fixed select')[0].value), 'hnsw');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('.fixed select')[1].value), 'cosine');
      assert.deepEqual(await rangeAttrs(s.page, 0), { min: '64', max: '512', step: '8', value: '128' });
      assert.deepEqual(await rangeAttrs(s.page, 1), { min: '16', max: '128', step: '4', value: '64' });
      assert.deepEqual(await rangeAttrs(s.page, 2), { min: '16', max: '512', step: '8', value: '64' });
      const l = await labels(s.page);
      for (const want of ['efConstruction: 128', 'maxConnections: 64', 'ef: 64']) assert.ok(l.includes(want), `label ${want} in ${JSON.stringify(l)}`);
      await fillNth(s.page, 'input[type=range]', 0, 256);
      assert.ok((await labels(s.page)).includes('efConstruction: 256'));
    } },
    { name: 'Choosing Flat removes the HNSW sliders and choosing HNSW brings them back', open: open(), async run(s) {
      await waitText(s.page, A);
      await press(s.page, '+ New Collection');
      await fillNth(s.page, '.fixed select', 0, 'flat');
      await waitFor(s.page, () => document.querySelectorAll('input[type=range]').length === 0, 'the sliders to go');
      await fillNth(s.page, '.fixed select', 0, 'hnsw');
      await waitFor(s.page, () => document.querySelectorAll('input[type=range]').length === 3, 'the sliders to return');
    } },
    { name: 'Create sends the typed name, the chosen index, distance and slider values, then closes and reloads the list', open: (() => {
      let lists = 0;
      return open({ 'GET /api/collections': () => { lists++; return json(200, { collections: lists === 1 ? COLS : [...COLS, { name: 'VfyUiNew', object_count: 0, index_type: 'hnsw', distance_metric: 'dot', created_at: null, hnsw_config: null }] }); },
                    'POST /api/collections': json(201, { name: 'VfyUiNew' }) });
    })(), async run(s) {
      await waitText(s.page, A);
      await press(s.page, '+ New Collection');
      await fill(s.page, '.fixed input:not([type=range])', 'VfyUiNew');
      await fillNth(s.page, '.fixed select', 1, 'dot');
      await fillNth(s.page, 'input[type=range]', 0, 256);
      await fillNth(s.page, 'input[type=range]', 1, 32);
      await fillNth(s.page, 'input[type=range]', 2, 96);
      await press(s.page, 'Create');
      await waitText(s.page, 'VfyUiNew');
      const posts = callsTo(s, 'POST', '/api/collections');
      assert.equal(posts.length, 1);
      assert.deepEqual(posts[0].body, { name: 'VfyUiNew', index_type: 'hnsw', distance_metric: 'dot', hnsw_config: { efConstruction: 256, maxConnections: 32, ef: 96 } });
      assert.equal(await modalOpen(s.page), false);
      assert.equal(callsTo(s, 'GET', '/api/collections').length, 2);
    } },
  ];
}

function importCases() {
  const open = (role = 'engineer', routes = {}) => ({ role, path: '/import', routes: base(routes) });
  const strategyIs = (page, value) => fillNth(page, 'select', 1, value);
  const ready = async page => { await waitSelected(page, 0); };
  return [
    { name: 'Import queued list shows each file, removes only the one chosen, and Start Ingest follows the queue', open: open(), async run(s) {
      await ready(s.page);
      assert.equal((await buttonState(s.page, 'Start Ingest')).disabled, true);
      await queueFiles(s.page, ['one.txt', 'two.txt']);
      const names = () => s.page.evaluate(() => [...document.querySelectorAll('ul li span')].map(x => x.textContent.trim()));
      assert.deepEqual(await names(), ['one.txt', 'two.txt']);
      assert.equal((await buttonState(s.page, 'Start Ingest')).disabled, false);
      await press(s.page, CROSS);
      await waitFor(s.page, () => document.querySelectorAll('ul li').length === 1, 'one file removed');
      assert.deepEqual(await names(), ['two.txt']);
      await press(s.page, CROSS);
      await waitFor(s.page, () => document.querySelectorAll('ul li').length === 0, 'no files left');
      assert.equal((await buttonState(s.page, 'Start Ingest')).disabled, true);
    } },
    { name: 'Import page lists the collections, selects the first and shows the default sliders', open: open(), async run(s) {
      await ready(s.page);
      assert.deepEqual(await selectOptions(s.page, 0), [A, B]);
      assert.equal(await selected(s.page, 0), A);
      const l = await labels(s.page);
      for (const want of ['Chunk Size: 1000', 'Overlap: 200', 'Min Chunk Size: 100']) assert.ok(l.includes(want), `${want} in ${JSON.stringify(l)}`);
      assert.ok(!l.some(x => x.startsWith('Similarity Threshold')));
    } },
    { name: 'Engineer sees Overlap for fixed, overlap and language, and Similarity Threshold only for semantic', open: open(), async run(s) {
      await ready(s.page);
      const has = async prefix => (await labels(s.page)).some(x => x.startsWith(prefix));
      for (const strategy of ['fixed', 'overlap', 'language']) {
        await strategyIs(s.page, strategy);
        await waitText(s.page, strategy === 'language' ? 'natural sentence' : strategy === 'fixed' ? 'equal-sized' : 'shares some text');
        assert.equal(await has('Overlap:'), true, strategy + ' shows Overlap');
        assert.equal(await has('Similarity Threshold'), false, strategy + ' hides Similarity');
      }
      await strategyIs(s.page, 'context_aware');
      await waitText(s.page, 'headings, paragraphs');
      assert.equal(await has('Overlap:'), false);
      assert.equal(await has('Similarity Threshold'), false);
      await strategyIs(s.page, 'semantic');
      await waitText(s.page, 'same topic');
      assert.equal(await has('Overlap:'), false);
      assert.equal(await has('Similarity Threshold: 0.85'), true);
    } },
    { name: 'Developer never sees Similarity Threshold, not even for semantic', open: open('developer'), async run(s) {
      await ready(s.page);
      await strategyIs(s.page, 'semantic');
      await waitText(s.page, 'same topic');
      assert.equal((await labels(s.page)).some(x => x.startsWith('Similarity Threshold')), false);
      assert.equal((await labels(s.page)).some(x => x.startsWith('Overlap:')), false);
    } },
    { name: 'Lowering Chunk Size pulls Overlap down to Chunk Size minus 50 and caps the Overlap slider', open: open(), async run(s) {
      await ready(s.page);
      await fillNth(s.page, 'input[type=range]', 0, 150);
      await waitFor(s.page, () => [...document.querySelectorAll('label')].some(l => l.textContent.trim() === 'Overlap: 100'), 'Overlap 100');
      assert.ok((await labels(s.page)).includes('Chunk Size: 150'));
      assert.equal((await rangeAttrs(s.page, 1)).max, '100');
      await fillNth(s.page, 'input[type=range]', 0, 3000);
      await waitFor(s.page, () => [...document.querySelectorAll('label')].some(l => l.textContent.trim() === 'Chunk Size: 3000'), 'Chunk Size 3000');
      assert.equal((await rangeAttrs(s.page, 1)).max, '2000');
      assert.ok((await labels(s.page)).includes('Overlap: 100'), 'overlap is not raised again');
    } },
    { name: 'Start Ingest sends the collection, strategy and slider values as the form fields', open: open('engineer', {
      'POST /api/ingest/upload': json(202, { job_id: 'vfyjob', status: 'queued', files_queued: 1, collection: B }),
      'GET /api/ingest/job/*': json(200, { job_id: 'vfyjob', status: 'completed', files_total: 1, files_completed: 1, files_failed: 0, chunks_stored: 1, errors: [] }) }), async run(s) {
      await ready(s.page);
      await queueFiles(s.page, ['doc.txt']);
      await fillNth(s.page, 'select', 0, B);
      await strategyIs(s.page, 'semantic');
      await waitText(s.page, 'same topic');
      await fillNth(s.page, 'input[type=range]', 0, 2000);
      await fillNth(s.page, 'input[type=range]', 1, 40);
      await fillNth(s.page, 'input[type=range]', 2, 0.5);
      await press(s.page, 'Start Ingest');
      await waitFor(s.page, () => window.__forms.length === 1, 'the upload');
      const [form] = await forms(s.page);
      const get = k => form.filter(([n]) => n === k).map(([, v]) => v);
      assert.deepEqual(get('files'), ['file:doc.txt']);
      assert.deepEqual(get('collection'), [B]);
      assert.deepEqual(get('strategy'), ['semantic']);
      assert.deepEqual(get('chunk_size'), ['2000']);
      assert.deepEqual(get('min_chunk_size'), ['40']);
      assert.deepEqual(get('similarity_threshold'), ['0.5']);
      assert.deepEqual(get('chunk_overlap'), ['200']);
    } },
    { name: 'Import "+ New" modal ignores a blank name, creates with cosine and the default HNSW values, selects the new collection, and Cancel sends nothing', open: (() => {
      let lists = 0;
      return open('engineer', { 'GET /api/collections': () => { lists++; return json(200, { collections: lists === 1 ? COLS : [...COLS, { name: 'VfyUiNew', object_count: 0, index_type: 'flat', distance_metric: 'cosine', created_at: null, hnsw_config: null }] }); },
                                'POST /api/collections': json(201, { name: 'VfyUiNew' }) });
    })(), async run(s) {
      await ready(s.page);
      await press(s.page, '+ New');
      await waitFor(s.page, () => !!document.querySelector('.fixed.inset-0'), 'the modal');
      await press(s.page, 'Create');
      await fill(s.page, '.fixed input', '   ');
      await press(s.page, 'Create');
      assert.equal(callsTo(s, 'POST', '/api/collections').length, 0);
      assert.equal(await modalOpen(s.page), true);
      await press(s.page, 'Cancel');
      assert.equal(await modalOpen(s.page), false);
      assert.equal(callsTo(s, 'POST', '/api/collections').length, 0);
      await press(s.page, '+ New');
      await fill(s.page, '.fixed input', 'VfyUiNew');
      await fill(s.page, '.fixed select', 'flat');
      await press(s.page, 'Create');
      await waitFor(s.page, () => document.querySelectorAll('select')[0].value === 'VfyUiNew', 'the new collection selected');
      const posts = callsTo(s, 'POST', '/api/collections');
      assert.equal(posts.length, 1);
      assert.deepEqual(posts[0].body, { name: 'VfyUiNew', index_type: 'flat', distance_metric: 'cosine', hnsw_config: { efConstruction: 128, maxConnections: 64, ef: 64 } });
      assert.equal(await modalOpen(s.page), false);
    } },
  ];
}

function navigationCases() {
  const gated = ['/import', '/chunking', '/retrieval', '/goldstandard', '/transfer', '/help/transfer'];
  const goto = async (page, p) => { await page.goto(S.BASE + p, { waitUntil: 'domcontentloaded' }); };
  return [
    ...navMenuCases(),
    { name: 'Developer is sent back to Q&A from /collections and /health, but can open /transfer and /help/transfer', open: { role: 'developer', path: '/qa', routes: base() }, async run(s) {
      for (const p of ['/collections', '/health']) {
        await goto(s.page, p);
        await waitText(s.page, 'Ask a Question');
        await waitPath(s.page, '/qa');
      }
      await goto(s.page, '/transfer');
      await waitText(s.page, 'Export a collection');
      await waitPath(s.page, '/transfer');
      await goto(s.page, '/help/transfer');
      await waitText(s.page, 'Export and Import');
      await waitPath(s.page, '/help/transfer');
    } },
    { name: 'End User opening a Developer page directly is sent to Q&A (the API refuses those requests too, #25)', open: { role: 'end_user', path: '/qa', routes: base() }, async run(s) {
      for (const p of [...gated, '/collections', '/health']) {
        await goto(s.page, p);
        await waitText(s.page, 'Ask a Question');
        await waitPath(s.page, '/qa');
      }
    } },
  ];
}

// The nav's menus (#616): Q&A, then Data, Tune and Admin, then the account
// menu; each role keeps its pages, and a menu with none isn't shown. The menus
// follow the WAI-ARIA menu button pattern for the keyboard and screen readers.
function navMenuCases() {
  const DATA = { key: 'data', label: 'Data', entries: ['Import', 'Prepare', 'Transfer'] };
  const TUNE = { key: 'tune', label: 'Tune', entries: ['Chunking', 'Retrieval', 'Gold Standard'] };
  const ADMIN = { key: 'admin', label: 'Admin', entries: ['Collections', 'Users', 'Service keys', 'Groups', 'Audit', 'Health'] };
  const account = (username, badge) => ({ key: 'account', label: `${username} ${badge}`, entries: ['Account', 'Change password', 'Log out'] });
  const want = {
    end_user: [account('vfy-end-user', 'End User')],
    developer: [DATA, TUNE, account('vfy-developer', 'Developer')],
    engineer: [DATA, TUNE, ADMIN, account('vfy-engineer', 'AI Engineer')],
  };
  const name = { end_user: 'End User', developer: 'Developer', engineer: 'AI Engineer' };
  const BTN = k => `nav button[data-menu="${k}"]`;
  const ready = page => waitFor(page, () => document.querySelectorAll('nav button[data-menu]').length > 0, 'the nav');
  const expanded = (page, k) => page.$eval(BTN(k), b => b.getAttribute('aria-expanded'));
  const waitExpanded = (page, k, v) => waitFor(page, (sel, v) => document.querySelector(sel)?.getAttribute('aria-expanded') === v, `${k} aria-expanded=${v}`, BTN(k), v);
  const focused = page => page.evaluate(() => document.activeElement?.getAttribute('data-menu') || document.activeElement?.textContent.trim() || null);
  const waitFocused = (page, label) => waitFor(page, l => document.activeElement && (document.activeElement.getAttribute('data-menu') || document.activeElement.textContent.trim()) === l, `focus on ${label}`, label);
  const key = async (page, k, focus) => { await page.keyboard.press(k); await waitFocused(page, focus); };
  // What the nav marks as current: entries with aria-current and buttons with data-current.
  const marked = page => page.evaluate(() => ({
    current: [...document.querySelectorAll('nav [aria-current]')].map(e => [e.textContent.trim(), e.getAttribute('aria-current')]),
    buttons: [...document.querySelectorAll('nav [data-current]')].map(b => [b.dataset.menu, b.dataset.current]),
  }));
  const colour = (page, sel, label) => page.evaluate((sel, l) => {
    const e = [...document.querySelectorAll(sel)].find(x => x.textContent.trim() === l || x.dataset.menu === l);
    return e ? getComputedStyle(e).color : null;
  }, sel, label);
  return [
    ...['end_user', 'developer', 'engineer'].map(role => ({ name: `${name[role]} nav: Q&A, then ${want[role].map(m => m.key === 'account' ? 'the account menu' : m.label + ' (' + m.entries.join(', ') + ')').join(', ')}`, open: { role, path: '/qa', routes: base() }, async run(s) {
      await ready(s.page);
      const got = await readNav(s.page);
      assert.deepEqual(got.links, ['Q&A']);
      assert.deepEqual(got.menus, want[role]);
    } })),
    { name: 'A closed menu is a button with aria-haspopup=menu and aria-expanded=false and no entries; open, aria-controls names its role=menu, labelled by the button, of menuitems with tabindex=-1', open: { role: 'engineer', path: '/qa', routes: base() }, async run(s) {
      await ready(s.page);
      const closed = await s.page.$eval(BTN('data'), b => ({ type: b.type, popup: b.getAttribute('aria-haspopup'), expanded: b.getAttribute('aria-expanded'), controls: b.getAttribute('aria-controls'), hidden: [...b.querySelectorAll('[aria-hidden=true]')].map(x => x.textContent) }));
      assert.deepEqual(closed, { type: 'button', popup: 'menu', expanded: 'false', controls: null, hidden: ['\u25be'] });
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav [role=menu], nav [role=menuitem]').length), 0);
      await openMenu(s.page, 'data');
      const open = await s.page.$eval(BTN('data'), b => {
        const m = document.getElementById(b.getAttribute('aria-controls'));
        return { expanded: b.getAttribute('aria-expanded'), role: m.getAttribute('role'), labelledBy: m.getAttribute('aria-labelledby') === b.id && !!b.id,
                 items: [...m.children].map(e => [e.textContent.trim(), e.getAttribute('role'), e.getAttribute('tabindex')]) };
      });
      assert.deepEqual(open, { expanded: 'true', role: 'menu', labelledBy: true, items: [['Import', 'menuitem', '-1'], ['Prepare', 'menuitem', '-1'], ['Transfer', 'menuitem', '-1']] });
    } },
    { name: 'Keyboard: Enter, Space and ArrowDown open on the first entry, ArrowUp on the last; arrows wrap, Home and End jump; Escape closes and returns focus to the button; Tab closes', open: { role: 'developer', path: '/qa', routes: base() }, async run(s) {
      await ready(s.page);
      await s.page.focus(BTN('data'));
      await key(s.page, 'Enter', 'Import');
      assert.equal(await expanded(s.page, 'data'), 'true');
      await key(s.page, 'ArrowDown', 'Prepare');
      await key(s.page, 'ArrowDown', 'Transfer');
      await key(s.page, 'ArrowDown', 'Import');
      await key(s.page, 'ArrowUp', 'Transfer');
      await key(s.page, 'Home', 'Import');
      await key(s.page, 'End', 'Transfer');
      await key(s.page, 'Escape', 'data');
      assert.equal(await expanded(s.page, 'data'), 'false');
      await key(s.page, 'Space', 'Import');
      await key(s.page, 'Escape', 'data');
      await key(s.page, 'ArrowDown', 'Import');
      await key(s.page, 'Escape', 'data');
      await key(s.page, 'ArrowUp', 'Transfer');
      await s.page.keyboard.press('Tab');
      await waitExpanded(s.page, 'data', 'false');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav [role=menu]').length), 0);
      await s.page.focus(BTN('tune'));
      await key(s.page, 'Enter', 'Chunking');
      await key(s.page, 'ArrowDown', 'Retrieval');
      await s.page.keyboard.press('Enter');
      await waitPath(s.page, '/retrieval');
      await waitExpanded(s.page, 'tune', 'false');
    } },
    { name: 'Pointer: a click opens a menu and another closes it; opening a second menu closes the first; a click outside closes it; choosing an entry opens the page and closes the menu', open: { role: 'developer', path: '/qa', routes: base() }, async run(s) {
      await ready(s.page);
      await s.page.click(BTN('data'));
      await waitExpanded(s.page, 'data', 'true');
      await waitFocused(s.page, 'Import');
      await s.page.click(BTN('tune'));
      await waitExpanded(s.page, 'tune', 'true');
      assert.equal(await expanded(s.page, 'data'), 'false');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav [role=menu]').length), 1);
      await s.page.click('nav > span');
      await waitExpanded(s.page, 'tune', 'false');
      await s.page.click(BTN('data'));
      await waitExpanded(s.page, 'data', 'true');
      await s.page.click(BTN('data'));
      await waitExpanded(s.page, 'data', 'false');
      await s.page.click(BTN('data'));
      await waitExpanded(s.page, 'data', 'true');
      await s.page.click(`#${await s.page.$eval(BTN('data'), b => b.getAttribute('aria-controls'))} a:nth-child(3)`);
      await waitPath(s.page, '/transfer');
      await waitText(s.page, 'Export a collection');
      await waitExpanded(s.page, 'data', 'false');
    } },
    { name: 'On /qa the Q&A link is the current page, highlighted, and no menu is', open: { role: 'engineer', path: '/qa', routes: base() }, async run(s) {
      await ready(s.page);
      await waitText(s.page, 'Ask a Question');
      assert.deepEqual(await marked(s.page), { current: [['Q&A', 'page']], buttons: [] });
      assert.notEqual(await colour(s.page, 'nav a', 'Q&A'), await colour(s.page, 'nav button', 'data'));
    } },
    { name: 'On /retrieval the Tune menu is highlighted, and in it Retrieval is the current page', open: { role: 'developer', path: '/retrieval', routes: base() }, async run(s) {
      await ready(s.page);
      assert.deepEqual(await marked(s.page), { current: [], buttons: [['tune', 'true']] });
      assert.notEqual(await colour(s.page, 'nav button', 'tune'), await colour(s.page, 'nav button', 'data'));
      await openMenu(s.page, 'tune');
      assert.deepEqual((await marked(s.page)).current, [['Retrieval', 'page']]);
      assert.notEqual(await colour(s.page, 'nav [role=menuitem]', 'Retrieval'), await colour(s.page, 'nav [role=menuitem]', 'Chunking'));
    } },
    { name: 'On /account/password the account menu is highlighted, and in it Change password is the current page', open: { role: 'end_user', path: '/account/password', routes: base() }, async run(s) {
      await ready(s.page);
      assert.deepEqual(await marked(s.page), { current: [], buttons: [['account', 'true']] });
      await openMenu(s.page, 'account');
      assert.deepEqual((await marked(s.page)).current, [['Change password', 'page']]);
    } },
    { name: 'On /help/transfer, which no menu holds, nothing in the nav is highlighted', open: { role: 'developer', path: '/help/transfer', routes: base() }, async run(s) {
      await ready(s.page);
      await waitText(s.page, 'Export and Import');
      assert.deepEqual(await marked(s.page), { current: [], buttons: [] });
    } },
  ];
}

// Login, logout, setup, password changes (#25). The API is stubbed; the real
// login and the API's own refusals are checked in ui_criteria.js and 17_auth.sh.
function authCases() {
  const badge = { engineer: 'AI Engineer', developer: 'Developer', end_user: 'End User' };
  const user = (role, over = {}) => ({ username: 'vfy-' + role.replace('_', '-'), role, must_change_password: false, ...over });
  const loginForm = async (page, username, password) => {
    await fill(page, '#login-username', username);
    await fill(page, '#login-password', password);
    await press(page, 'Log in');
  };
  const submit = page => press(page, 'Change password', 'form button[type=submit]');
  return [
    { name: 'Logged out, any page shows the login page at /login with no nav and no role picker', open: { role: null, path: '/collections', routes: base() }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await waitPath(s.page, '/login');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav').length), 0);
      assert.equal(await bodyHas(s.page, 'Select your role'), false);
    } },
    ...['engineer', 'developer', 'end_user'].map(role => ({ name: `Logging in as ${badge[role]} opens /qa with the role badge and username from the API, stored nowhere in the browser`, open: { role: null, path: '/login', routes: base({ 'POST /api/auth/login': json(200, user(role)) }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await loginForm(s.page, 'VFY-User', 'a password of twelve');
      await waitPath(s.page, '/qa');
      await waitText(s.page, 'Ask a Question');
      assert.equal(await s.page.evaluate(() => document.querySelector('nav span.bg-blue-100')?.textContent.trim()), badge[role]);
      assert.equal(await s.page.evaluate(() => document.querySelector('[data-testid=nav-username]')?.textContent.trim()), user(role).username);
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/login').map(c => c.body), [{ username: 'VFY-User', password: 'a password of twelve' }]);
      assert.deepEqual(await s.page.evaluate(() => [Object.keys(sessionStorage), Object.keys(localStorage)]), [[], []]);
    } })),
    { name: 'A failed login shows the API\'s generic message, clears the password and stays on /login', open: { role: null, path: '/login', routes: base({ 'POST /api/auth/login': apiError(401, 'LOGIN_FAILED', 'The username or password is incorrect.') }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await loginForm(s.page, 'someone', 'wrong password!');
      await waitText(s.page, 'The username or password is incorrect.');
      assert.equal(await s.page.evaluate(() => document.querySelector('#login-password').value), '');
      await waitPath(s.page, '/login');
    } },
    { name: 'A throttled login says to wait', open: { role: null, path: '/login', routes: base({ 'POST /api/auth/login': apiError(429, 'LOGIN_THROTTLED', 'Too many failed logins. Wait 15 minutes and try again.') }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await loginForm(s.page, 'someone', 'wrong password!');
      await waitText(s.page, 'Wait 15 minutes');
    } },
    { name: 'Log out calls the API and returns to the login page', open: { role: 'developer', path: '/qa', routes: base({ 'POST /api/auth/logout': json(200, { status: 'logged_out' }) }) }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      await chooseFromMenu(s.page, 'account', 'Log out');
      await waitText(s.page, 'Log in to continue');
      await waitPath(s.page, '/login');
      assert.equal(callsTo(s, 'POST', '/api/auth/logout').length, 1);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav').length), 0);
    } },
    { name: 'Before setup, every page shows how to create the first Engineer and nothing else', open: { role: null, path: '/qa', routes: base({ 'GET /api/auth/status': json(200, { setup_required: true }) }) }, async run(s) {
      await waitText(s.page, 'Not set up yet');
      await waitText(s.page, 'docker compose exec api python -m auth bootstrap <username>');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav, form').length), 0);
      assert.equal(callsTo(s, 'GET', '/api/auth/me').length, 0);
    } },
    { name: 'A due password change shows only the password page; a mismatch is caught before sending; the change opens /qa', open: { role: null, path: '/collections', routes: base({
      'GET /api/auth/me': json(200, user('developer', { must_change_password: true })),
      'POST /api/auth/password': json(200, { status: 'changed', ...user('developer') }),
    }) }, async run(s) {
      await waitPath(s.page, '/account/password');
      await waitText(s.page, 'password was generated for you');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav').length), 0);
      await fill(s.page, '#current-password', 'generated-one');
      await fill(s.page, '#new-password', 'my new password');
      await fill(s.page, '#confirm-password', 'my new passwor');
      await submit(s.page);
      await waitText(s.page, 'The new passwords do not match.');
      assert.equal(callsTo(s, 'POST', '/api/auth/password').length, 0);
      await fill(s.page, '#confirm-password', 'my new password');
      await submit(s.page);
      await waitPath(s.page, '/qa');
      await waitText(s.page, 'Ask a Question');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/password').map(c => c.body), [{ current_password: 'generated-one', new_password: 'my new password' }]);
    } },
    { name: 'Change password in the account menu opens the form; the API\'s rule message is shown; success says other sessions ended', open: { role: 'end_user', path: '/qa', routes: base({
      'POST /api/auth/password': call => call.body.new_password === 'short' ? apiError(422, 'INVALID_PASSWORD', 'The password must be at least 12 characters.') : json(200, { status: 'changed', ...user('end_user') }),
    }) }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      await chooseFromMenu(s.page, 'account', 'Change password');
      await waitPath(s.page, '/account/password');
      for (const [id, v] of [['#current-password', 'the old one!'], ['#new-password', 'short'], ['#confirm-password', 'short']]) await fill(s.page, id, v);
      await submit(s.page);
      await waitText(s.page, 'at least 12 characters');
      for (const [id, v] of [['#new-password', 'long enough now'], ['#confirm-password', 'long enough now']]) await fill(s.page, id, v);
      await submit(s.page);
      await waitText(s.page, 'Your other sessions were logged out.');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav').length), 1);
    } },
    { name: 'An API answer 401 AUTH_REQUIRED on any page returns to the login page', open: { role: 'engineer', path: '/collections', routes: base({ 'GET /api/collections': apiError(401, 'AUTH_REQUIRED', 'Log in to use this.') }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await waitPath(s.page, '/login');
    } },
    { name: 'An API answer 403 PASSWORD_CHANGE_REQUIRED returns to the password page', open: { role: 'engineer', path: '/collections', routes: base({ 'GET /api/collections': apiError(403, 'PASSWORD_CHANGE_REQUIRED', 'Change your password before doing anything else.') }) }, async run(s) {
      await waitPath(s.page, '/account/password');
      await waitText(s.page, 'password was generated for you');
    } },
  ];
}

// The Users page (PR 2 of #25): Engineers manage accounts. The API is stubbed
// with a small in-memory list; the real routes are checked in 17_auth.sh.
function usersCases() {
  const ME = 'vfy-engineer';
  const row = (username, role, over = {}) => ({ username, role, enabled: true, must_change_password: false, created_at: '2026-10-01T12:00:00Z', ...over });
  const usersApi = (extra = {}) => {
    const list = [row('vfy-developer', 'developer'), row(ME, 'engineer'), row('vfy-off', 'end_user', { enabled: false, must_change_password: true })];
    const find = call => list.find(u => u.username === decodeURIComponent(call.path.split('/')[4]));
    return base({
      'GET /api/auth/users': () => json(200, { users: list.map(u => ({ ...u })) }),
      'POST /api/auth/users': call => {
        const user = row(call.body.username.toLowerCase(), call.body.role, { must_change_password: true });
        list.push(user);
        return json(201, { user, password: 'GeneratedOnce-1234567890' });
      },
      'POST /api/auth/users/*': call => {
        const user = find(call), action = call.path.split('/')[5];
        if (!user) return apiError(404, 'USER_NOT_FOUND', 'There is no user.');
        if (action === 'reset-password') { user.must_change_password = true; return json(200, { user, password: 'ResetOnce-0987654321ab' }); }
        if (action === 'role') user.role = call.body.role;
        if (action === 'disable') user.enabled = false;
        if (action === 'enable') user.enabled = true;
        return json(200, { user });
      },
      ...extra,
    });
  };
  // Reset password, Disable and a role change ask first (#551): `dialog.answer`
  // says whether a confirmation is accepted (yes by default), `dialog.seen` keeps
  // what was asked.
  const open = (extra = {}, dialog = { answer: () => true, seen: [] }) => ({ role: 'engineer', path: '/users', routes: usersApi(extra),
    onDialog: async d => { dialog.seen.push(d.message()); if (dialog.answer(d.message())) await d.accept(); else await d.dismiss(); } });
  const othersAccepted = { answer: m => !m.includes('your own'), seen: [] }, allCancelled = { answer: () => false, seen: [] };
  const rowTexts = page => page.evaluate(() => [...document.querySelectorAll('tbody tr')].map(r => [...r.querySelectorAll('td')].map(c => c.textContent.trim())));
  // The row controls are disabled while a change is in flight, and a click on a
  // disabled button does nothing. The one-time password shows before the list
  // has reloaded and the controls are enabled again, so wait for that first.
  const settled = page => waitFor(page, () => ![...document.querySelectorAll('tbody button, tbody select')].some(e => e.disabled), 'the row controls to be enabled');
  const rowPress = async (page, username, label) => {
    await settled(page);
    const done = await page.evaluate((u, t) => {
      const b = [...document.querySelectorAll(`tr[data-username="${u}"] button`)].find(x => x.textContent.trim() === t);
      if (!b) return false; b.click(); return true;
    }, username, label);
    if (!done) throw new Error(`no "${label}" button in the row of ${username}`);
  };
  const rowButtons = (page, username) => page.evaluate(u => [...document.querySelectorAll(`tr[data-username="${u}"] button`)].map(b => b.textContent.trim()), username);
  const goto = async (page, p) => { await page.goto(S.BASE + p, { waitUntil: 'domcontentloaded' }); };
  return [
    { name: 'Engineer\'s Admin menu has Users, which opens the Users page', open: { role: 'engineer', path: '/qa', routes: usersApi() }, async run(s) {
      await waitFor(s.page, () => document.querySelectorAll('nav a').length > 0, 'the nav');
      assert.deepEqual(await nav(s.page), ['Q&A', 'Import', 'Prepare', 'Transfer', 'Chunking', 'Retrieval', 'Gold Standard', 'Collections', 'Users', 'Service keys', 'Groups', 'Audit', 'Health']);
      await chooseFromMenu(s.page, 'admin', 'Users');
      await waitPath(s.page, '/users');
      await waitText(s.page, 'vfy-developer');
    } },
    ...['developer', 'end_user'].map(role => ({ name: `${role === 'developer' ? 'Developer' : 'End User'} has no Users link and is sent from /users to Q&A`, open: { role, path: '/qa', routes: base() }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      assert.equal((await nav(s.page)).includes('Users'), false);
      await goto(s.page, '/users');
      await waitText(s.page, 'Ask a Question');
      await waitPath(s.page, '/qa');
      assert.equal(callsTo(s, 'GET', '/api/auth/users').length, 0);
    } })),
    { name: 'The list shows each account; the own row has no Reset password', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      const heads = await s.page.evaluate(() => [...document.querySelectorAll('thead th')].map(t => t.textContent.trim()));
      assert.deepEqual(heads, ['Username', 'Role', 'Status', 'Password', 'Two-step', 'Created', '']);
      const date = await s.page.evaluate(v => new Date(v).toLocaleDateString(), '2026-10-01T12:00:00Z');
      const rows = await rowTexts(s.page);
      assert.deepEqual(rows.map(r => [r[0], r[2], r[3], r[4], r[5]]), [['vfy-developer', 'Enabled', 'Set', 'Off', date], [ME + ' (you)', 'Enabled', 'Set', 'Off', date], ['vfy-off', 'Disabled', 'Change due', 'Off', date]]);
      assert.deepEqual(await s.page.evaluate(() => [...document.querySelectorAll('tbody select')].map(x => x.value)), ['developer', 'engineer', 'end_user']);
      assert.deepEqual(await rowButtons(s.page, 'vfy-developer'), ['Reset password', 'Disable']);
      assert.deepEqual(await rowButtons(s.page, ME), ['Disable']);
      assert.ok(await bodyHas(s.page, 'Use Change password for your own'));
      assert.deepEqual(await rowButtons(s.page, 'vfy-off'), ['Reset password', 'Enable']);
    } },
    { name: 'Create user sends the name and role, shows the generated password once, and Done removes it', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      await fill(s.page, '#new-username', 'New.Person');
      await fill(s.page, '#new-role', 'developer');
      await press(s.page, 'Create user');
      await waitText(s.page, 'GeneratedOnce-1234567890');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/users').map(c => c.body), [{ username: 'New.Person', role: 'developer' }]);
      await waitText(s.page, 'shown only once');
      await waitFor(s.page, () => !!document.querySelector('tr[data-username="new.person"]'), 'the new row');
      assert.equal(await s.page.evaluate(() => document.querySelector('#new-username').value), '');
      assert.deepEqual(await s.page.evaluate(() => [Object.keys(sessionStorage), Object.keys(localStorage)]), [[], []]);
      await press(s.page, 'Done');
      await waitText(s.page, 'GeneratedOnce-1234567890', true);
    } },
    { name: 'Reset password of another account shows its new password once', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      await rowPress(s.page, 'vfy-developer', 'Reset password');
      await waitText(s.page, 'ResetOnce-0987654321ab');
      assert.equal(callsTo(s, 'POST', '/api/auth/users/vfy-developer/reset-password').length, 1);
      await waitFor(s.page, () => document.querySelector('tr[data-username="vfy-developer"] td:nth-child(4)').textContent.trim() === 'Change due', 'the change-due mark');
    } },
    { name: 'Changing a role, Disable and Enable call the API for that account', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      await fill(s.page, 'select[aria-label="Role of vfy-developer"]', 'end_user');
      await waitFor(s.page, () => document.querySelector('select[aria-label="Role of vfy-developer"]').value === 'end_user', 'the new role');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/users/vfy-developer/role').map(c => c.body), [{ role: 'end_user' }]);
      await rowPress(s.page, 'vfy-developer', 'Disable');
      await waitFor(s.page, () => document.querySelector('tr[data-username="vfy-developer"] td:nth-child(3)').textContent.trim() === 'Disabled', 'Disabled');
      await rowPress(s.page, 'vfy-off', 'Enable');
      await waitFor(s.page, () => document.querySelector('tr[data-username="vfy-off"] td:nth-child(3)').textContent.trim() === 'Enabled', 'Enabled');
      assert.equal(callsTo(s, 'POST', '/api/auth/users/vfy-developer/disable').length, 1);
      assert.equal(callsTo(s, 'POST', '/api/auth/users/vfy-off/enable').length, 1);
    } },
    { name: 'A refusal (the last Engineer) shows the API\'s message and reloads the list', open: open({
      'POST /api/auth/users/vfy-engineer/disable': apiError(409, 'LAST_ENGINEER', "'vfy-engineer' is the last enabled engineer; make another engineer first."),
    }), async run(s) {
      await waitText(s.page, 'vfy-off');
      const before = callsTo(s, 'GET', '/api/auth/users').length;
      await rowPress(s.page, ME, 'Disable');
      await waitText(s.page, 'is the last enabled engineer');
      await waitFor(s.page, () => document.querySelector('[role=alert]') !== null, 'the alert');
      assert.ok(callsTo(s, 'GET', '/api/auth/users').length > before, 'the list was reloaded');
      assert.equal(await s.page.evaluate(() => document.querySelector('tr[data-username="vfy-engineer"] td:nth-child(3)').textContent.trim()), 'Enabled');
    } },
    { name: 'Reset password, Disable and a role change ask first, worded for the account; Enable asks nothing', open: open({}, othersAccepted), async run(s) {
      await waitText(s.page, 'vfy-off');
      const status = (u, want) => waitFor(s.page, (n, w) => document.querySelector(`tr[data-username="${n}"] td:nth-child(3)`).textContent.trim() === w, `${u} ${want}`, u, want);
      await fill(s.page, 'select[aria-label="Role of vfy-developer"]', 'end_user');
      await waitFor(s.page, () => document.querySelector('select[aria-label="Role of vfy-developer"]').value === 'end_user', 'the new role');
      await rowPress(s.page, 'vfy-developer', 'Disable');
      await status('vfy-developer', 'Disabled');
      await rowPress(s.page, 'vfy-off', 'Reset password');
      await waitText(s.page, 'ResetOnce-0987654321ab');
      await rowPress(s.page, 'vfy-off', 'Enable');
      await status('vfy-off', 'Enabled');
      await settled(s.page);
      await fill(s.page, `select[aria-label="Role of ${ME}"]`, 'developer');
      await rowPress(s.page, ME, 'Disable');
      await settled(s.page);
      assert.deepEqual(othersAccepted.seen, [
        'Change the role of vfy-developer to End User?',
        "Disable vfy-developer? Their sessions end and they can't log in until enabled.",
        'Reset the password of vfy-off? Their sessions end and they must change the new password at their next login.',
        'Change your own role to Developer? You will lose access to the Users page.',
        "Disable your own account? You will be logged out and can't log in again until another AI Engineer enables you.",
      ]);
      for (const action of ['vfy-developer/role', 'vfy-developer/disable', 'vfy-off/reset-password', 'vfy-off/enable']) assert.equal(callsTo(s, 'POST', `/api/auth/users/${action}`).length, 1, action);
      assert.equal(s.calls.filter(c => c.method === 'POST' && c.path.startsWith(`/api/auth/users/${ME}/`)).length, 0);
      assert.equal(await s.page.evaluate(n => document.querySelector(`select[aria-label="Role of ${n}"]`).value, ME), 'engineer');
    } },
    { name: 'A cancelled role change, Disable or Reset password sends nothing', open: open({}, allCancelled), async run(s) {
      await waitText(s.page, 'vfy-off');
      await fill(s.page, 'select[aria-label="Role of vfy-developer"]', 'end_user');
      await rowPress(s.page, 'vfy-developer', 'Disable');
      await rowPress(s.page, 'vfy-developer', 'Reset password');
      // A dismissed confirmation is answered inside the click, so nothing can be
      // in flight; the pause only gives a wrongly sent request time to be seen.
      await new Promise(r => setTimeout(r, 300));
      assert.equal(allCancelled.seen.length, 3);
      assert.equal(s.calls.filter(c => c.method === 'POST' && c.path.startsWith('/api/auth/users/')).length, 0);
      assert.equal(await s.page.evaluate(() => document.querySelector('select[aria-label="Role of vfy-developer"]').value), 'developer');
      assert.equal(await s.page.evaluate(() => document.querySelector('tr[data-username="vfy-developer"] td:nth-child(3)').textContent.trim()), 'Enabled');
    } },
    { name: 'A list that cannot be loaded says so', open: open({ 'GET /api/auth/users': apiError(500, 'INTERNAL_ERROR', 'Synthetic failure.') }), async run(s) {
      await waitText(s.page, 'Could not load the users: Synthetic failure.');
    } },
    // The page re-reads the session after a change to the Engineer's own account:
    // a demoted Engineer leaves the page, a disabled one is logged out. The stub
    // answers as the API would once the change applies (reviewer, PR #550).
    ...[['demotes themselves', 'role', { role: 'developer' }, '/qa', 'Ask a Question'],
        ['disables themselves', 'disable', null, '/login', 'Log in to continue']].map(([what, action, body, where, landmark]) => {
      const me = { role: 'engineer', enabled: true };
      const gone = () => !me.enabled ? apiError(401, 'AUTH_REQUIRED', 'Log in to use this.') : null;
      const notEngineer = () => me.role !== 'engineer' ? apiError(403, 'FORBIDDEN', 'This needs the engineer role.') : null;
      return { name: `An Engineer who ${what} on the Users page is sent to ${where}`, open: open({
        'GET /api/auth/me': () => gone() || json(200, { username: ME, role: me.role, must_change_password: false }),
        'GET /api/auth/users': () => gone() || notEngineer() || json(200, { users: [row('vfy-developer', 'developer'), row(ME, me.role, { enabled: me.enabled }), row('vfy-eng2', 'engineer')] }),
        [`POST /api/auth/users/${ME}/${action}`]: call => {
          if (action === 'role') me.role = call.body.role; else me.enabled = false;
          return json(200, { user: row(ME, me.role, { enabled: me.enabled }) });
        },
      }), async run(s) {
        await waitText(s.page, 'vfy-eng2');
        if (action === 'role') await fill(s.page, `select[aria-label="Role of ${ME}"]`, body.role);
        else await rowPress(s.page, ME, 'Disable');
        await waitPath(s.page, where);
        await waitText(s.page, landmark);
        assert.equal(callsTo(s, 'POST', `/api/auth/users/${ME}/${action}`).length, 1);
        if (action === 'role') assert.equal((await nav(s.page)).includes('Users'), false);
      } };
    }),
  ];
}

// Two-step verification (#607): the Account page's set-up, recovery codes and
// turn-off, the login's code step, a forced set-up, and the Users page's
// column, reset and switch. The API is stubbed; the real routes are checked
// in 17_auth.sh (auth_stack.py mfa) and test_auth.py.
function mfaCases() {
  const SECRET = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP';
  const CODES = Array.from({ length: 10 }, (_, i) => `aaaa-bbbb-cccc-dd${String(i).padStart(2, '2')}`.slice(0, 19));
  const off = { enrolled: false, enrolled_at: null, required: false, recovery_codes_remaining: 0 };
  const on = { enrolled: true, enrolled_at: '2026-11-16T12:00:00Z', required: false, recovery_codes_remaining: 10 };
  const me = (role, over = {}) => ({ username: 'vfy-' + role.replace('_', '-'), role, must_change_password: false, ...over });
  const row = (username, role, over = {}) => ({ username, role, enabled: true, must_change_password: false, created_at: '2026-10-01T12:00:00Z', mfa_enrolled: false, ...over });
  // Reset two-step asks first (#779): each Users case below keeps what was asked.
  const RESET2_ASK = 'Reset the two-step verification of vfy-developer? Their sessions end and they must log in again with their password alone.';
  const resetAccepted = { seen: [] }, resetCancelled = { seen: [] };
  const dialogTo = (d, accept) => async dlg => { d.seen.push(dlg.message()); if (accept) await dlg.accept(); else await dlg.dismiss(); };
  return [
    { name: 'The account menu has Account, which opens the two-step set-up: a QR code, the key as text, and the codes once', open: { role: 'developer', path: '/qa', routes: base({
      'GET /api/auth/mfa': json(200, off),
      'POST /api/auth/mfa/enroll': json(200, { secret: SECRET, otpauth_uri: `otpauth://totp/RAG%20Platform:vfy-developer?secret=${SECRET}&issuer=RAG%20Platform&algorithm=SHA1&digits=6&period=30` }),
      'POST /api/auth/mfa/enroll/confirm': json(200, { recovery_codes: CODES, status: on }),
    }) }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      await chooseFromMenu(s.page, 'account', 'Account');
      await waitPath(s.page, '/account');
      await waitText(s.page, 'Two-step verification is off');
      await press(s.page, 'Set up');
      await waitFor(s.page, () => !!document.querySelector('[data-testid=mfa-setup] img[src^="data:image/"]'), 'the QR code drawn in the page');
      assert.equal(await s.page.evaluate(() => document.querySelector('[data-testid=mfa-secret]').textContent.trim()), SECRET);
      await fill(s.page, '#mfa-confirm-code', '123456');
      await press(s.page, 'Confirm');
      await waitFor(s.page, () => !!document.querySelector('[data-testid=recovery-codes]'), 'the recovery codes');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/mfa/enroll/confirm').map(c => c.body), [{ code: '123456' }]);
      await waitText(s.page, CODES[9]);
      await waitText(s.page, 'shown only once');
      assert.deepEqual(await s.page.evaluate(() => [Object.keys(sessionStorage), Object.keys(localStorage)]), [[], []]);
      await press(s.page, 'Done');
      await waitText(s.page, CODES[0], true);
      await waitText(s.page, '10 of 10 recovery codes left');
    } },
    { name: 'Enrolled: regenerate shows a new set once; Turn off sends the password and code', open: { role: 'developer', path: '/account', routes: base({
      'GET /api/auth/mfa': json(200, on),
      'POST /api/auth/mfa/recovery-codes': json(200, { recovery_codes: CODES, status: on }),
      'POST /api/auth/mfa/disable': json(200, { status: off }),
    }) }, async run(s) {
      await waitText(s.page, '10 of 10 recovery codes left');
      await press(s.page, 'Regenerate recovery codes');
      await fill(s.page, '#mfa-regenerate-code', '654321');
      await press(s.page, 'Get new recovery codes');
      await waitText(s.page, CODES[3]);
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/mfa/recovery-codes').map(c => c.body), [{ code: '654321' }]);
      await press(s.page, 'Done');
      await press(s.page, 'Turn off');
      await fill(s.page, '#mfa-disable-password', 'my password here');
      await fill(s.page, '#mfa-disable-code', CODES[0]);
      await press(s.page, 'Turn off', 'form button[type=submit]');
      await waitText(s.page, 'Two-step verification is off');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/mfa/disable').map(c => c.body), [{ password: 'my password here', code: CODES[0] }]);
    } },
    { name: 'While two-step verification is required, Turn off isn\'t offered', open: { role: 'developer', path: '/account', routes: base({
      'GET /api/auth/mfa': json(200, { ...on, required: true }),
    }) }, async run(s) {
      await waitText(s.page, 'Regenerate recovery codes');
      assert.equal(await bodyHas(s.page, 'Turn off'), false);
    } },
    { name: 'A right password asks for a code; a wrong code shows the API\'s message; the right one opens /qa', open: { role: null, path: '/login', routes: base({
      'POST /api/auth/login': json(200, { mfa_required: true }),
      'POST /api/auth/login/mfa': call => call.body.code === '111111' ? json(200, me('developer', { mfa_enrolled: true })) : apiError(401, 'MFA_FAILED', 'The code is incorrect.'),
    }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await fill(s.page, '#login-username', 'vfy-developer');
      await fill(s.page, '#login-password', 'a password of twelve');
      await press(s.page, 'Log in');
      await waitFor(s.page, () => !!document.querySelector('#login-code'), 'the code step');
      await fill(s.page, '#login-code', '000000');
      await press(s.page, 'Verify');
      await waitText(s.page, 'The code is incorrect.');
      assert.equal(await s.page.evaluate(() => document.querySelector('#login-code').value), '');
      await fill(s.page, '#login-code', '111111');
      await press(s.page, 'Verify');
      await waitPath(s.page, '/qa');
      await waitText(s.page, 'Ask a Question');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/login/mfa').map(c => c.body), [{ code: '000000' }, { code: '111111' }]);
    } },
    // A login that opens a session carries the switch as mfa_required (#607 review):
    // false, or true while required for everyone, it opens /qa, never the code step.
    ...[false, true].map(required => ({ name: `A login answered with a user and mfa_required ${required} opens /qa without a code step`, open: { role: null, path: '/login', routes: base({
      'POST /api/auth/login': json(200, me('developer', { mfa_enrolled: required, mfa_required: required, mfa_enrollment_required: false })),
    }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await fill(s.page, '#login-username', 'vfy-developer');
      await fill(s.page, '#login-password', 'a password of twelve');
      await press(s.page, 'Log in');
      await waitPath(s.page, '/qa');
      await waitText(s.page, 'Ask a Question');
      assert.equal(await s.page.evaluate(() => !!document.querySelector('#login-code')), false);
      assert.equal(callsTo(s, 'POST', '/api/auth/login/mfa').length, 0);
    } })),
    { name: 'An expired challenge returns to the password step', open: { role: null, path: '/login', routes: base({
      'POST /api/auth/login': json(200, { mfa_required: true }),
      'POST /api/auth/login/mfa': apiError(401, 'MFA_CHALLENGE_INVALID', 'Your sign-in expired. Log in again.'),
    }) }, async run(s) {
      await waitText(s.page, 'Log in to continue');
      await fill(s.page, '#login-username', 'vfy-developer');
      await fill(s.page, '#login-password', 'a password of twelve');
      await press(s.page, 'Log in');
      await waitFor(s.page, () => !!document.querySelector('#login-code'), 'the code step');
      await fill(s.page, '#login-code', '123456');
      await press(s.page, 'Verify');
      await waitText(s.page, 'Your sign-in expired');
      await waitFor(s.page, () => !!document.querySelector('#login-password'), 'the password step again');
    } },
    { name: 'A required set-up shows only the account page, with Log out; an API answer MFA_ENROLLMENT_REQUIRED returns to it', open: { role: null, path: '/collections', routes: base({
      'GET /api/auth/me': json(200, me('developer', { mfa_required: true, mfa_enrollment_required: true })),
      'GET /api/auth/mfa': json(200, { ...off, required: true }),
    }) }, async run(s) {
      await waitPath(s.page, '/account');
      await waitText(s.page, 'required for every account');
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('nav').length), 0);
      await waitText(s.page, 'Log out');
    } },
    { name: 'An API answer 403 MFA_ENROLLMENT_REQUIRED on any page opens the account page', open: { role: 'engineer', path: '/collections', routes: base({
      'GET /api/collections': apiError(403, 'MFA_ENROLLMENT_REQUIRED', 'Set up two-step verification before doing anything else.'),
      'GET /api/auth/mfa': json(200, { ...off, required: true }),
    }) }, async run(s) {
      await waitPath(s.page, '/account');
      await waitText(s.page, 'required for every account');
    } },
    { name: 'Users page: the Two-step column, Reset two-step on enrolled rows but the own, and the switch', open: { role: 'engineer', path: '/users', routes: (() => {
      const list = [row('vfy-developer', 'developer', { mfa_enrolled: true }), row('vfy-engineer', 'engineer', { mfa_enrolled: true }), row('vfy-off', 'end_user')];
      return base({
        'GET /api/auth/users': () => json(200, { users: list.map(u => ({ ...u })) }),
        'POST /api/auth/users/vfy-developer/reset-mfa': () => { list[0].mfa_enrolled = false; return json(200, { user: list[0] }); },
        'POST /api/auth/mfa/policy': apiError(409, 'MFA_ENROLL_FIRST', 'Set up two-step verification for your own account first, on the Account page.'),
      });
    })(), onDialog: dialogTo(resetAccepted, true) }, async run(s) {
      await waitText(s.page, 'vfy-off');
      const buttons = u => s.page.evaluate(n => [...document.querySelectorAll(`tr[data-username="${n}"] button`)].map(b => b.textContent.trim()), u);
      assert.deepEqual(await buttons('vfy-developer'), ['Reset password', 'Disable', 'Reset two-step']);
      assert.deepEqual(await buttons('vfy-engineer'), ['Disable']);
      assert.deepEqual(await buttons('vfy-off'), ['Reset password', 'Disable']);
      await s.page.evaluate(() => [...document.querySelectorAll('tr[data-username="vfy-developer"] button')].find(b => b.textContent.trim() === 'Reset two-step').click());
      await waitFor(s.page, () => document.querySelector('tr[data-username="vfy-developer"] td:nth-child(5)').textContent.trim() === 'Off', 'Off after the reset');
      assert.equal(callsTo(s, 'POST', '/api/auth/users/vfy-developer/reset-mfa').length, 1);
      assert.deepEqual(resetAccepted.seen, [RESET2_ASK]);
      await s.page.click('#mfa-required');
      await waitText(s.page, 'for your own account first');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/mfa/policy').map(c => c.body), [{ required: true }]);
      assert.equal(await s.page.evaluate(() => document.querySelector('#mfa-required').checked), false);
    } },
    { name: 'A cancelled Reset two-step sends nothing', open: { role: 'engineer', path: '/users', routes: base({
      'GET /api/auth/users': () => json(200, { users: [row('vfy-developer', 'developer', { mfa_enrolled: true }), row('vfy-engineer', 'engineer', { mfa_enrolled: true })] }),
    }), onDialog: dialogTo(resetCancelled, false) }, async run(s) {
      await waitText(s.page, 'vfy-developer');
      await s.page.evaluate(() => [...document.querySelectorAll('tr[data-username="vfy-developer"] button')].find(b => b.textContent.trim() === 'Reset two-step').click());
      // A dismissed confirmation is answered inside the click; the pause only gives a wrongly sent request time to be seen.
      await new Promise(r => setTimeout(r, 300));
      assert.deepEqual(resetCancelled.seen, [RESET2_ASK]);
      assert.equal(s.calls.filter(c => c.method === 'POST' && c.path.startsWith('/api/auth/users/')).length, 0);
      assert.equal(await s.page.evaluate(() => document.querySelector('tr[data-username="vfy-developer"] td:nth-child(5)').textContent.trim()), 'On');
    } },
  ];
}

// The Service keys page (PR 3 of #25): Engineers manage service principals and
// their API keys. The API is stubbed with a small in-memory list; the real
// routes are checked in 17_auth.sh.
function serviceKeysCases() {
  const SECRET = 'rag_newkey00000a_' + 'S'.repeat(43);
  const key = (id, over = {}) => ({ id, label: '', created_at: '2026-10-01T12:00:00Z', expires_at: '2026-12-30T12:00:00Z', revoked_at: null, last_used_at: null, status: 'active', ...over });
  const principal = (name, role, over = {}) => ({ name, role, enabled: true, created_at: '2026-10-01T12:00:00Z', keys: [], ...over });
  const keysApi = (extra = {}) => {
    const list = [
      principal('vfy-svc', 'developer', { keys: [key('activekey0001', { label: 'nightly', last_used_at: '2026-10-20T08:00:00Z' }), key('expiredkey001', { status: 'expired' }), key('revokedkey01', { status: 'revoked', revoked_at: '2026-10-05T00:00:00Z' })] }),
      principal('vfy-off', 'end_user', { enabled: false }),
    ];
    const find = call => list.find(p => p.name === decodeURIComponent(call.path.split('/')[4]));
    return base({
      'GET /api/auth/service-principals': () => json(200, { principals: JSON.parse(JSON.stringify(list)) }),
      'POST /api/auth/service-principals': call => {
        const p = principal(call.body.name.toLowerCase(), call.body.role);
        list.push(p);
        return json(201, { principal: p });
      },
      'POST /api/auth/service-principals/*': call => {
        const p = find(call), parts = call.path.split('/');
        if (!p) return apiError(404, 'PRINCIPAL_NOT_FOUND', 'There is no service principal.');
        if (parts[5] === 'keys' && parts.length === 6) {
          const k = key('newkey00000a', { label: call.body.label });
          p.keys.unshift(k);
          return json(201, { principal: p, key: k, secret: SECRET });
        }
        if (parts[5] === 'keys' && parts[7] === 'revoke') {
          const k = p.keys.find(x => x.id === parts[6]);
          if (!k) return apiError(404, 'KEY_NOT_FOUND', 'No such key.');
          k.status = 'revoked'; k.revoked_at = '2026-10-28T00:00:00Z';
        }
        if (parts[5] === 'role') p.role = call.body.role;
        if (parts[5] === 'disable') p.enabled = false;
        if (parts[5] === 'enable') p.enabled = true;
        return json(200, { principal: p });
      },
      ...extra,
    });
  };
  const open = (extra = {}) => ({ role: 'engineer', path: '/service-keys', routes: keysApi(extra) });
  const keyRows = (page, name) => page.evaluate(n => [...document.querySelectorAll(`section[data-principal="${n}"] tbody tr`)].map(r => [...r.querySelectorAll('td')].map(c => c.textContent.trim())), name);
  const sectionPress = async (page, name, label) => {
    const done = await page.evaluate((n, t) => {
      const b = [...document.querySelectorAll(`section[data-principal="${n}"] button`)].find(x => x.textContent.trim() === t);
      if (!b) return false; b.click(); return true;
    }, name, label);
    if (!done) throw new Error(`no "${label}" button for ${name}`);
  };
  const status = (page, name) => page.evaluate(n => document.querySelector(`section[data-principal="${n}"] [data-testid=principal-status]`)?.textContent.trim(), name);
  const goto = async (page, p) => { await page.goto(S.BASE + p, { waitUntil: 'domcontentloaded' }); };
  return [
    { name: 'Engineer\'s Admin menu has Service keys after Users, which opens the page', open: { role: 'engineer', path: '/qa', routes: keysApi() }, async run(s) {
      await waitFor(s.page, () => document.querySelectorAll('nav a').length > 0, 'the nav');
      const admin = (await readNav(s.page)).menus.find(m => m.key === 'admin').entries;
      assert.equal(admin.indexOf('Service keys'), admin.indexOf('Users') + 1);
      await chooseFromMenu(s.page, 'admin', 'Service keys');
      await waitPath(s.page, '/service-keys');
      await waitText(s.page, 'vfy-svc');
    } },
    ...['developer', 'end_user'].map(role => ({ name: `${role === 'developer' ? 'Developer' : 'End User'} has no Service keys link and is sent from /service-keys to Q&A`, open: { role, path: '/qa', routes: base() }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      assert.equal((await nav(s.page)).includes('Service keys'), false);
      await goto(s.page, '/service-keys');
      await waitText(s.page, 'Ask a Question');
      await waitPath(s.page, '/qa');
      assert.equal(callsTo(s, 'GET', '/api/auth/service-principals').length, 0);
    } })),
    { name: 'The list shows each principal and its keys; only active keys can be revoked; rotation is explained', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      const day = v => s.page.evaluate(x => new Date(x).toLocaleDateString(), v);
      assert.deepEqual(await keyRows(s.page, 'vfy-svc'), [
        ['activekey0001', 'nightly', await day('2026-10-01T12:00:00Z'), await day('2026-12-30T12:00:00Z'), await day('2026-10-20T08:00:00Z'), 'Active', 'Revoke'],
        ['expiredkey001', '', await day('2026-10-01T12:00:00Z'), await day('2026-12-30T12:00:00Z'), 'never', 'Expired', ''],
        ['revokedkey01', '', await day('2026-10-01T12:00:00Z'), await day('2026-12-30T12:00:00Z'), 'never', 'Revoked', ''],
      ]);
      assert.deepEqual([await status(s.page, 'vfy-svc'), await status(s.page, 'vfy-off')], ['Enabled', 'Disabled']);
      assert.equal(await s.page.evaluate(() => document.querySelector('select[aria-label="Role of vfy-svc"]').value), 'developer');
      assert.ok(await bodyHas(s.page, 'To rotate a key, issue a new one, switch the service over to it, then revoke the old one'));
      assert.ok(await bodyHas(s.page, 'Authorization: Bearer <key>'));
      assert.equal(await s.page.evaluate(() => document.querySelector('input[aria-label="Lifetime in days for a new key of vfy-svc"]').value), '90');
    } },
    { name: 'Create principal sends the name and role', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      await fill(s.page, '#new-principal-name', 'Nightly.Import');
      await fill(s.page, '#new-principal-role', 'developer');
      await press(s.page, 'Create principal');
      await waitFor(s.page, () => !!document.querySelector('section[data-principal="nightly.import"]'), 'the new principal');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/service-principals').map(c => c.body), [{ name: 'Nightly.Import', role: 'developer' }]);
      assert.equal(await s.page.evaluate(() => document.querySelector('#new-principal-name').value), '');
    } },
    { name: 'Issue key sends the label and lifetime, shows the key once, and Done removes it', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      await fill(s.page, 'input[aria-label="Label for a new key of vfy-svc"]', 'rotated');
      await fill(s.page, 'input[aria-label="Lifetime in days for a new key of vfy-svc"]', '30');
      await sectionPress(s.page, 'vfy-svc', 'Issue key');
      await waitText(s.page, SECRET);
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/service-principals/vfy-svc/keys').map(c => c.body), [{ label: 'rotated', days: 30 }]);
      await waitText(s.page, 'shown only once');
      await waitFor(s.page, () => !!document.querySelector('tr[data-key="newkey00000a"]'), 'the new key row');
      assert.deepEqual(await s.page.evaluate(() => [Object.keys(sessionStorage), Object.keys(localStorage)]), [[], []]);
      await press(s.page, 'Done');
      await waitText(s.page, SECRET, true);
      assert.equal(await bodyHas(s.page, SECRET), false);
    } },
    { name: 'Revoke, a role change, Disable and Enable call the API for that principal', open: open(), async run(s) {
      await waitText(s.page, 'vfy-off');
      await sectionPress(s.page, 'vfy-svc', 'Revoke');
      await waitFor(s.page, () => document.querySelector('tr[data-key="activekey0001"] td:nth-child(6)').textContent.trim() === 'Revoked', 'Revoked');
      assert.equal(callsTo(s, 'POST', '/api/auth/service-principals/vfy-svc/keys/activekey0001/revoke').length, 1);
      await fill(s.page, 'select[aria-label="Role of vfy-svc"]', 'end_user');
      await waitFor(s.page, () => document.querySelector('select[aria-label="Role of vfy-svc"]').value === 'end_user', 'the new role');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/service-principals/vfy-svc/role').map(c => c.body), [{ role: 'end_user' }]);
      await sectionPress(s.page, 'vfy-svc', 'Disable');
      await waitFor(s.page, () => document.querySelector('section[data-principal="vfy-svc"] [data-testid=principal-status]').textContent.trim() === 'Disabled', 'Disabled');
      await sectionPress(s.page, 'vfy-off', 'Enable');
      await waitFor(s.page, () => document.querySelector('section[data-principal="vfy-off"] [data-testid=principal-status]').textContent.trim() === 'Enabled', 'Enabled');
      assert.equal(callsTo(s, 'POST', '/api/auth/service-principals/vfy-svc/disable').length, 1);
      assert.equal(callsTo(s, 'POST', '/api/auth/service-principals/vfy-off/enable').length, 1);
    } },
    { name: 'A refusal shows the API\'s message and reloads the list', open: open({
      'POST /api/auth/service-principals': apiError(409, 'PRINCIPAL_EXISTS', "The name 'vfy-svc' is already taken."),
    }), async run(s) {
      await waitText(s.page, 'vfy-off');
      const before = callsTo(s, 'GET', '/api/auth/service-principals').length;
      await fill(s.page, '#new-principal-name', 'vfy-svc');
      await press(s.page, 'Create principal');
      await waitText(s.page, 'is already taken');
      await waitFor(s.page, () => document.querySelector('[role=alert]') !== null, 'the alert');
      assert.ok(callsTo(s, 'GET', '/api/auth/service-principals').length > before, 'the list was reloaded');
    } },
    { name: 'A list that cannot be loaded says so', open: open({ 'GET /api/auth/service-principals': apiError(500, 'INTERNAL_ERROR', 'Synthetic failure.') }), async run(s) {
      await waitText(s.page, 'Could not load the service principals: Synthetic failure.');
    } },
  ];
}

function qaCases() {
  return [
    { name: 'Ask is disabled for empty and blank questions and enabled for text', open: qaOpen('engineer'), async run(s) {
      await waitSelected(s.page, 0);
      assert.equal((await buttonState(s.page, 'Ask')).disabled, true);
      await fill(s.page, 'textarea', '   ');
      assert.equal((await buttonState(s.page, 'Ask')).disabled, true);
      await fill(s.page, 'textarea', 'a question');
      assert.equal((await buttonState(s.page, 'Ask')).disabled, false);
    } },
    { name: 'Ctrl+Enter submits the question once, and does nothing on an empty box', open: qaOpen('engineer'), async run(s) {
      await waitSelected(s.page, 0);
      await ctrlEnter(s.page);
      await new Promise(r => setTimeout(r, 300));
      assert.equal(callsTo(s, 'POST', '/api/query').length, 0);
      await fill(s.page, 'textarea', 'What is inert?');
      await ctrlEnter(s.page);
      await waitText(s.page, 'A plain answer.');
      const posts = callsTo(s, 'POST', '/api/query');
      assert.equal(posts.length, 1);
      assert.equal(posts[0].body.question, 'What is inert?');
      assert.equal(posts[0].body.collection, A);
    } },
    { name: 'Plain Enter inserts a newline and does not submit', open: qaOpen('engineer'), async run(s) {
      await waitSelected(s.page, 0);
      await s.page.focus('textarea');
      await s.page.keyboard.type('line one');
      await s.page.keyboard.press('Enter');
      await s.page.keyboard.type('line two');
      assert.equal(await s.page.evaluate(() => document.querySelector('textarea').value), 'line one\nline two');
      await new Promise(r => setTimeout(r, 300));
      assert.equal(callsTo(s, 'POST', '/api/query').length, 0);
    } },
    (() => {
      const h = hold();
      return { name: 'While a question is answered the button reads Thinking and is disabled, then Ask returns', open: qaOpen('engineer', { 'POST /api/query': () => h }), async run(s) {
        await askQuestion(s.page);
        await waitText(s.page, 'Thinking' + ELLIPSIS);
        assert.equal((await buttonState(s.page, 'Thinking' + ELLIPSIS)).disabled, true);
        h.release(json(200, queryReply()));
        await waitText(s.page, 'A plain answer.');
        assert.equal((await buttonState(s.page, 'Ask')).disabled, false);
      } };
    })(),
    { name: 'With citations off the query asks for none and no Sources panel shows, even if the reply carries some', open: qaOpen('engineer', { 'POST /api/query': json(200, queryReply({ citations: CITATIONS })) }), async run(s) {
      await waitSelected(s.page, 0);
      assert.equal(await s.page.evaluate(() => document.querySelector('input[type=checkbox]').checked), false);
      await askQuestion(s.page);
      await waitText(s.page, 'A plain answer.');
      assert.equal(callsTo(s, 'POST', '/api/query')[0].body.include_citations, false);
      assert.equal(await bodyHas(s.page, 'Sources'), false);
    },},
    { name: 'With citations on the query asks for them and the Sources panel lists file, chunk, score (n/a when null) and excerpt', open: qaOpen('engineer', { 'POST /api/query': json(200, queryReply({ citations: CITATIONS })) }), async run(s) {
      await waitSelected(s.page, 0);
      await s.page.click('input[type=checkbox]');
      await askQuestion(s.page);
      await waitText(s.page, 'Sources');
      assert.equal(callsTo(s, 'POST', '/api/query')[0].body.include_citations, true);
      const panel = await s.page.evaluate(() => [...document.querySelectorAll('h3')].find(h => h.textContent.trim() === 'Sources')?.parentElement.innerText.replace(/\s+/g, ' '));
      for (const want of ['alpha.txt', `chunk 2 ${DOT} score 0.123`, 'First excerpt.', 'beta.txt', `chunk 0 ${DOT} score n/a`, 'Second excerpt.']) assert.ok(panel.includes(want), `${want} in ${panel}`);
    } },
    // #1108: a citation's date (or "added on"), page or times, transcript label and link.
    { name: 'The Sources panel shows a citation\'s date or added date, page or times, transcript label and link, and nothing more for a plain one', open: qaOpen('engineer', { 'POST /api/query': json(200, queryReply({ citations: [
      { source_file: 'talk.vtt', chunk_index: 1, score: 0.5, excerpt: 'Talk excerpt.', start_seconds: 3725.9, end_seconds: 3790, link: 'https://youtu.be/x?t=3725', transcript: true },
      { source_file: 'report.pdf', chunk_index: 0, score: 0.4, excerpt: 'Report excerpt.', source_date: '2020-05', page: 7, link: 'https://example.org/report.pdf#page=7' },
      { source_file: 'notes.txt', chunk_index: 3, score: 0.3, excerpt: 'Notes excerpt.', added_at: '2026-12-17T10:00:00Z' },
      { source_file: 'plain.txt', chunk_index: 4, score: 0.2, excerpt: 'Plain excerpt.' },
    ] })) }), async run(s) {
      await waitSelected(s.page, 0);
      await s.page.click('input[type=checkbox]');
      await askQuestion(s.page);
      await waitText(s.page, 'Sources');
      const cards = await s.page.evaluate(() => {
        const panel = [...document.querySelectorAll('h3')].find(h => h.textContent.trim() === 'Sources').parentElement;
        return [...panel.querySelectorAll('div.rounded')].map(card => ({
          lines: [...card.querySelectorAll('p')].map(p => p.textContent.trim()),
          link: card.querySelector('a') && { href: card.querySelector('a').getAttribute('href'), text: card.querySelector('a').textContent,
            target: card.querySelector('a').getAttribute('target'), rel: card.querySelector('a').getAttribute('rel') },
        }));
      });
      const added = await s.page.evaluate(() => new Date('2026-12-17T10:00:00Z').toLocaleDateString());
      assert.equal(cards.length, 4, JSON.stringify(cards));
      assert.deepEqual(cards[0].lines, [`transcript ${DOT} 1:02:05\u20131:03:10`, 'Talk excerpt.']);
      assert.deepEqual(cards[0].link, { href: 'https://youtu.be/x?t=3725', text: 'talk.vtt', target: '_blank', rel: 'noopener noreferrer' });
      assert.deepEqual(cards[1].lines, [`2020-05 ${DOT} page 7`, 'Report excerpt.']);
      assert.deepEqual(cards[1].link, { href: 'https://example.org/report.pdf#page=7', text: 'report.pdf', target: '_blank', rel: 'noopener noreferrer' });
      assert.deepEqual(cards[2].lines, [`added on ${added}`, 'Notes excerpt.']);
      assert.equal(cards[2].link, null);
      assert.deepEqual(cards[3].lines, ['Plain excerpt.']);
      assert.equal(cards[3].link, null);
    } },
    { name: 'Unchecking the citations box hides the panel of the answer on screen and checking it brings it back without a new query', open: qaOpen('engineer', { 'POST /api/query': json(200, queryReply({ citations: CITATIONS })) }), async run(s) {
      await waitSelected(s.page, 0);
      await s.page.click('input[type=checkbox]');
      await askQuestion(s.page);
      await waitText(s.page, 'Sources');
      await s.page.click('input[type=checkbox]');
      await waitText(s.page, 'Sources', true);
      await s.page.click('input[type=checkbox]');
      await waitText(s.page, 'Sources');
      assert.equal(callsTo(s, 'POST', '/api/query').length, 1);
    } },
    { name: 'The answer renders markdown and the latency line shows both times', open: qaOpen('engineer', { 'POST /api/query': json(200, queryReply({ answer: 'This is **bold words** here.\n\n- first item\n- second item', retrieval_latency_ms: 12, llm_latency_ms: 345 })) }), async run(s) {
      await askQuestion(s.page);
      await waitText(s.page, 'bold words');
      const dom = await s.page.evaluate(() => ({
        strong: [...document.querySelectorAll('.prose strong')].map(x => x.textContent),
        items: [...document.querySelectorAll('.prose li')].map(x => x.textContent.trim()),
      }));
      assert.deepEqual(dom.strong, ['bold words']);
      assert.deepEqual(dom.items, ['first item', 'second item']);
      assert.equal(await bodyHas(s.page, '**'), false);
      assert.equal(await bodyHas(s.page, `Retrieved in 12ms ${DOT} Generated in 345ms`), true);
    } },
    (() => {
      let n = 0;
      return { name: 'A failed query shows the API message with no answer or latency line, and asking again clears it', open: qaOpen('engineer', { 'POST /api/query': () => (++n === 1 ? apiError(500, 'INTERNAL_ERROR', 'Synthetic query failure.') : json(200, queryReply())) }), async run(s) {
        await askQuestion(s.page);
        await waitText(s.page, 'Synthetic query failure.');
        assert.equal(await bodyHas(s.page, 'Retrieved in'), false);
        assert.equal(await bodyHas(s.page, 'A plain answer.'), false);
        assert.equal((await buttonState(s.page, 'Ask')).disabled, false);
        await ctrlEnter(s.page);
        await waitText(s.page, 'A plain answer.');
        assert.equal(await bodyHas(s.page, 'Synthetic query failure.'), false);
        assert.equal(await bodyHas(s.page, 'Retrieved in'), true);
      } };
    })(),
    { name: 'End User sees no method display and the query asks for response_format end_user', open: qaOpen('end_user'), async run(s) {
      await waitSelected(s.page, 0);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('select').length), 1);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('select[disabled]').length), 0);
      await askQuestion(s.page);
      await waitText(s.page, 'A plain answer.');
      assert.equal(callsTo(s, 'POST', '/api/query')[0].body.response_format, 'end_user');
    } },
    ...['engineer', 'developer'].map(role => ({ name: `${role === 'engineer' ? 'Engineer' : 'Developer'} sees the method display and the query asks for response_format engineer`, open: qaOpen(role), async run(s) {
      await waitSelected(s.page, 0);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('select').length), 2);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('select[disabled]').length), 1);
      await askQuestion(s.page);
      await waitText(s.page, 'A plain answer.');
      assert.equal(callsTo(s, 'POST', '/api/query')[0].body.response_format, 'engineer');
    } })),
  ];
}

function retrievalCases() {
  const saved = over => ({ 'GET /api/retrieval/config/*': call => json(200, retrievalConfig(call.path.split('/').pop(), over)) });
  const open = routes => ({ role: 'engineer', path: '/retrieval', routes: base(routes) });
  const alphaLabel = page => page.evaluate(() => [...document.querySelectorAll('label')].find(l => l.textContent.includes('Meaning:'))?.textContent.trim() || null);
  return [
    { name: 'Retrieval page says the settings shown are the saved ones', open: open(saved({ retrieval_mode: 'semantic', top_k: 9, is_default: false })), async run(s) {
      await waitText(s.page, 'Showing the settings saved for this collection.');
      assert.equal(await bodyHas(s.page, 'showing defaults'), false);
      assert.equal(await s.page.evaluate(() => document.querySelector('input[name=mode][value=semantic]').checked), true);
      assert.ok(await bodyHas(s.page, 'Top-K Results: 9'));
    } },
    { name: 'Retrieval page says defaults are shown when nothing is saved', open: open(saved({ is_default: true })), async run(s) {
      await waitText(s.page, `No settings saved for this collection yet ${DASH} showing defaults.`);
      assert.equal(await bodyHas(s.page, 'Showing the settings saved'), false);
    } },
    { name: 'The alpha slider shows for Hybrid only, starts at the saved value, and the changed value is saved', open: open({ ...saved({ retrieval_mode: 'hybrid', alpha: 0.25, top_k: 7, is_default: false }),
        'POST /api/retrieval/config': call => json(200, { ...call.body, is_default: false }) }), async run(s) {
      await waitText(s.page, 'Showing the settings saved');
      assert.equal(await alphaLabel(s.page), `Keyword \u2190 Balance \u2192 Meaning: 0.25`);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('input[type=range]').length), 2);
      await s.page.click('input[name=mode][value=semantic]');
      await waitFor(s.page, () => document.querySelectorAll('input[type=range]').length === 1, 'the alpha slider to go (semantic)');
      assert.equal(await alphaLabel(s.page), null);
      await s.page.click('input[name=mode][value=hnsw]');
      await waitFor(s.page, () => document.querySelectorAll('input[type=range]').length === 1, 'no alpha slider (vector)');
      await s.page.click('input[name=mode][value=hybrid]');
      await waitFor(s.page, () => document.querySelectorAll('input[type=range]').length === 2, 'the alpha slider to return');
      await fillNth(s.page, 'input[type=range]', 1, 0.4);
      await waitFor(s.page, () => [...document.querySelectorAll('label')].some(l => l.textContent.trim().endsWith('Meaning: 0.4')), 'alpha 0.4');
      await press(s.page, 'Save for this collection');
      await waitText(s.page, 'Saved!');
      const posts = callsTo(s, 'POST', '/api/retrieval/config');
      assert.equal(posts.length, 1);
      assert.deepEqual(posts[0].body, { collection: A, retrieval_mode: 'hybrid', top_k: 7, alpha: 0.4, ef: null, response_format: 'engineer' });
    } },
    (() => {
      const h = hold();
      return { name: 'Save is disabled and the page says Loading while the saved settings are read, then it is enabled', open: open({ 'GET /api/retrieval/config/*': () => h }), async run(s) {
        await waitText(s.page, 'Loading saved settings' + ELLIPSIS);
        assert.equal((await buttonState(s.page, 'Save for this collection')).disabled, true);
        h.release(json(200, retrievalConfig(A)));
        await waitText(s.page, 'Loading saved settings' + ELLIPSIS, true);
        assert.equal((await buttonState(s.page, 'Save for this collection')).disabled, false);
      } };
    })(),
  ];
}

// The proxy answers some errors itself, as HTML; the client turns them into text
// (ui/src/api/client.ts). Driven through the Import page's upload.
function proxyCases() {
  const one = (name, answer, want) => ({ name, open: { role: 'engineer', path: '/import', routes: base({ 'POST /api/ingest/upload': answer }) }, async run(s) {
    await waitSelected(s.page, 0);
    await queueFiles(s.page, ['doc.txt']);
    await press(s.page, 'Start Ingest');
    await waitText(s.page, want);
    const shown = await s.page.evaluate(() => document.querySelector('p.text-red-600')?.textContent.trim());
    assert.equal(shown, want);
    assert.ok(!/JSON|Unexpected token|<html/i.test(shown), 'no parser text: ' + shown);
  } });
  return [
    one('A proxy 413 page is shown as the upload limit message', html(413, 'Request Entity Too Large'), 'The upload is larger than the 512 MB limit. Split it into smaller batches.'),
    one('A proxy 502 page is shown as "the API is not responding"', html(502, 'Bad Gateway'), 'The API is not responding. It may still be starting; try again in a minute.'),
    one('A proxy 504 page is shown as "the API took too long"', html(504, 'Gateway Time-out'), 'The API took too long to respond.'),
    one('An HTML error page with no special text is shown as its status', html(500, 'Internal Server Error'), 'HTTP 500'),
    one('A 200 that is not JSON is reported as unreadable', { status: 200, type: 'text/html', body: '<html><body>not json</body></html>' }, 'The server sent a response the UI could not read.'),
    one("The API's own JSON message wins over the status text", apiError(413, 'PAYLOAD_TOO_LARGE', 'Synthetic API message.'), 'Synthetic API message.'),
  ];
}

// The Audit page (#29): Engineers filter and page through the audit log and
// download its CSV. The API is stubbed; the real routes are checked in 19_audit.sh.
function auditCases() {
  const rec = (id, over = {}) => ({ id, time: '2026-10-29T12:00:00.123Z', actor: 'vfy-developer', actor_kind: 'user', role: 'developer', key_id: null, client_ip: '192.168.65.1', action: 'export', collection: 'VfyUiA', target: null, result: 'accepted', status_code: 202, job_id: 'job12345', details: { encrypted: true }, ...over });
  const FIRST = [rec('1761739200123000000-aaaaaa'), rec('1761739200000000000-bbbbbb', { actor: 'nightly', actor_kind: 'service', key_id: 'keyid0000001', action: 'query', result: 'refused', status_code: 403, job_id: null, details: { code: 'FORBIDDEN' } })];
  const OLDER = [rec('1761739100000000000-cccccc', { actor: null, actor_kind: 'anonymous', role: null, action: 'auth.login', collection: null, target: 'Nobody', result: 'refused', status_code: 401, job_id: null, details: { code: 'LOGIN_FAILED' } })];
  const auditApi = (over = {}) => base({
    'GET /api/audit': call => {
      const q = new URLSearchParams(call.query);
      if (q.get('before')) return json(200, { records: OLDER, next_before: null, failed_writes: 0, question_text_logged: false });
      return json(200, { records: FIRST, next_before: FIRST[1].id, failed_writes: over.failed || 0, question_text_logged: !!over.questions });
    },
  });
  const rows = page => page.evaluate(() => [...document.querySelectorAll('tbody tr')].map(r => [...r.querySelectorAll('td')].map(c => c.textContent.trim())));
  const goto = async (page, p) => { await page.goto(S.BASE + p, { waitUntil: 'domcontentloaded' }); };
  // The older page's answer waits for olderGate, so the page stays loading.
  const olderGate = hold();
  const heldOlder = () => {
    const routes = auditApi(), answer = routes['GET /api/audit'];
    routes['GET /api/audit'] = async call => {
      if (new URLSearchParams(call.query).get('before')) await olderGate.promise;
      return answer(call);
    };
    return routes;
  };
  return [
    { name: 'Engineer\'s Admin menu has Audit after Groups, which opens the page', open: { role: 'engineer', path: '/qa', routes: auditApi() }, async run(s) {
      await waitFor(s.page, () => document.querySelectorAll('nav a').length > 0, 'the nav');
      const admin = (await readNav(s.page)).menus.find(m => m.key === 'admin').entries;
      assert.equal(admin.indexOf('Audit'), admin.indexOf('Groups') + 1);
      await chooseFromMenu(s.page, 'admin', 'Audit');
      await waitPath(s.page, '/audit');
      await waitText(s.page, 'nightly (key keyid0000001)');
    } },
    ...['developer', 'end_user'].map(role => ({ name: `${role === 'developer' ? 'Developer' : 'End User'} has no Audit link and is sent from /audit to Q&A`, open: { role, path: '/qa', routes: base() }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      assert.equal((await nav(s.page)).includes('Audit'), false);
      await goto(s.page, '/audit');
      await waitText(s.page, 'Ask a Question');
      await waitPath(s.page, '/qa');
      assert.equal(callsTo(s, 'GET', '/api/audit').length, 0);
    } })),
    { name: 'The table lists the records, newest first; Older and Newest page through them', open: { role: 'engineer', path: '/audit', routes: auditApi() }, async run(s) {
      await waitText(s.page, 'nightly (key keyid0000001)');
      const shown = await rows(s.page);
      assert.deepEqual(shown[0], ['2026-10-29 12:00:00.123', 'vfy-developer', 'developer', '192.168.65.1', 'export', 'VfyUiA', '', 'accepted (202)', 'job12345', '{"encrypted":true}']);
      assert.equal(shown[1][7], 'refused (403)');
      await press(s.page, 'Older');
      await waitText(s.page, 'Nobody');
      assert.equal((await rows(s.page))[0][1], 'anonymous');
      assert.match(callsTo(s, 'GET', '/api/audit').at(-1).query, /before=1761739200000000000-bbbbbb/);
      await press(s.page, 'Newest');
      await waitText(s.page, 'vfy-developer');
      assert.doesNotMatch(callsTo(s, 'GET', '/api/audit').at(-1).query, /before=/);
    } },
    { name: 'Apply sends the filters (times as UTC) and the CSV link carries the same filters', open: { role: 'engineer', path: '/audit', routes: auditApi() }, async run(s) {
      await waitText(s.page, 'vfy-developer');
      await fill(s.page, '#audit-actor', 'vfy-developer');
      await fill(s.page, '#audit-action', 'export');
      await fill(s.page, '#audit-result', 'accepted');
      await fill(s.page, '#audit-from', '2026-10-29T08:30');
      await press(s.page, 'Apply');
      await waitFor(s.page, () => document.querySelector('[data-testid=audit-csv]').getAttribute('href').includes('actor='), 'the CSV link to carry the filters');
      const q = new URLSearchParams(callsTo(s, 'GET', '/api/audit').at(-1).query);
      assert.deepEqual([q.get('actor'), q.get('action'), q.get('result'), q.get('from')], ['vfy-developer', 'export', 'accepted', '2026-10-29T08:30Z']);
      const href = await s.page.$eval('[data-testid=audit-csv]', a => a.getAttribute('href'));
      assert.equal(href, '/api/audit.csv?from=2026-10-29T08%3A30Z&actor=vfy-developer&action=export&result=accepted');
    } },
    { name: 'A double click on Older asks for the older page once, and Older waits while it loads', open: { role: 'engineer', path: '/audit', routes: heldOlder() }, async run(s) {
      await waitText(s.page, 'nightly (key keyid0000001)');
      await s.page.evaluate(() => { const b = [...document.querySelectorAll('button')].find(x => x.textContent.trim() === 'Older'); b.click(); b.click(); });
      await waitFor(s.page, () => !!document.querySelector('[data-testid=audit-loading]'), 'the loading note');
      assert.deepEqual(await buttonState(s.page, 'Older'), { disabled: true });
      olderGate.release();
      await waitText(s.page, 'Nobody');
      assert.equal(callsTo(s, 'GET', '/api/audit').filter(c => /before=/.test(c.query)).length, 1);
    } },
    { name: 'The page says whether question text is logged and warns about failed writes', open: { role: 'engineer', path: '/audit', routes: auditApi({ failed: 2, questions: true }) }, async run(s) {
      await waitText(s.page, 'Question text is being recorded');
      await waitText(s.page, '2 audit record(s) could not be written');
    } },
  ];
}

// The Prepare page (#638, SPECIFICATIONS.md §7): the document list, preview,
// upload, preparation job, deletes and import, every API call stubbed.
function prepareCases() {
  const owner = { name: 'vfy-developer', kind: 'user' };
  const doc = over => ({ raw_type: '.txt', raw_bytes: 2048, owner, created_at: '2026-11-04T10:00:00Z', status: 'raw', prepared_at: null,
    prepared_bytes: 0, parts: [], fallback: false, code_only_by_type: false, last_error: null, imports: [], ...over });
  const part = over => ({ name: 'minutes.md', bytes: 1536, characters: 1500, title: 'Committee minutes', summary: 'Items carried forward.',
    summary_error: null, fallback: false, fallbacks: [], ...over });
  const DOCS = [
    doc({ id: 'aaaaaaaaaaa1', name: 'minutes.txt', status: 'prepared', prepared_at: '2026-11-04T10:05:00Z', prepared_bytes: 1536,
      parts: [part({ fallback: true, fallbacks: [{ window: 2, reason: 'removed-too-much' }] })], fallback: true,
      imports: [{ collection: A, job_id: 'ing00001', at: '2026-11-04T11:00:00Z' }] }),
    doc({ id: 'bbbbbbbbbbb2', name: 'people.csv', raw_type: '.csv', raw_bytes: 100, status: 'prepared', prepared_bytes: 100,
      parts: [part({ name: 'people.csv', bytes: 100, records: 2, title: null, summary: null, summary_error: 'llm-unavailable' })], code_only_by_type: true }),
    doc({ id: 'ccccccccccc3', name: 'scan.pdf', raw_type: '.pdf', raw_bytes: 500, status: 'failed', last_error: 'scan.pdf has no text to prepare' }),
  ];
  const LIST = { documents: DOCS, used_bytes: 3 * 1024 * 1024, limit_bytes: 20 * 1024 * 1024 * 1024 };
  const withPreview = d => ({ ...d, parts: d.parts.map(p => ({ ...p, preview: `# ${p.title || ''}\n\nPreview of ${p.name}` })) });
  const routes = (extra = {}) => base({
    'GET /api/prepare/documents': json(200, LIST),
    'GET /api/prepare/jobs': json(200, { jobs: [] }),
    'GET /api/prepare/documents/*': call => json(200, withPreview(DOCS.find(d => call.path.endsWith(d.id)))),
    ...extra,
  });
  const open = (role = 'developer', extra = {}, more = {}) => ({ role, path: '/prepare', routes: routes(extra), ...more });
  const rows = page => page.evaluate(() => [...document.querySelectorAll('tbody tr[data-document]')].map(r =>
    [...r.querySelectorAll('td')].map(c => c.innerText.replace(/\s+/g, ' ').trim())));
  const rowActions = (page, id) => page.evaluate(i => [...document.querySelectorAll(`tr[data-document="${i}"] td:last-child a, tr[data-document="${i}"] td:last-child button`)]
    .map(e => [e.textContent.trim(), e.getAttribute('href')]), id);
  const dialogs = [];
  let acceptDialogs = false;
  const check = (page, name) => page.evaluate(n => { const b = document.querySelector(`input[aria-label="Select ${n}"]`); b.click(); }, name);
  return [
    { name: 'Prepare page lists each document with status, sizes, parts, the fallback mark, imports, the last error and the space used', open: open(), async run(s) {
      await waitText(s.page, 'minutes.txt');
      await waitText(s.page, 'Space used: 3.0 MB of 20.00 GB');
      await waitText(s.page, 'Preparation and ingest share the local LLM service');
      const r = await rows(s.page);
      assert.equal(r.length, 3);
      assert.deepEqual(r[0].slice(1, 7), ['minutes.txt', 'prepared', '2.0 KB', '1.5 KB', '1', 'fell back (1)']);
      assert.ok(r[0][7].startsWith(A), r[0][7]);
      assert.deepEqual(r[1].slice(1, 7), ['people.csv', 'prepared', '100 B', '100 B', '1', 'code-only (by type)']);
      assert.deepEqual(r[2].slice(1, 7), ['scan.pdf Last error: scan.pdf has no text to prepare', 'failed', '500 B', '-', '-', '']);
      assert.deepEqual(await rowActions(s.page, 'aaaaaaaaaaa1'), [['Preview', null], ['Download raw', '/api/prepare/documents/aaaaaaaaaaa1/raw'],
        ['Download prepared', '/api/prepare/documents/aaaaaaaaaaa1/prepared'], ['Delete prepared', null], ['Delete', null]]);
      assert.deepEqual(await rowActions(s.page, 'ccccccccccc3'), [['Download raw', '/api/prepare/documents/ccccccccccc3/raw'], ['Delete', null]]);
    } },
    { name: 'Preview shows each part\'s name, size, title, summary or why there is none, fallbacks and the preview text', open: open(), async run(s) {
      await waitText(s.page, 'minutes.txt');
      await s.page.evaluate(() => [...document.querySelectorAll('tr[data-document="aaaaaaaaaaa1"] button')].find(b => b.textContent.trim() === 'Preview').click());
      await waitText(s.page, 'Preview: minutes.txt');
      for (const want of ['minutes.md (1.5 KB)', 'Title: Committee minutes', 'Summary: Items carried forward.', 'window 2: removed-too-much', 'Preview of minutes.md']) await waitText(s.page, want);
      await s.page.evaluate(() => [...document.querySelectorAll('tr[data-document="bbbbbbbbbbb2"] button')].find(b => b.textContent.trim() === 'Preview').click());
      await waitText(s.page, 'Preview: people.csv');
      await waitText(s.page, 'No title or summary (llm-unavailable).');
      assert.equal(callsTo(s, 'GET', '/api/prepare/documents/bbbbbbbbbbb2').length, 1);
    } },
    { name: 'Upload sends the queued files as "files", shows the skipped list and reloads the documents', open: open('developer', {
      'POST /api/prepare/upload': json(201, { documents: [], skipped: ['x.exe: unsupported file type'] }) }), async run(s) {
      await waitText(s.page, 'minutes.txt');
      assert.equal((await buttonState(s.page, 'Upload')).disabled, true);
      const input = await s.page.$('#prepare-file-input');
      await input.uploadFile(...tempFiles(['raw.txt', 'more.md']));
      await waitText(s.page, 'more.md');
      await press(s.page, 'Upload');
      await waitText(s.page, 'x.exe: unsupported file type');
      const [form] = await forms(s.page);
      assert.deepEqual(form, [['files', 'file:raw.txt'], ['files', 'file:more.md']]);
      assert.equal(callsTo(s, 'GET', '/api/prepare/documents').length, 2);
    } },
    { name: 'Prepare selected and Prepare all send the selection; the job\'s progress, current windows and Cancel are shown', open: (() => {
      let polls = 0;
      return open('developer', {
        'POST /api/prepare/jobs': json(202, { job_id: 'prep0001', status: 'queued', documents_queued: 1 }),
        'GET /api/prepare/job/prep0001': () => { polls++; return json(200, { job_id: 'prep0001', status: 'running', documents_total: 2, documents_completed: 1,
          documents_failed: 0, document_ids: [], names: ['minutes.txt', 'scan.pdf'], errors: [], owner, created_at: '2026-11-04T12:00:00Z',
          current: { document_id: 'ccccccccccc3', name: 'scan.pdf', windows_done: 1, windows_total: 4 } }); },
        'POST /api/prepare/job/prep0001/cancel': json(202, { job_id: 'prep0001', status: 'running' }),
      });
    })(), async run(s) {
      await waitText(s.page, 'minutes.txt');
      assert.equal((await buttonState(s.page, 'Prepare selected')).disabled, true);
      await check(s.page, 'scan.pdf');
      await press(s.page, 'Prepare selected');
      await waitFor(s.page, () => document.body.innerText.includes('Now: scan.pdf (1/4 windows)'), 'the job progress');
      await waitText(s.page, '1/2 documents');
      assert.deepEqual(callsTo(s, 'POST', '/api/prepare/jobs')[0].body, { document_ids: ['ccccccccccc3'] });
      await press(s.page, 'Cancel');
      await new Promise(r => setTimeout(r, 300));
      assert.equal(callsTo(s, 'POST', '/api/prepare/job/prep0001/cancel').length, 1);
      await press(s.page, 'Prepare all');
      await new Promise(r => setTimeout(r, 300));
      assert.deepEqual(callsTo(s, 'POST', '/api/prepare/jobs')[1].body, { all: true });
    } },
    { name: 'Delete asks for confirmation first: dismissed sends nothing, accepted deletes the document or only its prepared output', open: open('developer', {
        'DELETE /api/prepare/documents/aaaaaaaaaaa1': { status: 204, type: 'application/json', body: '' },
        'DELETE /api/prepare/documents/aaaaaaaaaaa1/prepared': { status: 204, type: 'application/json', body: '' },
      }, { onDialog: async d => { dialogs.push(d.message()); if (acceptDialogs) await d.accept(); else await d.dismiss(); } }), async run(s) {
      await waitText(s.page, 'minutes.txt');
      const press1 = label => s.page.evaluate(l => [...document.querySelectorAll('tr[data-document="aaaaaaaaaaa1"] button')].find(b => b.textContent.trim() === l).click(), label);
      await press1('Delete');
      await new Promise(r => setTimeout(r, 300));
      assert.equal(callsTo(s, 'DELETE', '/api/prepare/documents/aaaaaaaaaaa1').length, 0);
      assert.match(dialogs[0], /Delete 'minutes.txt' \(raw and prepared\)\?/);
      acceptDialogs = true;
      await press1('Delete prepared');
      await new Promise(r => setTimeout(r, 300));
      assert.equal(callsTo(s, 'DELETE', '/api/prepare/documents/aaaaaaaaaaa1/prepared').length, 1);
      await press1('Delete');
      await new Promise(r => setTimeout(r, 300));
      assert.equal(callsTo(s, 'DELETE', '/api/prepare/documents/aaaaaaaaaaa1').length, 1);
    } },
    { name: 'Import selected and Import all prepared send the collection, selection and chunk settings and show the ingest job; a refusal is an alert', open: (() => {
      let posts = 0;
      return open('developer', {
        'POST /api/prepare/import': () => { posts++; return posts === 1 ? json(202, { job_id: 'ing00002', status: 'queued', files_queued: 1, collection: B })
          : apiError(409, 'DOCUMENT_NOT_PREPARED', 'Not prepared: scan.pdf.'); },
        'GET /api/ingest/job/ing00002': json(200, { job_id: 'ing00002', status: 'completed', files_total: 1, files_completed: 1, files_failed: 0, chunks_stored: 3, errors: [] }),
      });
    })(), async run(s) {
      await waitText(s.page, 'minutes.txt');
      await waitSelected(s.page, 0);
      assert.equal((await buttonState(s.page, 'Import selected')).disabled, true);
      assert.equal((await buttonState(s.page, 'Import all prepared')).disabled, false);
      await fillNth(s.page, 'select', 0, B);
      await fillNth(s.page, 'input[type=range]', 0, 2000);
      await check(s.page, 'minutes.txt');
      await press(s.page, 'Import selected');
      await waitText(s.page, 'Job ID: ing00002');
      assert.deepEqual(callsTo(s, 'POST', '/api/prepare/import')[0].body, { collection: B, document_ids: ['aaaaaaaaaaa1'], strategy: 'overlap',
        chunk_size: 2000, chunk_overlap: 200, similarity_threshold: 0.85, min_chunk_size: 100 });
      await press(s.page, 'Import all prepared');
      await waitFor(s.page, () => [...document.querySelectorAll('[role=alert]')].some(a => a.textContent.includes('Not prepared: scan.pdf.')), 'the refusal alert');
      assert.equal(callsTo(s, 'POST', '/api/prepare/import')[1].body.all, true);
    } },
    { name: 'An import over 512 MB and an upload with duplicate names show the API\'s message as an alert (#640)', open: (() => {
      const TOO_LARGE = "The selected documents' prepared parts total 600.0 MB; one import can be at most 512 MB, the same as one upload. Import them in smaller selections.";
      const DUPLICATE = "Files in this upload share a name: 'a.txt' (a.txt, b.zip:a.txt). Rename them, or upload them separately; nothing was uploaded.";
      return open('developer', {
        'POST /api/prepare/import': apiError(409, 'IMPORT_TOO_LARGE', TOO_LARGE),
        'POST /api/prepare/upload': apiError(409, 'DUPLICATE_NAMES', DUPLICATE),
      });
    })(), async run(s) {
      await waitText(s.page, 'minutes.txt');
      await waitSelected(s.page, 0);
      await fillNth(s.page, 'select', 0, B);
      await press(s.page, 'Import all prepared');
      await waitFor(s.page, () => [...document.querySelectorAll('[role=alert]')].some(a => a.textContent.includes('total 600.0 MB; one import can be at most 512 MB') && a.textContent.includes('Import them in smaller selections.')), 'the IMPORT_TOO_LARGE alert');
      assert.equal(callsTo(s, 'POST', '/api/prepare/import').length, 1);
      assert.equal(callsTo(s, 'POST', '/api/prepare/import')[0].body.collection, B);
      const input = await s.page.$('#prepare-file-input');
      await input.uploadFile(...tempFiles(['a.txt', 'b.zip']));
      await waitText(s.page, 'b.zip');
      await press(s.page, 'Upload');
      await waitFor(s.page, () => [...document.querySelectorAll('[role=alert]')].some(a => a.textContent.includes("share a name: 'a.txt' (a.txt, b.zip:a.txt)")), 'the DUPLICATE_NAMES alert');
      assert.equal(callsTo(s, 'POST', '/api/prepare/upload').length, 1);
    } },
    { name: 'The Import page links to the Prepare page ("Prepare documents first")', open: { role: 'developer', path: '/import', routes: routes() }, async run(s) {
      await waitText(s.page, 'Prepare documents first');
      await s.page.evaluate(() => [...document.querySelectorAll('a')].find(a => a.textContent.trim() === 'Prepare documents first').click());
      await waitPath(s.page, '/prepare');
      await waitText(s.page, 'Prepare Documents');
    } },
    { name: 'An End User opening /prepare directly is sent to Q&A', open: { role: 'end_user', path: '/prepare', routes: base() }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      await waitPath(s.page, '/qa');
    } },
  ];
}

// Query-only mode (#670): GET /api/auth/me says query_only, and the UI shows
// the "Query-only" tag, hides the pages that change data from the nav and the
// router, keeps Transfer's export and package list without its import
// controls, and drops "+ New Collection" and Delete from the Collections page.
// The API refuses those writes whatever the UI shows (24_query_only.sh).
function queryOnlyCases() {
  const me = (role, queryOnly) => json(200, { username: 'vfy-' + role.replace('_', '-'), role, must_change_password: false, query_only: queryOnly });
  const qo = (role, path, routes = {}) => ({ role, path, routes: base({ 'GET /api/auth/me': me(role, true), ...routes }) });
  const goto = async (page, p) => { await page.goto(S.BASE + p, { waitUntil: 'domcontentloaded' }); };
  const tag = page => page.evaluate(() => document.querySelector('[data-testid=nav-query-only]')?.textContent.trim() ?? null);
  const ready = page => waitFor(page, () => document.querySelectorAll('nav button[data-menu]').length > 0, 'the nav');
  const WRITE_PAGES = ['/import', '/prepare', '/chunking', '/retrieval', '/goldstandard'];
  return [
    { name: 'Query-only Engineer: the nav shows the Query-only tag and Q&A, Transfer and the Admin pages, without Import, Prepare, Chunking, Retrieval or Gold Standard', open: qo('engineer', '/qa'), async run(s) {
      await ready(s.page);
      assert.equal(await tag(s.page), 'Query-only');
      assert.deepEqual(await nav(s.page), ['Q&A', 'Transfer', 'Collections', 'Users', 'Service keys', 'Groups', 'Audit', 'Health']);
    } },
    { name: 'Query-only Developer: the nav shows the tag, Q&A and Transfer, and no Tune menu', open: qo('developer', '/qa'), async run(s) {
      await ready(s.page);
      assert.equal(await tag(s.page), 'Query-only');
      assert.deepEqual(await nav(s.page), ['Q&A', 'Transfer']);
      assert.equal(await s.page.evaluate(() => !!document.querySelector('nav button[data-menu="tune"]')), false);
    } },
    { name: 'Query-only: opening Import, Prepare, Chunking, Retrieval or Gold Standard directly is sent to Q&A, while Transfer and Collections still open', open: qo('engineer', '/qa'), async run(s) {
      for (const p of WRITE_PAGES) {
        await goto(s.page, p);
        await waitText(s.page, 'Ask a Question');
        await waitPath(s.page, '/qa');
      }
      await goto(s.page, '/transfer');
      await waitText(s.page, 'Export a collection');
      await waitPath(s.page, '/transfer');
      await goto(s.page, '/collections');
      await waitText(s.page, A);
      await waitPath(s.page, '/collections');
    } },
    { name: 'Query-only Collections page: the list and Access stay, "+ New Collection" and Delete are gone', open: qo('engineer', '/collections'), async run(s) {
      await waitText(s.page, A);
      const buttons = await s.page.evaluate(() => [...document.querySelectorAll('main button')].map(b => b.textContent.trim()));
      assert.equal(buttons.includes('+ New Collection'), false);
      assert.equal(buttons.includes('Delete'), false);
      assert.equal(buttons.filter(b => b === 'Access').length, COLS.length);
    } },
    { name: 'Query-only Transfer page: export, the package list, Download and Refresh stay; the import controls are gone and the loader is named', open: qo('developer', '/transfer', {
        'GET /api/packages': json(200, { packages: [{ filename: 'ragpkg-vfyqo.tar.gz', readable: true, encrypted: false, collection: A, chunk_count: 3, fidelity: 'with-sources', size_bytes: 2048 }] }) }), async run(s) {
      await waitText(s.page, 'Export a collection');
      await waitText(s.page, 'Packages in ./exports');
      await waitText(s.page, 'python -m loader');
      await waitFor(s.page, () => document.querySelectorAll('select')[1]?.options.length > 1, 'the packages');
      await fillNth(s.page, 'select', 1, 'ragpkg-vfyqo.tar.gz');
      await waitFor(s.page, () => [...document.querySelectorAll('a')].some(a => a.textContent.trim() === 'Download'), 'the Download link');
      const buttons = await s.page.evaluate(() => [...document.querySelectorAll('main button')].map(b => b.textContent.trim()));
      assert.equal(buttons.includes('Refresh'), true);
      assert.equal(buttons.includes('Import'), false);
      assert.equal(await s.page.evaluate(() => document.querySelectorAll('input[name=conflict]').length), 0);
      assert.equal(await s.page.evaluate(() => document.body.innerText.includes('Import a package')), false);
      assert.equal(callsTo(s, 'POST', '/api/import').length, 0);
    } },
    { name: 'query_only false: no Query-only tag, the full Engineer nav, and "+ New Collection" on the Collections page', open: { role: 'engineer', path: '/collections', routes: base({ 'GET /api/auth/me': me('engineer', false) }) }, async run(s) {
      await waitText(s.page, A);
      await ready(s.page);
      assert.equal(await tag(s.page), null);
      assert.deepEqual(await nav(s.page), ['Q&A', 'Import', 'Prepare', 'Transfer', 'Chunking', 'Retrieval', 'Gold Standard', 'Collections', 'Users', 'Service keys', 'Groups', 'Audit', 'Health']);
      assert.equal(await s.page.evaluate(() => [...document.querySelectorAll('main button')].some(b => b.textContent.trim() === '+ New Collection')), true);
    } },
  ];
}

// The Groups page (#784): Engineers manage groups for collection access. The
// API is stubbed with a small in-memory list.
function groupsCases() {
  const group = (name, users = [], service_principals = []) => ({ name, created_at: '2026-10-01T12:00:00Z', users, service_principals });
  const person = name => ({ username: name, role: 'developer', enabled: name !== 'vfy-off', must_change_password: false, created_at: '2026-01-02T12:00:00Z' });
  const groupsApi = (extra = {}) => {
    const list = [group('vfy-team', ['vfy-developer'], ['vfy-svc'])];
    const find = call => list.find(g => g.name === decodeURIComponent(call.path.split('/')[4]));
    return base({
      'GET /api/auth/groups': () => json(200, { groups: JSON.parse(JSON.stringify(list)) }),
      'GET /api/auth/users': json(200, { users: [person('vfy-developer'), person('vfy-off')] }),
      'GET /api/auth/service-principals': json(200, { principals: [{ name: 'vfy-svc', role: 'end_user', enabled: true, created_at: '2026-01-02T12:00:00Z', keys: [] }] }),
      'POST /api/auth/groups': call => {
        if (list.some(g => g.name === call.body.name.toLowerCase())) return apiError(409, 'GROUP_EXISTS', `A group named '${call.body.name.toLowerCase()}' already exists.`);
        const g = group(call.body.name.toLowerCase());
        list.push(g);
        return json(201, { group: g });
      },
      'POST /api/auth/groups/*': call => {
        const g = find(call), action = call.path.split('/')[5];
        if (!g) return apiError(404, 'GROUP_NOT_FOUND', 'There is no group.');
        if (action === 'rename') { g.name = call.body.name.toLowerCase(); return json(200, { group: g }); }
        list.splice(list.indexOf(g), 1);
        return json(200, { name: g.name, collections: [A] });
      },
      'PUT /api/auth/groups/*': call => {
        const g = find(call);
        g.users = [...call.body.users].sort(); g.service_principals = [...call.body.service_principals].sort();
        return json(200, { group: g });
      },
      ...extra,
    });
  };
  const open = (extra = {}) => ({ role: 'engineer', path: '/groups', routes: groupsApi(extra) });
  const rowButton = (page, name, label) => page.evaluate((n, l) => {
    const b = [...document.querySelectorAll(`tr[data-group="${n}"] button`)].find(x => x.textContent.trim() === l);
    if (!b) return false; b.click(); return true;
  }, name, label);
  return [
    { name: 'Engineer\'s Admin menu has Groups after Service keys, which opens the page', open: { role: 'engineer', path: '/qa', routes: groupsApi() }, async run(s) {
      await waitFor(s.page, () => document.querySelectorAll('nav a').length > 0, 'the nav');
      const admin = (await readNav(s.page)).menus.find(m => m.key === 'admin').entries;
      assert.equal(admin.indexOf('Groups'), admin.indexOf('Service keys') + 1);
      await chooseFromMenu(s.page, 'admin', 'Groups');
      await waitPath(s.page, '/groups');
      await waitText(s.page, 'vfy-team');
    } },
    ...['developer', 'end_user'].map(role => ({ name: `${role === 'developer' ? 'Developer' : 'End User'} has no Groups link and is sent from /groups to Q&A`, open: { role, path: '/groups', routes: base() }, async run(s) {
      await waitText(s.page, 'Ask a Question');
      await waitPath(s.page, '/qa');
      assert.equal((await nav(s.page)).includes('Groups'), false);
      assert.equal(callsTo(s, 'GET', '/api/auth/groups').length, 0);
    } })),
    { name: 'Groups page: create (a refused name shows the message), members, rename and delete (asks first)', open: open(), async run(s) {
      await waitText(s.page, 'vfy-team');
      const row = await s.page.evaluate(() => [...document.querySelector('tr[data-group="vfy-team"]').cells].slice(0, 3).map(c => c.textContent.trim()));
      assert.deepEqual(row, ['vfy-team', 'vfy-developer', 'vfy-svc']);
      await fill(s.page, '#new-group-name', 'VFY-Team');
      await press(s.page, 'Create group');
      await waitText(s.page, "A group named 'vfy-team' already exists.");
      await fill(s.page, '#new-group-name', 'vfy-legal');
      await press(s.page, 'Create group');
      await waitFor(s.page, () => !!document.querySelector('tr[data-group="vfy-legal"]'), 'the new group');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/groups').map(c => c.body), [{ name: 'VFY-Team' }, { name: 'vfy-legal' }]);
      assert.equal(await rowButton(s.page, 'vfy-legal', 'Members'), true);
      await waitText(s.page, 'Members of vfy-legal');
      await waitText(s.page, 'vfy-off (disabled)');
      const boxes = await s.page.$$('.fixed input[type=checkbox]');
      await boxes[1].click();   // vfy-off
      await boxes[2].click();   // vfy-svc
      await press(s.page, 'Save');
      await waitFor(s.page, () => !document.querySelector('.fixed.inset-0'), 'the dialog to close');
      assert.deepEqual(callsTo(s, 'PUT', '/api/auth/groups/vfy-legal/members').map(c => c.body), [{ users: ['vfy-off'], service_principals: ['vfy-svc'] }]);
      assert.equal(await rowButton(s.page, 'vfy-legal', 'Rename'), true);
      await waitText(s.page, 'Rename vfy-legal');
      await fill(s.page, '.fixed input', 'vfy-counsel');
      await press(s.page, 'Rename', '.fixed button');
      await waitFor(s.page, () => !!document.querySelector('tr[data-group="vfy-counsel"]'), 'the renamed group');
      assert.deepEqual(callsTo(s, 'POST', '/api/auth/groups/vfy-legal/rename').map(c => c.body), [{ name: 'vfy-counsel' }]);
      assert.equal(await rowButton(s.page, 'vfy-counsel', 'Delete'), true);
      await waitText(s.page, 'Delete group vfy-counsel?');
      await waitText(s.page, 'stays restricted');
      assert.equal(callsTo(s, 'POST', '/api/auth/groups/vfy-counsel/delete').length, 0);   // asked first
      await press(s.page, 'Delete', '.fixed button');
      await waitFor(s.page, () => !document.querySelector('tr[data-group="vfy-counsel"]'), 'the group to go');
      assert.equal(callsTo(s, 'POST', '/api/auth/groups/vfy-counsel/delete').length, 1);
    } },
    { name: 'Groups page: a refused rename keeps the dialog open with the message', open: open({
      'POST /api/auth/groups/*': apiError(409, 'GROUP_EXISTS', "A group named 'vfy-x' already exists."),
    }), async run(s) {
      await waitText(s.page, 'vfy-team');
      assert.equal(await rowButton(s.page, 'vfy-team', 'Rename'), true);
      await fill(s.page, '.fixed input', 'vfy-x');
      await press(s.page, 'Rename', '.fixed button');
      await waitText(s.page, "A group named 'vfy-x' already exists.");
      assert.equal(await modalOpen(s.page), true);
    } },
  ];
}

async function runUiControlTests(browser, baseUrl, reporter) {
  S.BASE = baseUrl;
  const run = async (section, cases) => {
    try { await S.runCases(browser, baseUrl, reporter, section, cases); } finally { removeTempDirs(); }
  };
  await run('Collections table and create modal (#400)', collectionsCases());
  await run('Import queue, sliders and "+ New" modal (#400)', importCases());
  await run('Navigation, roles and redirects (#400); the API enforces the roles (#25)', navigationCases());
  await run('Login, logout, setup and password changes (#25)', authCases());
  await run('Users page: Engineers manage accounts (#25)', usersCases());
  await run('Two-step verification: account page, login code, forced set-up, Users page (#607)', mfaCases());
  await run('Service keys page: Engineers manage service principals and keys (#25)', serviceKeysCases());
  await run('Groups page: Engineers manage groups for collection access (#784)', groupsCases());
  await run('Audit page: Engineers read the audit log (#29)', auditCases());
  await run('Prepare page: list, preview, upload, jobs, deletes and import (#638)', prepareCases());
  await run('Q&A input, citations toggle, answer display and End User view (#400)', qaCases());
  await run('Retrieval page status text, alpha slider and save (#400)', retrievalCases());
  await run('Client handling of the proxy error pages (#400)', proxyCases());
  await run('Query-only mode: the tag, the hidden pages and controls (#670)', queryOnlyCases());
}

module.exports = { runUiControlTests };
if (require.main === module) (async () => {
  const { makeReporter } = require('./lib');
  const browser = await require('puppeteer-core').launch({ executablePath: process.env.RAG_CHROMIUM_PATH || '/usr/bin/chromium-browser', headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  const reporter = makeReporter();
  try { await runUiControlTests(browser, process.env.RAG_UI_BASE || 'http://127.0.0.1:3000', reporter); }
  finally { await browser.close(); }
  process.exitCode = reporter.summary() ? 0 : 1;
})().catch(e => { console.error(e); process.exitCode = 2; });
