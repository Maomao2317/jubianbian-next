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
    fields.audience = { value: /<option selected>(男频|女频)/.exec(value)?.[1] || '' };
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
  fields.tags.value = '一，二，三，四';
  await click('confirm-generation');
  assert.equal(calls.length, 0);
  assert.match(error.textContent, /最多 3 个/);
  fields.tags.value = '逆袭，智斗';
  await click('choose-mode', { mode: 'A' });
  assert.equal(fields.direction.value, '当代商战', 'switching cards must preserve shared direction');
  await click('close-modal');
  assert.equal(calls.length, 0);
  await click('generate');
  reject = true;
  await click('confirm-generation');
  assert.match(error.textContent, /模拟网络故障/);
  assert.match(modal.innerHTML, /这一次，怎么写/);
  reject = false;
  await click('confirm-generation');
  assert.equal(calls.at(-1).settings.mode, 'A');
  assert.equal(calls.at(-1).expected_points, 20);
  assert.equal(modal.innerHTML, '');
  const paid = calls.length;
  await click('regenerate');
  assert.match(modal.innerHTML, /fieldset class="creation-settings-fields" disabled/);
  await click('confirm-generation');
  assert.match(error.textContent, /修改要求/);
  assert.equal(calls.length, paid);
  fields.note.value = '加强结尾悬念';
  await click('confirm-generation');
  assert.equal(calls.at(-1).notes, '加强结尾悬念');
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
