import { allocationOwnerFields } from '../allocation';
/**
 * 计费金额格式化、十进制高精度运算、请求头租户绑定、多草稿会话幂等键、
 * 跨时区定价边界对齐与导出校验的单元测试。
 */
import dayjs from 'dayjs';
import utc from 'dayjs/plugin/utc';
import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  compareDecimals,
  currencySymbolFor,
  decimalScale,
  formatDecimalInput,
  money
} from '../currency';
import {
  buildBillingRequestHeaders,
  clearSessionIdempotencyKey,
  getOrCreateSessionIdempotencyKey,
  resolveDraftIdempotencyKey,
  resolveErrorKey,
  validateDownloadResponse
} from '../download';
import {
  formatBoundaryForDisplay,
  formatBoundaryForSubmit,
  formatRollupTimezoneLabel,
  formatUtcOffset,
  parseBoundaryForPicker
} from '../time';

dayjs.extend(utc);

test('currencySymbolFor 按行币种优先解析货币符号', () => {
  assert.equal(currencySymbolFor('USD', '¥'), '$');
  assert.equal(currencySymbolFor('CNY', '$'), '¥');
  assert.equal(currencySymbolFor(undefined, '$'), '$');
  assert.equal(currencySymbolFor(undefined), '¥');
});

test('money 按金额量级、十进制精度与行币种正确格式化', () => {
  assert.equal(money(0, 'CNY'), '¥0.00');
  assert.equal(money('0.00000000', 'CNY'), '¥0.00');
  assert.equal(money('0.00000100', 'CNY'), '¥0.000001');
  assert.equal(money('0.00012345', 'CNY'), '¥0.000123');
  // 舍入归零的极小负数不能带出 −¥0.0000。
  assert.equal(money(-0.00000001, 'CNY'), '¥0.0000');
  assert.equal(money(-0.01, 'USD'), '−$0.01');
  // 行币种为 USD 时必须压过全局 fallback 符号 ¥。
  assert.equal(money('12.5', 'USD', '¥'), '$12.50');
  assert.equal(money('123456789012.98765000', 'CNY'), '¥123,456,789,012.9877');
  assert.equal(money('999.99999999', 'USD'), '$1,000.00');
  assert.equal(money('12.5', 'RMB', 'RMB '), 'RMB 12.50');
  assert.equal(money(undefined, 'CNY'), '—');
  assert.equal(money(null, 'CNY'), '—');
  assert.equal(money('', 'CNY'), '—');
  assert.equal(money('   ', 'CNY'), '—');
  assert.equal(money(Number.NaN, 'CNY'), '—');
});

test('formatDecimalInput、compareDecimals 与 decimalScale 完整保真 8 位小数与大数', () => {
  assert.equal(formatDecimalInput('0.00000001'), '0.00000001');
  assert.equal(formatDecimalInput(1e-8), '0.00000001');
  assert.equal(formatDecimalInput('7.20000000'), '7.2');
  assert.equal(formatDecimalInput('0.00000000'), '0');
  assert.equal(formatDecimalInput('-0.00'), '0');
  assert.equal(
    formatDecimalInput('999999999999.99999999'),
    '999999999999.99999999'
  );
  assert.equal(formatDecimalInput('  '), undefined);
  assert.equal(formatDecimalInput(null), undefined);

  assert.equal(
    compareDecimals('999999999999.99999999', '999999999999.99999998'),
    1
  );
  assert.equal(compareDecimals('0.00000001', '0'), 1);
  assert.equal(compareDecimals('7.20000000', '7.2'), 0);
  assert.equal(decimalScale('0.00000001'), 8);
  assert.equal(decimalScale('0.123400'), 4);
  assert.equal(decimalScale('100.00'), 0);
});

