const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const script = fs.readFileSync(path.join(__dirname, 'js/creation.js'), 'utf8');
const clone = value => JSON.parse(JSON.stringify(value));

async function verify(count) {
  const calls = [], listeners = {};
  const source = { value: '', addEventListener() {} };
  const feedback = { textContent: '', className: '' };
  const main = { html: '', set innerHTML(value) {
    this.html = value;
    source.value = /data-creation-source[^>]*>([\s\S]*?)<\/textarea>/.exec(value)?.[1] || '';
  }, get innerHTML() { return this.html; }, querySelector(selector) {
    if (selector === '[data-creation-source]') return source;
    if (selector === '[data-creation-feedback]') return feedback;
    return null;
  }, querySelectorAll() { return []; } };
  const error = { textContent: '', isConnected: true };
  const confirm = { focus() {}, disabled: false };
  const fields = {};
  const modal = { html: '', set innerHTML(value) {
    this.html = value; error.textContent = '';
    for (const match of value.matchAll(/data-setting="([^"]+)"[^>]*value="([^"]*)"/g)) fields[match[1]] = { value: match[2] };
    fields.genre = { value: /<option value="([^"]+)" selected>/.exec(value)?.[1] || '' };
    fields.direction = { value: /data-setting="direction"[^>]*>([\s\S]*?)<\/textarea>/.exec(value)?.[1] || '' };
    fields.note = { value: /data-creation-note[^>]*>([\s\S]*?)<\/textarea>/.exec(value)?.[1] || '' };
  }, get innerHTML() { return this.html; }, querySelector(selector) {
    if (selector === '[data-creation-note]') return fields.note;
    if (selector === '[data-note-error]') return error;
    if (selector === '[data-creation="confirm-generation"]') return confirm;
    return fields[/data-setting="([^"]+)"/.exec(selector)?.[1]] || null;
  }, querySelectorAll() { return []; } };
  let project, reject = false;
  const episodes = Array.from({ length: count }, (_, i) => ({ number: i + 1, source: `第${i + 1}集\n当前集原稿${i + 1}。`, output: '' }));
  const window = { history: { replaceState() {} }, location: { hash: '' }, AppAPI: {
    async creation(route = '', method = 'GET', body) {
      if (route === '/sources') return [];
      if (route === '' && method === 'POST') {
        project = { id: 'p1', title: 'Synthetic', revision: 0, episodes: clone(episodes), job: null, settingsLocked: false,
          settings: { mode: 'faithful', country: '', background: '', audience: '', genre: '', tags: [], highlights: [], direction: '' } };
        return clone(project);
      }
      if (route === '/p1/generate' && method === 'POST') {
        calls.push(clone(body));
        if (reject) throw Error('模拟网络故障');
        project.episodes.find(e => e.number === body.episode).output = '已生成的正文';
        project.settings = clone(body.settings); project.settingsLocked = true; project.revision++;
        return clone(project);
      }
      throw Error(`Unexpected request: ${method} ${route}`);
    }
  } };
  vm.runInNewContext(script, { window, document: {
    getElementById: id => id === 'main' ? main : modal,
    addEventListener: (event, callback) => { listeners[event] = callback; },
  }, clearTimeout() {}, setTimeout() { throw Error('Unexpected poll'); }, console });
  const click = async (action, extra = {}) => {
    const node = { dataset: { creation: action, ...extra } };
    listeners.click({ preventDefault() {}, target: { closest: selector => selector === '[data-creation]' ? node : null } });
    await new Promise(setImmediate);
    assert.equal(feedback.textContent, '');
  };
  await window.CreationStudio.open('new');
  source.value = episodes.map(e => e.source).join('\n\n');
  await click('create-generate');
  assert.equal(calls.length, 0, 'opening settings must not charge');
  assert.match(modal.innerHTML, /这一次，怎么写/);
  assert.equal(source.value, episodes[0].source);
  await click('choose-mode', { mode: 'C' });
  await click('confirm-generation');
  assert.equal(calls.length, 0);
  assert.match(error.textContent, /目标国家/);
  fields.country.value = '日本'; fields.direction.value = '当代商战';
  await click('choose-mode', { mode: 'B' });
  await click('choose-audience', { value: '女频' });
  assert.match(modal.innerHTML, /豪门总裁/);
  assert.doesNotMatch(modal.innerHTML, /都市高武/);
  assert.match(modal.innerHTML, /追妻火葬场/);
  fields.genre.value = '豪门总裁';
  fields.note.value = '加强对峙';
  await click('toggle-preference', { key: 'tags', value: '甜宠' });
  await click('toggle-preference', { key: 'tags', value: '重生' });
  await click('choose-audience', { value: '男频' });
  assert.equal(fields.genre.value, '', 'incompatible genres must clear when switching audience');
  assert.match(modal.innerHTML, /都市高武/);
  assert.doesNotMatch(modal.innerHTML, /豪门总裁/);
  assert.match(modal.innerHTML, /data-value="重生" aria-pressed="true"/);
  assert.doesNotMatch(modal.innerHTML, /data-value="甜宠"/);
  assert.equal(fields.note.value, '加强对峙');
  fields.genre.value = '都市脑洞';
  await click('toggle-preference', { key: 'tags', value: '系统' });
  await click('toggle-preference', { key: 'tags', value: '逆袭' });
  assert.match(modal.innerHTML, /已选 3\/3/);
  assert.match(modal.innerHTML, /data-value="神豪" aria-pressed="false" disabled/);
  await click('toggle-preference', { key: 'tags', value: '神豪' });
  assert.doesNotMatch(modal.innerHTML, /data-value="神豪" aria-pressed="true"/);
  await click('toggle-preference', { key: 'tags', value: '系统' });
  assert.doesNotMatch(modal.innerHTML, /data-value="神豪" aria-pressed="false" disabled/);
  await click('toggle-preference', { key: 'highlights', value: '掉马' });
  await click('toggle-preference', { key: 'highlights', value: '打脸' });
  await click('clear-preference', { key: 'highlights' });
  assert.doesNotMatch(modal.innerHTML, /data-value="掉马" aria-pressed="true"/);
  await click('toggle-preference', { key: 'highlights', value: '扮猪吃老虎' });
  await click('choose-mode', { mode: 'A' });
  assert.equal(fields.direction.value, '当代商战', 'switching cards must preserve shared direction');
  await click('choose-mode', { mode: 'B' });
  assert.equal(fields.genre.value, '都市脑洞');
  // Closing is a local action; opening/reselecting options never submits a job.
  await click('close-modal');
  assert.equal(calls.length, 0);
  await click('generate');
  await click('choose-mode', { mode: 'B' });
  await click('choose-audience', { value: '男频' });
  fields.genre.value = '都市脑洞';
  await click('toggle-preference', { key: 'tags', value: '逆袭' });
  await click('toggle-preference', { key: 'highlights', value: '掉马' });
  reject = true;
  await click('confirm-generation');
  assert.match(error.textContent, /模拟网络故障/);
  assert.match(modal.innerHTML, /这一次，怎么写/);
  reject = false;
  await click('confirm-generation');
  assert.equal(calls.at(-1).settings.mode, 'B');
  assert.equal(calls.at(-1).settings.audience, '男频');
  assert.equal(calls.at(-1).settings.genre, '都市脑洞');
  assert.deepEqual(calls.at(-1).settings.tags, ['逆袭']);
  assert.deepEqual(calls.at(-1).settings.highlights, ['掉马']);
  assert.equal(calls.at(-1).expected_points, 20);
  assert.equal(modal.innerHTML, '');
  const paid = calls.length;
  await click('regenerate');
  assert.doesNotMatch(modal.innerHTML, /fieldset class="creation-settings-fields" disabled/);
  assert.equal(fields.genre.value, '都市脑洞', 'last used preferences must be restored');
  await click('choose-mode', { mode: 'A' });
  await click('confirm-generation');
  assert.match(error.textContent, /修改要求/);
  assert.equal(calls.length, paid);
  fields.note.value = '加强结尾悬念';
  await click('confirm-generation');
  assert.equal(calls.at(-1).notes, '加强结尾悬念');
  assert.equal(calls.at(-1).settings.mode, 'A', 'existing projects must allow changing mode before generation');
  for (let episode = 2; episode <= count; episode++) {
    const before = calls.length;
    await click('next');
    assert.equal(calls.length, before, 'next episode must confirm before charging');
    assert.equal(source.value, episodes[episode - 1].source);
    await click('confirm-generation');
    assert.equal(calls.at(-1).episode, episode);
    assert.equal(calls.at(-1).settings.mode, 'A');
  }
  const before = calls.length;
  await click('next');
  assert.equal(calls.length, before);
  assert.equal(source.value, '');
  console.log(`${count} episode(s): A/B/C selection, validation, cancel, retry, regeneration and next confirmation passed`);
}
(async () => { await verify(3); await verify(1); })().catch(error => { console.error(error); process.exitCode = 1; });
