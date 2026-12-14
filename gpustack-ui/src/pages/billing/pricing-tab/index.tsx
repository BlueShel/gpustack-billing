/**
 * Tab 5：定价规则与计费设置页签。
 *
 * 平台管理员可编辑全局计费配置、同步现有模型路由定价并维护分维度定价规则；
 * 全局单价、汇率、税率与规则单价全部采用 8/6 位精确十进制字符串回填与提交，
 * 并严格按服务端 IANA 汇总时区（Token 按自然日 00:00:00）与 UTC（算力/存储按 HH:00:00）
 * 解析、校验并提交生效时间边界，未改动边界时原样保留既有 ISO 字符串。
 */
import { CardWrapper } from '@gpustack/core-ui';
import { App, Button, Flex, Form, Input, Select, Tag, Typography } from 'antd';
import dayjs from 'dayjs';
import utc from 'dayjs/plugin/utc';
import { useState } from 'react';
import {
  Editor,
  Field,
  Fields,
  FormContext,
  hydrateDecimalFields,
  normalizeDecimalFields,
  Records
} from '../components/records';
import {
  BillingRow,
  categories,
  currencySymbolFor,
  formatBoundaryForDisplay,
  formatBoundaryForSubmit,
  formatDecimalInput,
  formatRollupTimezoneLabel,
  money,
  parseBoundaryForPicker,
  TabProps,
  useBillingApi,
  useLabels
} from '../services';

dayjs.extend(utc);

const tokenPrices = [
  'input_price_per_1m',
  'cached_input_price_per_1m',
  'output_price_per_1m'
];
const defaultPrices = [
  ...tokenPrices,
  'gpu_hour_price',
  'cpu_unit_hour_price',
  'storage_gb_day_price'
].map((k) => 'default_' + k);
const operations = [
  'chat_completion',
  'completion',
  'embedding',
  'rerank',
  'image_generation',
  'audio_speech',
  'audio_transcription'
];

/** 8 位高精度十进制价格字段配置 */
const price = (key: string): Field => ({
  key,
  type: 'decimal',
  min: '0',
  maxScale: 8
});