test('buildBillingRequestHeaders 正确绑定与清理 X-Organization-Id 且保留扩展头', () => {
  const baseHeaders = () => ({
    'X-Custom-Tenant': 'keep-me',
    'x-organization-id': '999'
  });

  const withOrg = buildBillingRequestHeaders('POST', 42, baseHeaders, {
    'X-Trace': 'abc'
  });
  assert.equal(withOrg['X-Organization-Id'], '42');
  assert.equal(withOrg['x-organization-id'], undefined);
  assert.equal(withOrg['X-Custom-Tenant'], 'keep-me');
  assert.equal(withOrg['X-Trace'], 'abc');

  const withoutOrg = buildBillingRequestHeaders(
    'GET',
    null,
    () => ({ 'X-Custom-Tenant': 'keep-me' }),
    { Accept: 'text/csv' }
  );
  assert.equal(withoutOrg['X-Organization-Id'], undefined);
  assert.equal(withoutOrg['X-Custom-Tenant'], 'keep-me');
  assert.equal(withoutOrg.Accept, 'text/csv');
});

test('resolveDraftIdempotencyKey 按指纹复用或轮换幂等键', () => {
  let seq = 0;
  const factory = () => `idem-${++seq}`;
  const first = resolveDraftIdempotencyKey(null, 'fp-1', factory);
  assert.deepEqual(first, { fingerprint: 'fp-1', key: 'idem-1' });

  // 关闭重开或失败重试且参数指纹未变时必须复用同一幂等键。
  const retried = resolveDraftIdempotencyKey(first, 'fp-1', factory);
  assert.deepEqual(retried, first);

  // 参数变更后生成新幂等键。
  const changed = resolveDraftIdempotencyKey(retried, 'fp-2', factory);
  assert.deepEqual(changed, { fingerprint: 'fp-2', key: 'idem-2' });
});

test('会话级多草稿幂等键映射支持 A -> B -> A 交替复用与成功清除', () => {
  const store = new Map<string, string>();
  let seq = 0;
  const factory = () => `session-idem-${++seq}`;

  const keyA1 = getOrCreateSessionIdempotencyKey(store, 'fp-A', factory);
  const keyB1 = getOrCreateSessionIdempotencyKey(store, 'fp-B', factory);
  const keyA2 = getOrCreateSessionIdempotencyKey(store, 'fp-A', factory);

  assert.equal(keyA1, 'session-idem-1');
  assert.equal(keyB1, 'session-idem-2');
  assert.equal(keyA2, 'session-idem-1');

  // 仅清除 A 后，B 仍保持原幂等键，而新的 A 获得全新幂等键。
  clearSessionIdempotencyKey(store, 'fp-A');
  assert.equal(
    getOrCreateSessionIdempotencyKey(store, 'fp-B', factory),
    'session-idem-2'
  );
  assert.equal(
    getOrCreateSessionIdempotencyKey(store, 'fp-A', factory),
    'session-idem-3'
  );
});

