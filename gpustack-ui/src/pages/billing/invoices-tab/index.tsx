/**
 * Tab 2：账单与报表页签。
 *
 * 提供账单分页列表、跨重试/重开保留幂等键的账单生成弹窗、账单详情抽屉（含逐项明细快照）、
 * 状态流转（签发 / 标记已付 / 作废 / 删除草稿或已作废账单）以及 CSV / HTML 对账单导出。
 */
import {
  App,
  Button,
  Descriptions,
  Drawer,
  Flex,
  Popconfirm,
  Space,
  Spin
} from 'antd';
import dayjs from 'dayjs';
import { useContext, useRef, useState } from 'react';
import { Editor, Grid, Records, Retry } from '../components/records';
import {
  BillingRow,
  BillingSessionContext,
  clearSessionIdempotencyKey,
  currencySymbolFor,
  formatDecimalInput,
  getOrCreateSessionIdempotencyKey,
  money,
  TabProps,
  useBillingApi,
  useLabels,
  useQuery
} from '../services';

const cols = [
  'invoice_no',
  'period_start',
  'period_end',
  'scope_name',
  'subtotal_amount',
  'tax_amount',
  'total_amount',
  'status',
  'created_at'
];

const detailCols = [
  'invoice_no',
  'period_start',
  'period_end',
  'scope_type',
  'scope_name',
  'subtotal_amount',
  'tax_amount',
  'total_amount',
  'status',
  'currency',
  'tax_rate',
  'issued_at',
  'paid_at',
  'created_at',
  'notes'
];

/**
 * 账单详情抽屉：展示账单抬头快照、`billing_invoice_items` 明细表与一键导出按钮。
 */
function Detail({ id, onClose }: { id: number; onClose: () => void }) {
  const { download } = useBillingApi();
  const q = useQuery('invoices/' + id);
  const t = useLabels();
  const d = q.data;
  const rowSymbol = d
    ? currencySymbolFor(d.currency, d.currency_symbol)
    : undefined;
  return (
    <Drawer
      open
      onClose={onClose}
      title={d?.invoice_no ?? t('details')}
      size="large"
      extra={
        d && (
          <Space size="small">
            {['csv', 'html'].map((format) => (
              <Button
                key={format}
                size="small"
                onClick={() =>
                  download(
                    'invoices/' + d.id + '/export',
                    d.invoice_no + '.' + format,
                    'GET',
                    { format }
                  )
                }
              >
                {t(format)}
              </Button>
            ))}
          </Space>
        )
      }
    >
      {q.error ? (
        <Retry reload={q.reload} />
      ) : !d ? (
        <Flex justify="center" style={{ paddingBlock: 32 }}>
          <Spin />
        </Flex>
      ) : (
        <Flex vertical gap="middle">
          <Descriptions
            column={{ xs: 1, sm: 2 }}
            items={detailCols.map((k) => ({
              key: k,
              label: t(k),
              children: k.endsWith('amount')
                ? money(d[k + '_str'] ?? d[k], d.currency, rowSymbol)
                : k === 'status' || k === 'currency' || k === 'scope_type'
                  ? d[k]
                    ? t(d[k])
                    : '—'
                  : k === 'tax_rate'
                    ? (Number(d[k] ?? 0) * 100).toLocaleString(undefined, {
                        maximumFractionDigits: 4
                      }) + '%'
                    : k === 'issued_at' || k === 'paid_at' || k === 'created_at'
                      ? d[k]
                        ? dayjs(d[k]).format('YYYY-MM-DD HH:mm')
                        : '—'
                      : k === 'notes'
                        ? d[k] || '—'
                        : (d[k] ?? '—')
            }))}
          />
          <Grid
            currency={d.currency}
            currencySymbol={rowSymbol}
            render={{
              dimension_info: (row) =>
                row.dimension_info && (
                  <Flex vertical gap={2}>
                    {[
                      'organization_name',
                      'user_name',
                      'project_name',
                      'pricing_rule_name',
                      'uncached_input_tokens',
                      'allocation_percent',
                      'operation',
                      'input_price_per_1m',
                      'cached_input_price_per_1m',
                      'output_price_per_1m',
                      'per_request_price'
                    ]
                      .filter((key) => row.dimension_info[key] != null)
                      .map((key) => (
                        <span key={key}>
                          {t(key)} ·{' '}
                          {key === 'operation'
                            ? t(row.dimension_info[key])
                            : key === 'uncached_input_tokens'
                              ? Math.round(
                                  Number(row.dimension_info[key])
                                ).toLocaleString()
                              : key === 'allocation_percent'
                                ? Number(
                                    row.dimension_info[key]
                                  ).toLocaleString(undefined, {
                                    maximumFractionDigits: 2
                                  }) + '%'
                                : key.includes('price')
                                  ? money(
                                      row.dimension_info[key + '_str'] ??
                                        row.dimension_info[key],
                                      d.currency,
                                      rowSymbol
                                    )
                                  : row.dimension_info[key]}
                        </span>
                      ))}
                  </Flex>
                )
            }}
            rows={d.items ?? []}
            columns={[
              'item_name',
              'resource_category',
              'input_tokens',
              'cached_tokens',
              'output_tokens',
              'request_count',
              'quantity',
              'unit',
              'unit_price',
              'amount',
              'dimension_info'
            ]}
          />
        </Flex>
      )}
    </Drawer>
  );
}

