/**
 * Tab 1：成本概览与明细页签。
 *
 * 展示 4 张 KPI 卡片、每日费用堆叠趋势图、费用构成环形图、多维筛选栏、
 * 6 维度分组明细表格与 CSV 导出入口。所有总计、环比与占比均直接使用后端计算结果。
 */
import BarChart from '@/pages/_components/bar-chart';
import PieChart from '@/pages/_components/pie-chart';
import { CardWrapper } from '@gpustack/core-ui';
import {
  Button,
  Col,
  Flex,
  Row,
  Segmented,
  Select,
  Spin,
  Tag,
  Typography
} from 'antd';
import { useState } from 'react';
import { Grid, Retry } from '../components/records';
import {
  BillingRow,
  categories,
  currencySymbolFor,
  money,
  TabProps,
  useBillingApi,
  useLabels,
  useQuery
} from '../services';

const dimensions = [
  ['organization', 'organization_ids', 'organizations'],
  ['user', 'user_ids', 'users'],
  ['model', 'model_names', 'models'],
  ['api_key', 'api_key_ids', 'api_keys'],
  ['project', 'project_ids', 'projects'],
  ['resource_category', 'resource_categories', 'categories']
];

const costs = [
  'token_cost',
  'gpu_instance_cost',
  'cpu_instance_cost',
  'storage_cost'
];

