import dayjs, { Dayjs } from 'dayjs';
import utc from 'dayjs/plugin/utc';

dayjs.extend(utc);

export function formatUtcOffset(offsetMinutes = 0): string {
  const safe = Number.isFinite(offsetMinutes) ? Math.trunc(offsetMinutes) : 0;
  const sign = safe >= 0 ? '+' : '-';
  const abs = Math.abs(safe);
  const hours = String(Math.floor(abs / 60)).padStart(2, '0');
  const minutes = String(abs % 60).padStart(2, '0');
  return `UTC${sign}${hours}:${minutes}`;
}

function rollupFormatter(timezone?: string) {
  if (!timezone) return undefined;
  try {
    return new Intl.DateTimeFormat('en-GB', {
      timeZone: timezone,
      calendar: 'iso8601',
      numberingSystem: 'latn',
      hourCycle: 'h23',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit'
    });
  } catch {
    return undefined;
  }
}

export function formatRollupTimezoneLabel(
  timezone?: string,
  offsetMinutes = 0
): string {
  if (timezone && rollupFormatter(timezone)) return timezone;
  const offset = formatUtcOffset(offsetMinutes);
  return timezone && timezone !== offset ? `${timezone} (${offset})` : offset;
}

// 以 UTC 模式承载墙钟字段，避免浏览器时区改变日期选择器的回显。
function wallClock(formatter: Intl.DateTimeFormat, instant: Dayjs): Dayjs {
  const parts = Object.fromEntries(
    formatter
      .formatToParts(instant.toDate())
      .map(({ type, value }) => [type, value])
  );
  return dayjs.utc(
    `${parts.year.padStart(4, '0')}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}:${parts.second}Z`
  );
}

export function parseBoundaryForPicker(
  iso: string | null | undefined,
  category: string,
  rollupTimezone?: string,
  fallbackOffsetMinutes = 0
): Dayjs | undefined {
  if (!iso) return undefined;
  const parsed = dayjs.utc(iso);
  if (!parsed.isValid()) return undefined;
  if (category !== 'llm_token') return parsed.millisecond(0);

  const formatter = rollupFormatter(rollupTimezone);
  const local = formatter
    ? wallClock(formatter, parsed)
    : parsed.add(fallbackOffsetMinutes, 'minute');
  return local.startOf('day');
}

export function formatBoundaryForSubmit(
  pickerValue: Dayjs | null | undefined,
  category: string,
  rollupTimezone?: string,
  fallbackOffsetMinutes = 0,
  originalIso?: string | null,
  initialPickerValue?: Dayjs | null
): string | null {
  if (!pickerValue?.isValid()) return null;

  const isToken = category === 'llm_token';
  const pattern = isToken ? 'YYYY-MM-DD' : 'YYYY-MM-DD HH:mm:ss';
  if (
    originalIso &&
    pickerValue.format(pattern) === initialPickerValue?.format(pattern)
  ) {
    return originalIso;
  }

  const targetDay = pickerValue.format('YYYY-MM-DD');
  if (!isToken)
    return dayjs
      .utc(pickerValue.format('YYYY-MM-DDTHH:00:00[Z]'))
      .toISOString();

  const midnight = dayjs.utc(targetDay);
  const formatter = rollupFormatter(rollupTimezone);
  if (!formatter)
    return midnight.subtract(fallbackOffsetMinutes, 'minute').toISOString();

  // 取目标日前后两侧的真实偏移，逐个转换并回验当地零点。
  // 若零点重复则取最早时刻，若零点不存在则由表单提示选择其他日期。
  const candidates = [-1, 0, 1].map((days) => {
    const sample = midnight.add(days, 'day');
    const offsetMs = wallClock(formatter, sample).diff(sample);
    return midnight.subtract(offsetMs, 'millisecond');
  });
  const exact = candidates
    .filter(
      (instant) =>
        wallClock(formatter, instant).valueOf() === midnight.valueOf()
    )
    .sort((a, b) => a.valueOf() - b.valueOf());
  return exact[0]?.toISOString() ?? null;
}

export function formatBoundaryForDisplay(
  iso: string | null | undefined,
  category: string,
  rollupTimezone?: string,
  fallbackOffsetMinutes = 0
): string {
  const value = parseBoundaryForPicker(
    iso,
    category,
    rollupTimezone,
    fallbackOffsetMinutes
  );
  if (!value) return '—';
  return value.format(
    category === 'llm_token' ? 'YYYY-MM-DD' : 'YYYY-MM-DD HH:mm [UTC]'
  );
}