export default function Invoices({ settings, period }: TabProps) {
  const { api, download } = useBillingApi();
  const { message } = App.useApp();
  const t = useLabels();
  const cap = settings.capabilities;
  const isGlobalAdmin =
    cap.is_platform_admin && cap.current_principal_id == null;

  // 从租户会话上下文读取多草稿幂等键映射表，切换页签或并发提交多草稿均不丢失未确认幂等键。
  const session = useContext(BillingSessionContext);
  const fallbackKeysRef = useRef<Map<string, string>>(new Map());
  const idempotencyKeys =
    session?.invoiceIdempotencyKeys ?? fallbackKeysRef.current;
  const [draftValues, setDraftValues] = useState<BillingRow | null>(null);
  const selectedProjectLabelRef = useRef<Record<number, string>>({});
  const [generate, setGenerate] = useState(false);
  const [detail, setDetail] = useState<number>();
  const [revision, setRevision] = useState(0);

  const renderActions = (r: BillingRow, reload: () => void) => (
    <>
      <Button size="small" onClick={() => setDetail(r.id)}>
        {t('details')}
      </Button>
      {['csv', 'html'].map((format) => (
        <Button
          key={format}
          size="small"
          onClick={() =>
            download(
              'invoices/' + r.id + '/export',
              r.invoice_no + '.' + format,
              'GET',
              { format }
            )
          }
        >
          {t(format)}
        </Button>
      ))}
      {cap.can_generate_invoices &&
        (r.status === 'draft'
          ? ['issued', 'void', 'delete']
          : r.status === 'issued'
            ? ['paid', 'void']
            : r.status === 'void'
              ? ['delete']
              : []
        ).map((status) => (
          <Popconfirm
            key={status}
            title={t('confirm')}
            okText={t('confirmButton')}
            cancelText={t('cancel')}
            onConfirm={async () => {
              if (status === 'delete') {
                await api('invoices/' + r.id, 'DELETE');
                message.success(t('deleteSuccess'));
              } else {
                await api('invoices/' + r.id + '/status', 'PATCH', { status });
                message.success(t('saveSuccess'));
              }
              reload();
            }}
          >
            <Button
              size="small"
              danger={status === 'void' || status === 'delete'}
            >
              {t(
                (
                  {
                    issued: 'issue',
                    paid: 'pay',
                    void: 'voidAction',
                    delete: 'delete'
                  } as Record<string, string>
                )[status]
              )}
            </Button>
          </Popconfirm>
        ))}
    </>
  );

  const defaultInitial: BillingRow = {
    period: [dayjs(period.start_date), dayjs(period.end_date)],
    scope_type: isGlobalAdmin ? 'platform' : 'organization',
    scope_id: isGlobalAdmin ? undefined : cap.current_principal_id,
    tax_rate:
      formatDecimalInput(
        settings.invoice_tax_rate_str ?? settings.invoice_tax_rate
      ) ?? '0'
  };

  return (
    <Flex vertical gap="middle">
      {cap.can_generate_invoices && (
        <div>
          <Button type="primary" onClick={() => setGenerate(true)}>
            {t('generate')}
          </Button>
        </div>
      )}
      <Records
        key={revision}
        path="invoices"
        columns={cols}
        currency={settings.currency}
        currencySymbol={currencySymbolFor(
          settings.currency,
          settings.currency_symbol
        )}
        renderActions={renderActions}
      />
      {detail != null && (
        <Detail id={detail} onClose={() => setDetail(undefined)} />
      )}
      {generate && (
        <Editor
          title="generate"
          initial={draftValues ?? defaultInitial}
          fields={[
            { key: 'period', type: 'range', required: true },
            {
              key: 'scope_type',
              choices: isGlobalAdmin
                ? ['platform', 'organization', 'user', 'project']
                : ['organization', 'user', 'project'],
              required: true
            },
            {
              key: 'project_id',
              type: 'project',
              required: true,
              hide: (v) => v.scope_type !== 'project',
              projectProps: {
                onProjectsLoaded: (rows) => {
                  rows.forEach((row) => {
                    if (row?.id != null) {
                      selectedProjectLabelRef.current[Number(row.id)] = row.code
                        ? `${row.name} (${row.code})`
                        : String(row.name);
                    }
                  });
                },
                onProjectSelect: (project) => {
                  if (project?.id != null) {
                    selectedProjectLabelRef.current[Number(project.id)] =
                      project.code
                        ? `${project.name} (${project.code})`
                        : String(project.name);
                  }
                }
              },
              fallbackOption: (v) => {
                if (v.project_id == null) return undefined;
                const id = Number(v.project_id);
                return {
                  value: id,
                  label: selectedProjectLabelRef.current[id] ?? `#${id}`
                };
              }
            },
            {
              key: 'scope_id',
              type: 'number',
              min: 1,
              required: true,
              hide: (v) =>
                v.scope_type === 'platform' ||
                v.scope_type === 'project' ||
                (v.scope_type === 'organization' && !isGlobalAdmin)
            },
            {
              key: 'tax_rate',
              type: 'decimal',
              min: '0',
              max: '1',
              maxScale: 6
            },
            { key: 'notes' }
          ]}
          onClose={() => setGenerate(false)}
          onSave={async (values) => {
            const { period: range, project_id, ...v } = values;
            const data: BillingRow = {
              ...v,
              scope_id:
                v.scope_type === 'platform'
                  ? null
                  : v.scope_type === 'project'
                    ? project_id
                    : v.scope_type === 'organization' && !isGlobalAdmin
                      ? cap.current_principal_id
                      : v.scope_id,
              period_start: range[0].format('YYYY-MM-DD'),
              period_end: range[1].format('YYYY-MM-DD')
            };
            // 保存本次提交草稿，失败或关闭弹窗后重新打开可沿用原参数重试。
            setDraftValues({ ...values });
            const fingerprint = JSON.stringify({
              scope_type: data.scope_type,
              scope_id: data.scope_id ?? null,
              period_start: data.period_start,
              period_end: data.period_end,
              tax_rate: data.tax_rate ?? null,
              notes: data.notes ?? null
            });
            const idempotencyKey = getOrCreateSessionIdempotencyKey(
              idempotencyKeys,
              fingerprint
            );

            const result = await api(
              'invoices/generate',
              'POST',
              {
                ...data,
                idempotency_key: idempotencyKey
              },
              undefined,
              { errorKeys: { 409: 'idempotencyConflict' } }
            );
            // 仅在收到后端明确成功响应后从会话 Map 移除该指纹的幂等键并清空草稿。
            clearSessionIdempotencyKey(idempotencyKeys, fingerprint);
            setDraftValues(null);
            message.success(t('saveSuccess'));
            setRevision((n) => n + 1);
            setDetail(result.id);
          }}
        />
      )}
    </Flex>
  );
}
