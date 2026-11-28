// Execute the exact Code nodes exported to n8n, including its Settings lookup.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const workflow = JSON.parse(fs.readFileSync('n8n/stolas.json', 'utf8'));
const code = name => new Function('$json', '$', workflow.nodes.find(n => n.name === name).parameters.jsCode);
const classify = code('Classify result');
const settings = (mode, timezone = 'Europe/Moscow') => name => ({first: () => ({json: {notificationMode: mode, chatId: '123', timezone}})});
const sample = {server: 'test-server', group: 'additional', valid: true, download: {mbps: 1}, upload: {mbps: 2}};
const cycle = {node: 'test-node', time: '2026-10-10T20:18:00Z', id: 'cycle', primary: sample, wan_alert: false};
for (const mode of ['alerts_only', 'daily_summary']) {
  for (const status of ['ok', 'server_disagreement', 'low_unconfirmed']) {
    assert.deepEqual(classify({...cycle, status}, settings(mode)), []);
  }
}
for (const status of ['unavailable', 'route_blocked']) {
  const text = classify({...cycle, status}, settings('alerts_only'))[0].json.text;
  assert.match(text, /WAN state is unknown/);
  assert.doesNotMatch(text, /DL 1/);
}
for (const status of ['ok', 'server_disagreement', 'low_unconfirmed', 'low_confirmed', 'route_blocked', 'unavailable']) {
  const item = classify({...cycle, status}, settings('every_measurement'))[0].json;
  assert.equal(item.chatId, '123');
  assert.match(item.text, /test-node/);
  assert.match(item.text, /23:18:00.*Europe\/Moscow/);
  assert.match(item.text, new RegExp(status));
}
assert.throws(() => classify({error: 'secret-raw-error'}, settings('alerts_only')), /ошибка связи или тайм-аут/);
assert.match(classify({...cycle, status: 'low_confirmed', wan_alert: true, confirmation: sample}, settings('alerts_only'))[0].json.text, /low speed confirmed/);
assert.match(classify({...cycle, status: 'ok'}, settings('every_measurement'))[0].json.text, /fallback: yes/);
const summary = code('Format summary');
const summarySettings = timezone => name => ({
  first: () => ({json: {chatId: '123', timezone}})
});
const daily = (data, timezone = 'Europe/Moscow') => summary(data, summarySettings(timezone))[0].json;
const normal = {
  nodes: ['test-node'],
  window_start: '2026-01-14T12:00:00+00:00',
  window_end: '2026-01-15T12:00:00+00:00',
  count: 6,
  measured_count: 6,
  statuses: {ok: 6},
  download_avg_mbps: 750.125,
  upload_avg_mbps: 625.875
};
const success = daily(normal);
assert.equal(success.chatId, '123');
assert.match(success.text, /Скорость в пределах нормы/);
assert.match(success.text, /14\.01.*15:00.*15\.01.*15:00 МСК/);
assert.match(success.text, /750,1 Мбит\/с/);
assert.match(success.text, /625,9 Мбит\/с/);
assert.match(daily(normal, 'Etc/UTC').text, /12:00 UTC/);
assert.match(daily(normal, '').text, /часовой пояс ОС не настроен/);
assert.match(daily({...normal, window_start: '2026-03-29T00:30:00Z', window_end: '2026-03-29T01:30:00Z'}, 'Europe/Berlin').text, /01:30.*03:30/);
assert.match(classify({...cycle, status: 'ok'}, settings('every_measurement', ''))[0].json.text, /Часовой пояс ОС.*не определены/);
assert.match(daily({...normal, window_start: '2026-10-25T00:30:00Z', window_end: '2026-10-25T01:30:00Z'}, 'Europe/Berlin').text, /02:30.*GMT\+2.*02:30.*GMT\+1/);

const confirmed = daily({...normal, statuses: {ok: 5, low_confirmed: 1}});
assert.match(confirmed.text, /Обнаружены проблемы/);
assert.match(confirmed.text, /Подтверждённое снижение: 1/);
assert.doesNotMatch(confirmed.text, /Проблем по результатам тестов не выявлено/);