export default function Overview({ period, settings }: TabProps) {
  const { download } = useBillingApi();
  const t = useLabels();
  const [filters, setFilters] = useState<BillingRow>({});
  // 缓存当前账期未筛选时的完整下拉候选集，避免筛选后候选项闪烁或消失。
  const [cachedOptions, setCachedOptions] = useState<BillingRow>();
  const [group, setGroup] = useState('model');
  const [page, setPage] = useState(1);

  const payload = { ...period, filters };
  const hasFilters = Object.values(filters).some(
    (values) => Array.isArray(values) && values.length > 0
  );
  const s = useQuery('summary', 'POST', payload);
  const args = {
    ...payload,
    group_by: group,
    order_by: 'total_cost',
    descending: true
  };
  const b = useQuery('breakdown', 'POST', { ...args, page, perPage: 20 });

  const d = s.data;
  const currency = d?.currency ?? settings.currency;
  const currencySymbol = currencySymbolFor(
    currency,
    d?.currency_symbol ?? settings.currency_symbol
  );
  const fmt = (value: unknown) => money(value, currency, currencySymbol);
  const filterOptions =
    (!hasFilters ? d?.filter_options : undefined) ??
    cachedOptions ??
    d?.filter_options;

  const delta = Number(d?.delta_percent ?? 0);
  const deltaFormatted =
    (delta > 0 ? '+' : '') +
    delta.toLocaleString(undefined, { maximumFractionDigits: 2 }) +
    '%';
  const pieData = (d?.category_breakdown ?? [])
    .map((r: BillingRow) => ({
      name: t(r.category),
      value: Number(r.cost_str ?? r.cost ?? 0)
    }))
    .filter((item: { value: number }) => item.value > 0);
  const barSeries = d?.series?.length
    ? costs.map((k) => ({
        name: t(k),
        stack: 'cost',
        data: d.series.map((r: BillingRow) =>
          Number(r[k + '_str'] ?? r[k] ?? 0)
        )
      }))
    : [];

  return (
    <Flex vertical gap="middle">
      <Flex wrap gap="small">
        {dimensions.map(([label, key, options]) => (
          <Select
            key={key}
            mode="multiple"
            aria-label={t(label)}
            placeholder={t(label)}
            style={{ minWidth: 140 }}
            maxTagCount="responsive"
            value={filters[key] ?? []}
            options={
              key === 'resource_categories'
                ? categories.map((value) => ({ value, label: t(value) }))
                : (filterOptions?.[options] ?? []).map(
                    (v: string | BillingRow) =>
                      typeof v === 'string'
                        ? { label: v, value: v }
                        : { label: v.name, value: v.id }
                  )
            }
            onChange={(v) => {
              if (!hasFilters && d?.filter_options) {
                setCachedOptions(d.filter_options);
              }
              setFilters({ ...filters, [key]: v });
              setPage(1);
            }}
          />
        ))}
      </Flex>
      {s.error ? (
        <Retry reload={s.reload} />
      ) : !d ? (
        <Flex justify="center" style={{ paddingBlock: 32 }}>
          <Spin />
        </Flex>
      ) : (
        <>
          <Row gutter={[16, 16]}>
            {[
              [
                'total_cost',
                fmt(d.total_cost_str ?? d.total_cost),
                <Flex vertical gap={4}>
                  <div>
                    <Tag
                      color={
                        delta > 0
                          ? 'warning'
                          : delta < 0
                            ? 'success'
                            : undefined
                      }
                      title={t('previousPeriod')}
                    >
                      {deltaFormatted}
                    </Tag>
                  </div>
                  <Typography.Text type="secondary">
                    {t('previousPeriod')}:{' '}
                    {fmt(d.previous_total_cost_str ?? d.previous_total_cost)}
                  </Typography.Text>
                </Flex>
              ],
              [
                'token_cost',
                fmt(d.token_cost_str ?? d.token_cost),
                <Typography.Text type="secondary">
                  {['prompt_tokens', 'cached_tokens', 'completion_tokens']
                    .map(
                      (k) =>
                        `${t(k)} ${Math.round(Number(d[k] ?? 0)).toLocaleString()}`
                    )
                    .join(' · ')}
                </Typography.Text>
              ],
              [
                'infrastructure',
                <Flex vertical gap={4}>
                  <Typography.Text strong>
                    {t('compute_cost')} ·{' '}
                    {fmt(d.compute_cost_str ?? d.compute_cost)}
                  </Typography.Text>
                  <Typography.Text strong>
                    {t('storage_cost')} ·{' '}
                    {fmt(d.storage_cost_str ?? d.storage_cost)}
                  </Typography.Text>
                </Flex>,
                <Typography.Text type="secondary">
                  {[
                    `${t('gpu_hours')} ${Number(
                      d.gpu_hours ?? 0
                    ).toLocaleString(undefined, {
                      maximumFractionDigits: 2
                    })}`,
                    ...(Number(d.cpu_unit_hours ?? 0) > 0
                      ? [
                          `${t('unit_hours')} ${Number(
                            d.cpu_unit_hours
                          ).toLocaleString(undefined, {
                            maximumFractionDigits: 2
                          })}`
                        ]
                      : []),
                    `${t('storage_gb_days')} ${Number(
                      d.storage_gb_days ?? 0
                    ).toLocaleString(undefined, {
                      maximumFractionDigits: 2
                    })}`
                  ].join(' · ')}
                </Typography.Text>
              ],
              [
                'active_budgets',
                d.active_budgets,
                <Tag
                  color={Number(d.triggered_alerts) > 0 ? 'error' : undefined}
                >
                  {t('triggered_alerts')} · {d.triggered_alerts ?? 0}
                </Tag>
              ]
            ].map(([key, value, detail]) => (
              <Col key={String(key)} xs={24} sm={12} xl={6}>
                <CardWrapper style={{ height: '100%' }}>
                  <Typography.Text type="secondary">
                    {t(String(key))}
                  </Typography.Text>
                  <div style={{ marginBlock: 'var(--ant-margin-xs)' }}>
                    {typeof value === 'object' ? (
                      value
                    ) : (
                      <Typography.Title level={3} style={{ margin: 0 }}>
                        {value}
                      </Typography.Title>
                    )}
                  </div>
                  {detail}
                </CardWrapper>
              </Col>
            ))}
          </Row>
          <Row gutter={[16, 16]}>
            <Col xs={24} xl={14}>
              <CardWrapper>
                <Typography.Title level={5}>{t('trend')}</Typography.Title>
                <BarChart
                  height={280}
                  xAxisData={d.series.map((r: BillingRow) => r.date)}
                  seriesData={barSeries}
                  legendData={costs.map((k) => ({ name: t(k) }))}
                  grid={{ bottom: 28 }}
                  tooltipValueFormatter={fmt}
                  emptyDescription={t('empty')}
                />
              </CardWrapper>
            </Col>
            <Col xs={24} xl={10}>
              <CardWrapper>
                <Typography.Title level={5}>
                  {t('composition')}
                </Typography.Title>
                <PieChart
                  data={pieData}
                  total={Number(d.total_cost_str ?? d.total_cost ?? 0)}
                  totalLabel={t('total_cost')}
                  totalFormatter={() => fmt(d.total_cost_str ?? d.total_cost)}
                  tooltipValueFormatter={fmt}
                  emptyDescription={t('empty')}
                />
              </CardWrapper>
            </Col>
          </Row>
        </>
      )}
      <CardWrapper>
        <Flex vertical gap="small">
          <Flex justify="space-between" align="center" wrap gap="small">
            <Flex align="center" gap="small" wrap>
              <Typography.Text type="secondary">
                {t('group_by')}
              </Typography.Text>
              <Segmented
                aria-label={t('group_by')}
                value={group}
                options={dimensions.map(([value]) => ({
                  value,
                  label: t(value)
                }))}
                onChange={(v) => {
                  setGroup(String(v));
                  setPage(1);
                }}
              />
            </Flex>
            <Button
              onClick={() =>
                download(
                  'breakdown/export',
                  'billing-' + period.start_date + '.csv',
                  'POST',
                  args
                )
              }
            >
              {t('export')}
            </Button>
          </Flex>
          {b.error ? (
            <Retry reload={b.reload} />
          ) : (
            <Grid
              rowKey="key"
              currency={currency}
              currencySymbol={currencySymbol}
              columns={[
                'name',
                'token_cost',
                'compute_cost',
                'storage_cost',
                'total_cost',
                'cost_share_percent',
                'api_requests',
                'prompt_tokens',
                'cached_tokens',
                'completion_tokens',
                'gpu_hours',
                'storage_gb_days'
              ]}
              render={{
                name: (r) =>
                  group === 'resource_category'
                    ? t(r.key)
                    : r.key === 'None'
                      ? t(group === 'project' ? 'unallocated' : 'unassigned')
                      : r.name
              }}
              rows={b.data?.items ?? []}
              page={page}
              total={b.data?.pagination?.total}
              onPage={setPage}
              loading={b.loading}
            />
          )}
        </Flex>
      </CardWrapper>
    </Flex>
  );
}