test('跨时区定价边界工具准确对齐服务端汇总时区与 UTC 整点并保留未修改边界', () => {
  assert.equal(formatUtcOffset(480), 'UTC+08:00');
  assert.equal(formatUtcOffset(-300), 'UTC-05:00');
  assert.equal(formatUtcOffset(330), 'UTC+05:30');
  assert.equal(
    formatRollupTimezoneLabel('Asia/Shanghai', 480),
    'Asia/Shanghai'
  );
  assert.equal(formatRollupTimezoneLabel('UTC+08:00', 480), 'UTC+08:00');

  // 模拟浏览器处于 UTC，后端汇总时区为东八区（+480 分钟）的 llm_token 规则。
  const utcBrowserDay = dayjs('2026-12-10').utcOffset(0, true);
  const submittedToken = formatBoundaryForSubmit(
    utcBrowserDay,
    'llm_token',
    'Asia/Shanghai',
    480
  );
  assert.equal(submittedToken, '2026-12-09T16:00:00.000Z');
  const parsedToken = parseBoundaryForPicker(
    submittedToken,
    'llm_token',
    'Asia/Shanghai',
    480
  );
  assert.equal(parsedToken?.format('YYYY-MM-DD'), '2026-12-10');
  assert.equal(
    formatBoundaryForDisplay(submittedToken, 'llm_token', 'Asia/Shanghai', 480),
    '2026-12-10'
  );

  // 模拟浏览器处于印度半小时时区（+330 分钟），算力规则严格按 UTC 整点提交与回填。
  const indiaBrowserHour = dayjs('2026-12-10 03:00').utcOffset(330, true);
  const submittedGpu = formatBoundaryForSubmit(
    indiaBrowserHour,
    'gpu_instance',
    'Asia/Kolkata',
    330
  );
  assert.equal(submittedGpu, '2026-12-10T03:00:00.000Z');
  const parsedGpu = parseBoundaryForPicker(
    submittedGpu,
    'gpu_instance',
    'Asia/Kolkata',
    330
  );
  assert.equal(parsedGpu?.format('YYYY-MM-DD HH:mm'), '2026-12-10 03:00');
  assert.equal(
    formatBoundaryForDisplay(submittedGpu, 'gpu_instance', 'Asia/Kolkata', 330),
    '2026-12-10 03:00 UTC'
  );

  // 编辑时未改动边界必须原样保留原始 ISO 字符串（含非规范化格式或遗留分秒）。
  const legacyTokenIso = '2026-12-09T16:00:00+00:00';
  const initialTokenPicker = parseBoundaryForPicker(
    legacyTokenIso,
    'llm_token',
    'Asia/Shanghai',
    480
  );
  assert.equal(
    formatBoundaryForSubmit(
      initialTokenPicker,
      'llm_token',
      'Asia/Shanghai',
      480,
      legacyTokenIso,
      initialTokenPicker
    ),
    legacyTokenIso
  );
  assert.equal(
    formatBoundaryForSubmit(
      initialTokenPicker?.date(11),
      'llm_token',
      'Asia/Shanghai',
      480,
      legacyTokenIso,
      initialTokenPicker
    ),
    '2026-12-10T16:00:00.000Z'
  );

  const legacyGpuIso = '2026-12-10T03:15:00Z';
  const initialGpuPicker = parseBoundaryForPicker(
    legacyGpuIso,
    'gpu_instance',
    'Asia/Kolkata',
    330
  );
  assert.equal(
    formatBoundaryForSubmit(
      initialGpuPicker,
      'gpu_instance',
      'Asia/Kolkata',
      330,
      legacyGpuIso,
      initialGpuPicker
    ),
    legacyGpuIso
  );
  assert.equal(
    formatBoundaryForSubmit(
      initialGpuPicker?.hour(4).minute(0).second(0),
      'gpu_instance',
      'Asia/Kolkata',
      330,
      legacyGpuIso,
      initialGpuPicker
    ),
    '2026-12-10T04:00:00.000Z'
  );
});

test('纽约定价边界按目标日期双向处理冬令时、夏令时及切换日', () => {
  const zone = 'America/New_York';
  for (const [date, utcHour, staleOffset] of [
    ['2026-01-15', '05', -240],
    ['2026-07-01', '04', -300],
    ['2026-03-08', '05', -240],
    ['2026-03-09', '04', -300],
    ['2026-11-01', '04', -300],
    ['2026-11-02', '05', -240]
  ] as const) {
    const iso = date + 'T' + utcHour + ':00:00.000Z';
    assert.equal(
      formatBoundaryForSubmit(dayjs.utc(date), 'llm_token', zone, staleOffset),
      iso
    );
    assert.equal(
      parseBoundaryForPicker(iso, 'llm_token', zone, staleOffset)?.format(
        'YYYY-MM-DD'
      ),
      date
    );
    assert.equal(
      formatBoundaryForDisplay(iso, 'llm_token', zone, staleOffset),
      date
    );
  }
  const december = dayjs.utc('2026-12-10');
  assert.equal(
    formatBoundaryForSubmit(december, 'llm_token', 'UTC+08:00', 480),
    '2026-12-09T16:00:00.000Z'
  );
  assert.equal(
    parseBoundaryForPicker(
      '2026-12-09T16:00:00Z',
      'llm_token',
      'UTC+08:00',
      480
    )?.format('YYYY-MM-DD'),
    '2026-12-10'
  );
  assert.equal(
    formatBoundaryForSubmit(
      dayjs.utc('2018-11-04'),
      'llm_token',
      'America/Sao_Paulo',
      -180
    ),
    null
  );
});

