/**
 * 计费金额高精度格式化与十进制数值处理工具模块。
 *
 * 使用纯字符串规格化与 BigInt 定点比较/舍入，避免 JavaScript 浮点数在
 * 8 位小数微额（如 `0.00000001`）或超大金额下出现精度漂移与科学计数法失真，
 * 并按行自身币种解析货币符号，防止历史外币账单或预算继承全局符号。
 */

/**
 * 按指定币种返回货币符号（`'USD' -> '$'`，`'CNY' -> '¥'`），其余情况回退到 `fallback ?? '¥'`。
 */
export function currencySymbolFor(
  currency?: string,
  fallback?: string
): string {
  if (currency === 'USD') return '$';
  if (currency === 'CNY') return '¥';
  return fallback ?? '¥';
}

/**
 * 将后端十进制字符串、科学计数法或普通数字规范化为精确十进制输入字符串：
 * - 无效值、空字符串或非有限数字返回 `undefined`
 * - 完整保留如 `0.00000001` 与 `999999999999.99999999` 的有效数字
 * - 去除多余前导零与小数末尾无效零，并将 `-0` 统一规范为 `'0'`
 */
export function formatDecimalInput(
  value?: string | number | null
): string | undefined {
  if (value == null) return undefined;
  let raw: string;
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return undefined;
    raw = String(value);
  } else if (typeof value === 'string') {
    raw = value.trim();
    if (!raw) return undefined;
  } else {
    return undefined;
  }

  const match = raw.match(
    /^([+-])?(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/
  );
  if (!match) return undefined;

  const sign = match[1] === '-' ? '-' : '';
  const intPart = match[2] ?? '';
  const fracPart = match[3] ?? match[4] ?? '';
  const exp = match[5] ? Number.parseInt(match[5], 10) : 0;
  // 限制极端指数输入，防止超大字符串拼接。
  if (!Number.isSafeInteger(exp) || Math.abs(exp) > 1000) return undefined;

  const digits = intPart + fracPart;
  const dotIndex = intPart.length + exp;

  let whole: string;
  let frac: string;
  if (dotIndex <= 0) {
    whole = '0';
    frac = '0'.repeat(-dotIndex) + digits;
  } else if (dotIndex >= digits.length) {
    whole = digits + '0'.repeat(dotIndex - digits.length);
    frac = '';
  } else {
    whole = digits.slice(0, dotIndex);
    frac = digits.slice(dotIndex);
  }

  whole = whole.replace(/^0+/, '') || '0';
  frac = frac.replace(/0+$/, '');
  if (whole === '0' && frac === '') return '0';
  return sign + whole + (frac ? '.' + frac : '');
}

/**
 * 将规范化十进制字符串拆解为无符号 BigInt 放大整数用于精确比较。
 */
function splitNormalized(normalized: string): {
  negative: boolean;
  integer: string;
  fraction: string;
} {
  const negative = normalized.startsWith('-');
  const unsigned = negative ? normalized.slice(1) : normalized;
  const [integer, fraction = ''] = unsigned.split('.');
  return { negative, integer, fraction };
}

/**
 * 使用 BigInt 对两个十进制字符串或数字进行精确大小比较，返回 `-1`、`0` 或 `1`（无效输入返回 `NaN`）。
 */
export function compareDecimals(
  a: string | number,
  b: string | number
): number {
  const normA = formatDecimalInput(a);
  const normB = formatDecimalInput(b);
  if (normA == null || normB == null) return Number.NaN;

  const pa = splitNormalized(normA);
  const pb = splitNormalized(normB);
  const scale = Math.max(pa.fraction.length, pb.fraction.length);
  const va =
    (pa.negative ? -1n : 1n) *
    BigInt(pa.integer + pa.fraction.padEnd(scale, '0'));
  const vb =
    (pb.negative ? -1n : 1n) *
    BigInt(pb.integer + pb.fraction.padEnd(scale, '0'));

  if (va < vb) return -1;
  if (va > vb) return 1;
  return 0;
}

/**
 * 返回十进制数值有效小数位数（用于校验后端 Numeric(20, 8) / Numeric(10, 6) / Numeric(7, 4) 精度上限）。
 */
export function decimalScale(value: string | number): number {
  const normalized = formatDecimalInput(value);
  if (normalized == null) return Number.NaN;
  const dot = normalized.indexOf('.');
  return dot === -1 ? 0 : normalized.length - dot - 1;
}

/**
 * 将金额数值或十进制字符串格式化为带币种符号的展示文本：
 * - 无效值或空字符串返回 `'—'`
 * - `0` 显示为 2 位小数（如 `¥0.00`）
 * - `0 < |v| < 0.01` 的微额显示 4~6 位小数
 * - `|v| >= 0.01` 显示千分位及 2~4 位小数
 * - 舍入后数值为 0 时自动隐藏负号（避免出现 `−¥0.0000`）
 */
export function money(value: unknown, currency?: string, symbol?: string) {
  if (typeof value !== 'number' && typeof value !== 'string') {
    return '—';
  }
  const normalized = formatDecimalInput(value);
  if (normalized == null) {
    return '—';
  }

  const { negative, integer, fraction } = splitNormalized(normalized);
  const isZero = integer === '0' && fraction === '';
  // 根据原始量级决定展示精度：微额（0 < |v| < 0.01）保留 4~6 位小数，常规金额保留 2~4 位小数。
  const tiny =
    !isZero && integer === '0' && fraction.padEnd(2, '0').slice(0, 2) === '00';
  const minimum = tiny ? 4 : 2;
  const maximum = tiny ? 6 : 4;
  // 避免生产打包将 BigInt 幂运算 ** 转译为 Math.pow(10n, ...) 导致浏览器报错。
  const scale = BigInt('1' + '0'.repeat(maximum));
  const digits = fraction.padEnd(maximum + 1, '0');

  // 使用 BigInt 完成半入舍入，避免大整数与小数拼接后的精度漂移。
  const rounded =
    BigInt(integer) * scale +
    BigInt(digits.slice(0, maximum)) +
    (Number(digits[maximum]) >= 5 ? 1n : 0n);

  const whole = (rounded / scale).toLocaleString('en-US');
  const decimals = (rounded % scale)
    .toString()
    .padStart(maximum, '0')
    .replace(/0+$/, '')
    .padEnd(minimum, '0');

  // 仅当舍入后绝对值大于 0 时才渲染负号，防止极小负数舍入为 −¥0.0000。
  const sign = negative && rounded > 0n ? '−' : '';
  return sign + currencySymbolFor(currency, symbol) + whole + '.' + decimals;
}