const unconfirmed = daily({...normal, statuses: {ok: 5, low_unconfirmed: 1}});
assert.match(unconfirmed.text, /Есть отклонения/);
assert.match(unconfirmed.text, /Снижение без подтверждения: 1/);

const blocked = daily({...normal, measured_count: 0,
  download_avg_mbps: null, upload_avg_mbps: null,
  statuses: {route_blocked: 4, unavailable: 2}});
assert.match(blocked.text, /Остановлено проверкой маршрута: 4/);
assert.match(blocked.text, /Измерение не удалось: 2/);
assert.match(blocked.text, /Нет данных для расчёта/);
assert.doesNotMatch(blocked.text, /Мбит\/с/);

const empty = daily({count: 0, measured_count: 0, statuses: {}});
assert.match(empty.text, /За сутки измерений нет/);
assert.doesNotMatch(empty.text, /Скорость в пределах нормы/);

const incomplete = daily({...normal, statuses: {ok: 5}});
assert.match(incomplete.text, /Есть отклонения или неполные данные/);
assert.doesNotMatch(incomplete.text, /Проблем по результатам тестов не выявлено/);

const unknown = daily({...normal, statuses: {ok: 5, experimental_status: 1}});
assert.match(unknown.text, /Неизвестный статус \(experimental_status\): 1/);
assert.doesNotMatch(unknown.text, /Проблем по результатам тестов не выявлено/);

assert.throws(() => daily({error: 'secret-token-could-leak'}), /ошибка связи или тайм-аут/);
assert.equal(workflow.nodes.find(n => n.name === 'Daily summary').disabled, true);
assert.equal(workflow.nodes.find(n => n.name === 'Read summary').parameters.method, 'GET');
assert.equal(workflow.nodes.find(n => n.name === 'Read summary').parameters.genericAuthType, 'httpHeaderAuth');
console.log('n8n notification and summary policies passed');

// HTTP failures must fail the execution, without echoing raw responses or keys.
for (const handler of [r => classify(r, settings('every_measurement')), daily]) {
  for (const statusCode of [401, 403, 429, 500]) {
    assert.throws(() => handler({statusCode, body: {error: 'fixture-private-token'}}), error => {
      assert.match(error.message, new RegExp('HTTP ' + statusCode));
      assert.doesNotMatch(error.message, /fixture-private-token/);
      if (statusCode < 404) assert.match(error.message, /Header Auth/);
      return true;
    });
  }
  assert.throws(() => handler({}), /ответ не содержит/);
}
assert.match(classify({statusCode: 200, body: {...cycle, status: 'route_blocked'}}, settings('alerts_only'))[0].json.text, /route_blocked/);
assert.match(daily({statusCode: 200, body: normal}).text, /Скорость в пределах нормы/);
const telegram = workflow.nodes.find(n => n.name === 'Telegram alert');
assert.equal(telegram.parameters.additionalFields.parse_mode, 'HTML');
const render = new Function('$json', 'return ' + telegram.parameters.text.slice(3, -2));
for (const text of [
  'route_blocked server_disagreement _*[]() ~` > # + - = | {}.! & < Узел',
  classify({...cycle, node: '<Узел & сервер>', status: 'server_disagreement'}, settings('every_measurement'))[0].json.text,
  daily({...normal, nodes: ['<Узел & сервер>'], statuses: {'новый_<>&': 6}}).text
]) {
  const encoded = render({text});
  assert.doesNotMatch(encoded, /[<>]|&(?!amp;|lt;|gt;)/);
  assert.equal(encoded.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&'), text);
}
for (const name of ['Run Stolas', 'Read summary']) {
  const n = workflow.nodes.find(n => n.name === name);
  assert.equal(n.parameters.options.response.response.fullResponse, true);
  assert.equal(n.parameters.options.response.response.neverError, true);
}
