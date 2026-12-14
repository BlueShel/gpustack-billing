/**
 * Tab 3：预算与告警页签。
 *
 * 支持查看和配置多级预算上限（高精度十进制输入与按行币种展示）、超限硬拦截开关（`hard_limit_enabled`）、
 * Webhook 地址、服务端搜索项目选择器、手动立即评估预算以及告警历史筛选与确认。
 */
import {
  App,
  Button,
  Checkbox,
  Flex,
  Progress,
  Tag,
  theme,
  Typography
} from 'antd';
import { useRef, useState } from 'react';
import { Field, Records } from '../components/records';
import {
  BillingRow,
  currencySymbolFor,
  TabProps,
  useBillingApi,
  useLabels
} from '../services';

export default function Budgets({ settings }: TabProps) {
  const { api } = useBillingApi();
  const { message } = App.useApp();
  const { token } = theme.useToken();
  const t = useLabels();
  const [revision, setRevision] = useState(0);
  const [only, setOnly] = useState(false);
  const [evaluating, setEvaluating] = useState(false);
  const projectMapRef = useRef<Record<number, BillingRow>>({});

  const cap = settings.capabilities;
  const manage = cap.can_manage_budgets;
  const isGlobalAdmin =
    cap.is_platform_admin && cap.current_principal_id == null;

  const fields: Field[] = [
    { key: 'name', required: true, maxLength: 128 },
    {
      key: 'scope_type',
      required: true,
      choices: [
        ...(isGlobalAdmin ? ['platform'] : []),
        'organization',
        'user',
        'project',
        'api_key'
      ]
    },
    {
      key: 'project_id',
      type: 'project',
      required: true,
      hide: (v) => v.scope_type !== 'project',
      projectProps: {
        requireOrgOwner: true,
        onProjectsLoaded: (rows) => {
          rows.forEach((row) => {
            if (row?.id != null) {
              projectMapRef.current[Number(row.id)] = row;
            }
          });
        },
        onProjectSelect: (project) => {
          if (project?.id != null) {
            projectMapRef.current[Number(project.id)] = project;
          }
        }
      },
      fallbackOption: (v) => {
        if (v.project_id == null) return undefined;
        const id = Number(v.project_id);
        const cached = projectMapRef.current[id];
        const label = cached
          ? cached.code
            ? `${cached.name} (${cached.code})`
            : String(cached.name)
          : v.scope_label || `#${id}`;
        return { value: id, label };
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
      key: 'owner_principal_id',
      type: 'number',
      min: 1,
      disableOnEdit: true,
      // api_key 可由后端从密钥本身自动推断归属组织，user 目标需全局管理员显式指定所属组织。
      required: (v) => isGlobalAdmin && v.scope_type === 'user',
      hide: (v) =>
        !isGlobalAdmin ||
        ['platform', 'organization', 'project'].includes(v.scope_type)
    },
    {
      key: 'scope_label',
      maxLength: 255,
      hide: (v) => v.scope_type === 'platform'
    },
    { key: 'currency', choices: ['CNY', 'USD'], required: true },
    {
      key: 'period_type',
      required: true,
      choices: ['monthly', 'weekly', 'daily', 'total']
    },
    {
      key: 'limit_amount',
      type: 'decimal',
      required: true,
      min: '0.00000001',
      maxScale: 8
    },
    { key: 'alert_thresholds', type: 'tags', required: true },
    { key: 'hard_limit_enabled', type: 'boolean', hint: 'hardLimitHelp' },
    { key: 'webhook_url', type: 'url', maxLength: 512, hint: 'webhookHelp' },
    { key: 'enabled', type: 'boolean' }
  ];

  const renderAlertActions = manage
    ? (r: BillingRow, reload: () => void) =>
        r.status === 'triggered' ? (
          <Button
            size="small"
            onClick={async () => {
              await api('alerts/' + r.id + '/acknowledge', 'POST');
              message.success(t('acknowledged'));
              reload();
            }}
          >
            {t('acknowledge')}
          </Button>
        ) : null
    : undefined;

  return (
    <Flex vertical gap="middle">
      {manage && (
        <div>
          <Button
            loading={evaluating}
            onClick={async () => {
              setEvaluating(true);
              try {
                const res = await api('budgets/evaluate', 'POST');
                message.success(
                  t('evaluateResult', {
                    count: res.new_alerts ?? res.triggered ?? 0
                  })
                );
                setRevision((n) => n + 1);
              } finally {
                setEvaluating(false);
              }
            }}
          >
            {t('evaluate')}
          </Button>
        </div>
      )}
      <Records
        key={revision}
        path="budgets"
        columns={[
          'name',
          'scope_type',
          'scope_label',
          'period_type',
          'current_spend',
          'limit_amount',
          'remaining_amount',
          'usage_percent',
          'hard_limit_enabled',
          'status',
          'enabled'
        ]}
        currency={settings.currency}
        currencySymbol={currencySymbolFor(
          settings.currency,
          settings.currency_symbol
        )}
        fields={fields}
        defaults={{
          scope_type: isGlobalAdmin ? 'platform' : 'organization',
          currency: settings.currency,
          scope_id: isGlobalAdmin ? undefined : cap.current_principal_id,
          period_type: 'monthly',
          hard_limit_enabled: false,
          enabled: true,
          alert_thresholds: ['50', '80', '100']
        }}
        manage={manage}
        prepareInitial={(row) => ({
          ...row,
          project_id: row.scope_type === 'project' ? row.scope_id : undefined,
          alert_thresholds: (row.alert_thresholds ?? [50, 80, 100]).map(String)
        })}
        prepare={({ project_id, ...v }) => {
          const selectedProject =
            v.scope_type === 'project'
              ? projectMapRef.current[Number(project_id)]
              : undefined;
          const scopeId =
            v.scope_type === 'platform'
              ? null
              : v.scope_type === 'project'
                ? project_id
                : v.scope_type === 'organization' && !isGlobalAdmin
                  ? cap.current_principal_id
                  : v.scope_id;
          const ownerPrincipalId =
            v.scope_type === 'platform'
              ? null
              : !isGlobalAdmin
                ? cap.current_principal_id
                : v.scope_type === 'organization'
                  ? scopeId
                  : v.scope_type === 'project'
                    ? (selectedProject?.owner_principal_id ??
                      v.owner_principal_id ??
                      null)
                    : (v.owner_principal_id ?? null);
          return {
            ...v,
            webhook_url: v.webhook_url || null,
            scope_id: scopeId,
            scope_label:
              v.scope_label ||
              (v.scope_type === 'project'
                ? selectedProject?.name
                : undefined) ||
              null,
            owner_principal_id: ownerPrincipalId,
            alert_thresholds: [
              ...new Set<number>(v.alert_thresholds.map(Number))
            ].sort((a, b) => a - b)
          };
        }}
        render={{
          scope_label: (r) =>
            r.scope_type === 'platform'
              ? t('platform')
              : r.scope_label || (r.scope_id != null ? '#' + r.scope_id : '—'),
          hard_limit_enabled: (r) => (
            <Tag color={r.hard_limit_enabled ? 'error' : undefined}>
              {t(r.hard_limit_enabled ? 'hard_limit_enabled' : 'alertsOnly')}
            </Tag>
          ),
          usage_percent: (r) => (
            <Progress
              percent={Math.min(100, Number(r.usage_percent ?? 0))}
              strokeColor={
                r.status === 'warning' ? token.colorWarning : undefined
              }
              format={() =>
                Number(r.usage_percent ?? 0).toLocaleString(undefined, {
                  maximumFractionDigits: 2
                }) + '%'
              }
              status={r.status === 'exceeded' ? 'exception' : 'normal'}
            />
          )
        }}
      />
      <Typography.Title level={4}>{t('alerts')}</Typography.Title>
      <Checkbox checked={only} onChange={(e) => setOnly(e.target.checked)}>
        {t('unacknowledged')}
      </Checkbox>
      <Records
        key={revision + '-' + only}
        path="alerts"
        params={only ? { status: 'triggered' } : {}}
        currency={settings.currency}
        currencySymbol={currencySymbolFor(
          settings.currency,
          settings.currency_symbol
        )}
        columns={[
          'budget_name',
          'period_key',
          'threshold_percent',
          'current_spend',
          'limit_amount',
          'status',
          'webhook_status',
          ...(manage ? ['webhook_error'] : []),
          'created_at'
        ]}
        renderActions={renderAlertActions}
      />
    </Flex>
  );
}