test('分摊归属优先取项目缓存，同项目回退原规则，其他未知项目省略归属', () => {
  const original = { project_id: '51', owner_principal_id: 7 };
  assert.deepEqual(allocationOwnerFields(51, {}, original), {
    owner_principal_id: 7
  });
  assert.equal(JSON.stringify(allocationOwnerFields(1001, {}, original)), '{}');
  assert.deepEqual(
    allocationOwnerFields(51, { 51: { owner_principal_id: 8 } }, original),
    { owner_principal_id: 8 }
  );
  assert.deepEqual(
    allocationOwnerFields(
      1001,
      { 1001: { owner_principal_id: null } },
      original
    ),
    { owner_principal_id: null }
  );
});

test('resolveErrorKey 将状态码正确映射为国际化错误键', () => {
  assert.equal(resolveErrorKey(403), 'forbidden');
  assert.equal(resolveErrorKey(409), 'conflictError');
  assert.equal(resolveErrorKey(400), 'invalidRequest');
  assert.equal(resolveErrorKey(422), 'invalidRequest');
  assert.equal(resolveErrorKey(500), 'actionError');
});

test('validateDownloadResponse 放行合法文件并拦截错误 JSON 或伪造响应', async () => {
  const csvBlob = new Blob(['a,b\n1,2'], { type: 'text/csv' });
  const okCsv = await validateDownloadResponse(
    {
      status: 200,
      data: csvBlob,
      headers: { 'content-type': 'text/csv; charset=utf-8' }
    },
    'text/csv'
  );
  assert.deepEqual(okCsv, { ok: true, blob: csvBlob });

  const htmlBlob = new Blob(['<h1>Invoice</h1>'], { type: 'text/html' });
  const okHtml = await validateDownloadResponse(
    {
      status: 200,
      data: htmlBlob,
      headers: {
        get: (name: string) =>
          name === 'content-type' ? 'text/html; charset=utf-8' : null
      }
    },
    'text/html'
  );
  assert.deepEqual(okHtml, { ok: true, blob: htmlBlob });

  const err422 = await validateDownloadResponse(
    {
      status: 422,
      data: new Blob([JSON.stringify({ detail: 'Too many rows' })]),
      headers: { 'content-type': 'application/json' }
    },
    'text/csv'
  );
  assert.deepEqual(err422, { ok: false, errorKey: 'exportRange' });

  const err403 = await validateDownloadResponse(
    {
      status: 403,
      data: new Blob([JSON.stringify({ message: 'Forbidden' })]),
      headers: { 'content-type': 'application/problem+json' }
    },
    'text/csv'
  );
  assert.deepEqual(err403, { ok: false, errorKey: 'forbidden' });

  const err409 = await validateDownloadResponse(
    {
      status: 409,
      data: new Blob([JSON.stringify({ error: 'Conflict' })]),
      headers: { 'content-type': 'application/json' }
    },
    'text/csv'
  );
  assert.deepEqual(err409, { ok: false, errorKey: 'conflictError' });

  const fake200Json = await validateDownloadResponse(
    {
      status: 200,
      data: new Blob([JSON.stringify({ detail: 'Unexpected JSON' })]),
      headers: { 'content-type': 'application/json' }
    },
    'text/csv'
  );
  assert.deepEqual(fake200Json, { ok: false, errorKey: 'exportError' });

  const nonBlob = await validateDownloadResponse(
    {
      status: 200,
      data: 'not-a-blob',
      headers: { 'content-type': 'text/csv' }
    },
    'text/csv'
  );
  assert.deepEqual(nonBlob, { ok: false, errorKey: 'exportError' });
});