export default function Pricing({ settings, refreshSettings }: TabProps) {
  const { api } = useBillingApi();
  const t = useLabels();
  const { message } = App.useApp();
  const [sync, setSync] = useState(false);
  const [revision, setRev] = useState(0);
  const [busy, setBusy] = useState(false);
  const [categoryFilter, setCategoryFilter] = useState<string>();
  const [searchInput, setSearchInput] = useState('');
  const [searchText, setSearchText] = useState('');

  const cap = settings.capabilities;
  const manage = cap.can_manage_pricing;
  const canSettings = cap.can_manage_settings;
  const rollupTimezone = settings.rollup_timezone;
  const rollupOffsetMinutes = settings.rollup_utc_offset_minutes ?? 0;
  const rollupTzLabel = formatRollupTimezoneLabel(
    rollupTimezone,
    rollupOffsetMinutes
  );

  const settingsFields: Field[] = [
    { key: 'currency', choices: ['CNY', 'USD'], required: true },
    {
      key: 'usd_to_cny_rate',
      type: 'decimal',
      min: '0.00000001',
      maxScale: 8,
      required: true
    },
    ...defaultPrices.map(price),
    { key: 'invoice_prefix', required: true, maxLength: 32 },
    {
      key: 'invoice_tax_rate',
      type: 'decimal',
      min: '0',
      max: '1',
      maxScale: 6
    },
    { key: 'allow_unpriced_fallback', type: 'boolean' }
  ];

  const syncFields: Field[] = defaultPrices
    .slice(0, 3)
    .concat('default_per_request_price')
    .map(price);

  const tokenPriceRenderer = (key: string) => (row: BillingRow) =>
    row.resource_category === 'llm_token'
      ? money(
          row[key + '_str'] ?? row[key],
          row.currency,
          currencySymbolFor(row.currency)
        )
      : '—';

  /**
   * 统一计算生效起止边界提交值：同类别且未修改时保留原 ISO，否则按服务端时区或 UTC 对齐。
   */
  const resolveSubmittedBounds = (
    values: BillingRow,
    ctx?: FormContext
  ): { effective_from: string | null; effective_to: string | null } => {
    const sameCategory =
      !ctx?.original?.resource_category ||
      ctx.original.resource_category === values.resource_category;
    return {
      effective_from: formatBoundaryForSubmit(
        values.effective_from,
        values.resource_category,
        rollupTimezone,
        rollupOffsetMinutes,
        sameCategory ? ctx?.original?.effective_from : null,
        sameCategory ? ctx?.initial?.effective_from : null
      ),
      effective_to: formatBoundaryForSubmit(
        values.effective_to,
        values.resource_category,
        rollupTimezone,
        rollupOffsetMinutes,
        sameCategory ? ctx?.original?.effective_to : null,
        sameCategory ? ctx?.initial?.effective_to : null
      )
    };
  };

  const ruleParams = {
    ...(categoryFilter ? { resource_category: categoryFilter } : {}),
    ...(searchText ? { search: searchText } : {})
  };

  return (
    <Flex vertical gap="middle">
      <Flex align="center" justify="space-between" wrap gap="small">
        <Typography.Title level={4} style={{ margin: 0 }}>
          {t('settings')}
        </Typography.Title>
        {/* token_unit_size 在后端固定为只读常量 1,000,000，仅作展示不随 PUT 提交。 */}
        <Tag>
          {t('token_unit_size')} ·{' '}
          {(settings.token_unit_size ?? 1000000).toLocaleString()}
        </Tag>
      </Flex>
      <CardWrapper>
        <Form
          key={settings.updated_at ?? settings.currency}
          disabled={!canSettings}
          initialValues={hydrateDecimalFields(settings, settingsFields)}
          layout="vertical"
          onFinish={async (v) => {
            setBusy(true);
            try {
              const { token_unit_size: _omit, ...rawPayload } = v;
              const payload = normalizeDecimalFields(
                rawPayload,
                settingsFields,
                settings
              );
              await api('settings', 'PUT', payload);
              message.success(t('saveSuccess'));
              refreshSettings();
            } finally {
              setBusy(false);
            }
          }}
        >
          <div
            style={{
              display: 'grid',
              gridTemplateColumns:
                'repeat(auto-fit,minmax(min(100%, 250px),1fr))',
              columnGap: 16
            }}
          >
            <Fields fields={settingsFields} />
          </div>
          {canSettings && (
            <Button loading={busy} type="primary" htmlType="submit">
              {t('save')}
            </Button>
          )}
        </Form>
      </CardWrapper>
      <Typography.Title level={4}>{t('pricingRules')}</Typography.Title>
      <Flex gap="small" wrap align="center">
        <Select
          allowClear
          placeholder={t('resource_category')}
          aria-label={t('resource_category')}
          style={{ minWidth: 160 }}
          value={categoryFilter}
          options={categories.map((value) => ({ value, label: t(value) }))}
          onChange={setCategoryFilter}
        />
        <Input.Search
          allowClear
          placeholder={t('searchPlaceholder')}
          aria-label={t('searchPlaceholder')}
          style={{ width: 240 }}
          value={searchInput}
          onChange={(e) => {
            setSearchInput(e.target.value);
            if (!e.target.value) setSearchText('');
          }}
          onSearch={(value) => setSearchText(value.trim())}
        />
        {manage && <Button onClick={() => setSync(true)}>{t('sync')}</Button>}
      </Flex>
      <Records
        key={`${revision}-${categoryFilter ?? ''}-${searchText}`}
        path="pricing-rules"
        params={ruleParams}
        currency={settings.currency}
        currencySymbol={currencySymbolFor(
          settings.currency,
          settings.currency_symbol
        )}
        manage={manage}
        columns={[
          'name',
          'resource_category',
          'match_key',
          'operation',
          'currency',
          ...tokenPrices,
          'per_request_price',
          'unit_price',
          'priority',
          'enabled',
          'effective_from',
          'effective_to'
        ]}
        defaults={{
          currency: settings.currency,
          enabled: true,
          priority: 100,
          resource_category: 'llm_token',
          match_key: '*'
        }}
        prepareInitial={(row) => ({
          ...row,
          effective_from: parseBoundaryForPicker(
            row.effective_from,
            row.resource_category ?? 'llm_token',
            rollupTimezone,
            rollupOffsetMinutes
          ),
          effective_to: parseBoundaryForPicker(
            row.effective_to,
            row.resource_category ?? 'llm_token',
            rollupTimezone,
            rollupOffsetMinutes
          )
        })}
        prepare={(
          { effective_from: _from, effective_to: _to, ...values },
          ctx
        ) => {
          const bounds = resolveSubmittedBounds(
            { ...values, effective_from: _from, effective_to: _to },
            ctx
          );
          return {
            ...values,
            operation: values.operation || null,
            model_route_id: values.model_route_id ?? null,
            effective_from: bounds.effective_from,
            effective_to: bounds.effective_to
          };
        }}
        validate={(values, ctx) => {
          const bounds = resolveSubmittedBounds(values, ctx);
          if (
            (values.effective_from && !bounds.effective_from) ||
            (values.effective_to && !bounds.effective_to)
          ) {
            return t('invalidEffectiveMidnight', { tz: rollupTzLabel });
          }
          if (
            bounds.effective_from &&
            bounds.effective_to &&
            dayjs.utc(bounds.effective_from).valueOf() >=
              dayjs.utc(bounds.effective_to).valueOf()
          ) {
            return t('invalidEffectiveRange');
          }
          return null;
        }}
        render={{
          input_price_per_1m: tokenPriceRenderer('input_price_per_1m'),
          cached_input_price_per_1m: tokenPriceRenderer(
            'cached_input_price_per_1m'
          ),
          output_price_per_1m: tokenPriceRenderer('output_price_per_1m'),
          per_request_price: tokenPriceRenderer('per_request_price'),
          unit_price: (row) => {
            if (row.resource_category === 'llm_token') return '—';
            const unit =
              row.resource_category === 'gpu_instance'
                ? 'gpu_hours'
                : row.resource_category === 'cpu_instance'
                  ? 'unit_hours'
                  : 'gib_days';
            return (
              money(
                row.unit_price_str ?? row.unit_price,
                row.currency,
                currencySymbolFor(row.currency)
              ) +
              ' / ' +
              t(unit)
            );
          },
          effective_from: (row) =>
            formatBoundaryForDisplay(
              row.effective_from,
              row.resource_category,
              rollupTimezone,
              rollupOffsetMinutes
            ),
          effective_to: (row) =>
            formatBoundaryForDisplay(
              row.effective_to,
              row.resource_category,
              rollupTimezone,
              rollupOffsetMinutes
            )
        }}
        fields={[
          { key: 'name', required: true, maxLength: 128 },
          { key: 'resource_category', choices: categories, required: true },
          { key: 'match_key', required: true, maxLength: 255 },
          {
            key: 'model_route_id',
            type: 'number',
            min: 1,
            hide: (v) => v.resource_category !== 'llm_token'
          },
          {
            key: 'operation',
            choices: operations,
            hide: (v) => v.resource_category !== 'llm_token'
          },
          { key: 'currency', required: true, choices: ['CNY', 'USD'] },
          ...tokenPrices.concat('per_request_price').map((k) => ({
            ...price(k),
            hide: (v: BillingRow) => v.resource_category !== 'llm_token'
          })),
          {
            ...price('unit_price'),
            hide: (v) => v.resource_category === 'llm_token'
          },
          { key: 'priority', type: 'number' },
          { key: 'enabled', type: 'boolean' },
          {
            key: 'effective_from',
            type: 'datetime',
            granularity: (v) =>
              v.resource_category === 'llm_token' ? 'day' : 'hour',
            hint: (v) =>
              v.resource_category === 'llm_token'
                ? { key: 'effectiveDayHint', values: { tz: rollupTzLabel } }
                : 'effectiveHourHint'
          },
          {
            key: 'effective_to',
            type: 'datetime',
            granularity: (v) =>
              v.resource_category === 'llm_token' ? 'day' : 'hour',
            hint: (v) =>
              v.resource_category === 'llm_token'
                ? { key: 'effectiveDayHint', values: { tz: rollupTzLabel } }
                : 'effectiveHourHint'
          },
          { key: 'description' }
        ]}
      />
      {sync && (
        <Editor
          title="sync"
          initial={{
            ...Object.fromEntries(
              defaultPrices
                .slice(0, 3)
                .map((k) => [
                  k,
                  formatDecimalInput(settings[k + '_str'] ?? settings[k]) ?? '0'
                ])
            ),
            default_per_request_price: '0'
          }}
          fields={syncFields}
          onClose={() => setSync(false)}
          onSave={async (v) => {
            const result = await api('pricing-rules/sync-models', 'POST', v);
            message.success(
              t('syncResult', {
                created: result.created,
                skipped: result.skipped
              })
            );
            setRev((n) => n + 1);
          }}
        />
      )}
    </Flex>
  );
}
