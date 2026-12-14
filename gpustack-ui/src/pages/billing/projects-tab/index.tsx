/**
 * Tab 4：团队与项目分摊（Projects & Chargeback）页签。
 *
 * 包含成本中心项目 CRUD（支持归档）、服务端分页搜索的项目选择器（无 1000 条截断）、
 * 高精度百分比分摊规则管理（0 < p <= 100%）、以及 Chargeback 汇总卡片、饼图与 CSV 导出。
 */
import PieChart from '@/pages/_components/pie-chart';
import { CardWrapper } from '@gpustack/core-ui';
import {
  App,
  Button,
  Col,
  Flex,
  Popconfirm,
  Row,
  Spin,
  Typography
} from 'antd';
import { useState } from 'react';
import { ProjectSelect } from '../components/project-select';
import { Grid, Records, Retry } from '../components/records';
import {
  BillingRow,
  currencySymbolFor,
  money,
  TabProps,
  useBillingApi,
  useLabels,
  useQuery
} from '../services';
import { allocationOwnerFields } from '../utils/allocation';

export default function Projects({ settings, period }: TabProps) {
  const { api, download } = useBillingApi();
  const { message } = App.useApp();
  const t = useLabels();
  const { currency, currency_symbol: currencySymbol, capabilities } = settings;
  const resolvedGlobalSymbol = currencySymbolFor(currency, currencySymbol);
  const manage = capabilities.can_manage_projects;
  const [version, setVersion] = useState(0);
  const [projectIds, setProjectIds] = useState<number[]>([]);
  // 增量维护已加载过的项目缓存，供分摊列表与编辑回显展示项目名称。
  const [projectCache, setProjectCache] = useState<Record<number, BillingRow>>(
    {}
  );

  const mergeProjects = (rows: BillingRow[]) => {
    setProjectCache((prev) => {
      let dirty = false;
      const next = { ...prev };
      rows.forEach((row) => {
        if (row?.id == null) return;
        const id = Number(row.id);
        const existing = next[id];
        if (
          !existing ||
          existing.name !== row.name ||
          existing.code !== row.code ||
          existing.owner_principal_id !== row.owner_principal_id
        ) {
          next[id] = row;
          dirty = true;
        }
      });
      return dirty ? next : prev;
    });
  };

  const payload = { ...period, project_ids: projectIds };
  const isGlobalAdmin =
    capabilities.is_platform_admin && capabilities.current_principal_id == null;
  const q = useQuery('chargeback', 'POST', payload);
  const changed = () => {
    q.reload();
    setVersion((v) => v + 1);
  };

  const renderProjectActions = manage
    ? (r: BillingRow, reload: () => void) =>
        r.status === 'active' ? (
          <Popconfirm
            title={t('confirm')}
            okText={t('confirmButton')}
            cancelText={t('cancel')}
            onConfirm={async () => {
              await api('projects/' + r.id, 'PUT', { status: 'archived' });
              message.success(t('saveSuccess'));
              reload();
            }}
          >
            <Button size="small">{t('archive')}</Button>
          </Popconfirm>
        ) : null
    : undefined;

  const chargebackCurrency = q.data?.currency ?? currency;
  const chargebackSymbol = currencySymbolFor(
    chargebackCurrency,
    q.data?.currency_symbol ?? resolvedGlobalSymbol
  );

  return (
    <Flex vertical gap="middle">
      <Typography.Title level={4}>{t('projects')}</Typography.Title>
      <Records
        path="projects"
        currency={currency}
        currencySymbol={resolvedGlobalSymbol}
        manage={manage}
        columns={[
          'code',
          'name',
          'cost_center',
          'owner_principal_id',
          'lead_user_name',
          'status'
        ]}
        fields={[
          { key: 'code', required: true, maxLength: 64 },
          { key: 'name', required: true, maxLength: 128 },
          { key: 'cost_center', maxLength: 128 },
          {
            key: 'owner_principal_id',
            type: 'number',
            min: 1,
            disabled: !isGlobalAdmin,
            // 所属组织创建后不可跨租户迁移。
            disableOnEdit: true
          },
          { key: 'lead_user_id', type: 'number', min: 1 },
          { key: 'lead_user_name', maxLength: 128 },
          { key: 'description' }
        ]}
        defaults={{
          owner_principal_id: capabilities.current_principal_id
        }}
        prepare={(values) => ({
          ...values,
          lead_user_id: values.lead_user_id || null,
          owner_principal_id: values.owner_principal_id ?? null
        })}
        onLoaded={mergeProjects}
        onChange={changed}
        renderActions={renderProjectActions}
      />
      <Typography.Title level={4}>{t('allocations')}</Typography.Title>
      <Records
        path="allocations"
        key={version}
        currency={currency}
        currencySymbol={resolvedGlobalSymbol}
        manage={manage}
        columns={[
          'name',
          'project_id',
          'scope_type',
          'scope_value',
          'allocation_percent',
          'priority',
          'enabled'
        ]}
        defaults={{ allocation_percent: '100', priority: 100, enabled: true }}
        prepareInitial={(row) => ({
          ...row,
          resource_type:
            row.scope_type === 'resource_type' ? row.scope_value : undefined
        })}
        fields={[
          { key: 'name', required: true, maxLength: 128 },
          {
            key: 'project_id',
            type: 'project',
            required: true,
            projectProps: {
              onProjectsLoaded: mergeProjects
            },
            fallbackOption: (v) => {
              if (v.project_id == null) return undefined;
              const id = Number(v.project_id);
              const cached = projectCache[id];
              return {
                value: id,
                label: cached
                  ? cached.code
                    ? `${cached.name} (${cached.code})`
                    : String(cached.name)
                  : `#${id}`
              };
            }
          },
          {
            key: 'scope_type',
            choices: [
              'organization',
              'user',
              'api_key',
              'model_route',
              'resource_type'
            ],
            required: true
          },
          {
            key: 'scope_value',
            required: true,
            maxLength: 255,
            hide: (v) => v.scope_type === 'resource_type'
          },
          {
            key: 'resource_type',
            choices: [
              'llm_token',
              'gpu_instance',
              'cpu_instance',
              'persistent_volume'
            ],
            required: true,
            hide: (v) => v.scope_type !== 'resource_type'
          },
          { key: 'scope_label', maxLength: 255 },
          {
            key: 'allocation_percent',
            type: 'decimal',
            min: '0.0001',
            max: '100',
            maxScale: 4,
            required: true
          },
          { key: 'priority', type: 'number' },
          { key: 'enabled', type: 'boolean' }
        ]}
        prepare={(
          { owner_principal_id: _owner, resource_type, ...values },
          context
        ) => ({
          ...values,
          scope_value:
            values.scope_type === 'resource_type'
              ? resource_type
              : values.scope_value,
          ...allocationOwnerFields(
            values.project_id,
            projectCache,
            context?.original
          )
        })}
        render={{
          project_id: (row) =>
            projectCache[Number(row.project_id)]?.name ?? row.project_id,
          scope_value: (row) =>
            row.scope_type === 'resource_type'
              ? t(row.scope_value)
              : row.scope_value
        }}
        onChange={q.reload}
      />
      <Typography.Title level={4}>{t('chargeback')}</Typography.Title>
      <Flex gap="middle" align="center" wrap>
        <ProjectSelect
          mode="multiple"
          style={{ minWidth: 220 }}
          placeholder={t('projectSearchPlaceholder')}
          value={projectIds}
          onChange={(ids) => setProjectIds((ids as number[]) ?? [])}
          onProjectsLoaded={mergeProjects}
        />
        <Button
          onClick={() =>
            download(
              'chargeback/export',
              'chargeback-' + period.start_date + '.csv',
              'POST',
              payload
            )
          }
        >
          {t('export')}
        </Button>
      </Flex>
      {q.error ? (
        <Retry reload={q.reload} />
      ) : !q.data ? (
        <Flex justify="center" style={{ paddingBlock: 32 }}>
          <Spin />
        </Flex>
      ) : (
        <>
          <Row gutter={[16, 16]}>
            {['total_cost', 'allocated_cost', 'unallocated_cost'].map((key) => (
              <Col key={key} xs={24} sm={8}>
                <CardWrapper>
                  <Typography.Text type="secondary">{t(key)}</Typography.Text>
                  <Typography.Title
                    level={3}
                    style={{
                      marginBlock: 'var(--ant-margin-xs)',
                      marginBottom: 0
                    }}
                  >
                    {money(
                      q.data?.[key + '_str'] ?? q.data?.[key],
                      chargebackCurrency,
                      chargebackSymbol
                    )}
                  </Typography.Title>
                </CardWrapper>
              </Col>
            ))}
          </Row>
          <CardWrapper>
            <PieChart
              height={240}
              total={Number(q.data.total_cost_str ?? q.data.total_cost ?? 0)}
              totalFormatter={() =>
                money(
                  q.data?.total_cost_str ?? q.data?.total_cost,
                  chargebackCurrency,
                  chargebackSymbol
                )
              }
              tooltipValueFormatter={(value) =>
                money(value, chargebackCurrency, chargebackSymbol)
              }
              emptyDescription={t('empty')}
              totalLabel={t('total_cost')}
              data={[
                ...(q.data.items ?? []).map((r: BillingRow) => ({
                  name: r.project_name,
                  value: Number(r.allocated_cost_str ?? r.allocated_cost ?? 0)
                })),
                {
                  name: t('unallocated_cost'),
                  value: Number(
                    q.data.unallocated_cost_str ?? q.data.unallocated_cost ?? 0
                  )
                }
              ].filter((item) => item.value > 0)}
            />
          </CardWrapper>
          <Grid
            rowKey="project_id"
            rows={q.data.items ?? []}
            currency={chargebackCurrency}
            currencySymbol={chargebackSymbol}
            columns={[
              'project_code',
              'project_name',
              'cost_center',
              'lead_user_name',
              'rule_count',
              'token_cost',
              'compute_cost',
              'storage_cost',
              'allocated_cost',
              'share_percent'
            ]}
          />
        </>
      )}
    </Flex>
  );
}
