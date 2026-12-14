/**
 * 企业级计费控制台主入口页面。
 *
 * 通过监听 `currentOrganizationIdAtom` 与 `userAtom` 构造会话隔离键（`tenantKey`）：
 * 当组织上下文或当前登录主体发生切换时，立即卸载旧会话组件并中止所有在途请求，
 * 清空旧租户数据与权限能力缓存后再携新组织头重新拉取 `/billing/settings`，防止跨租户数据残留。
 */
import { currentOrganizationIdAtom, userAtom } from '@/atoms/user';
import { DatePicker, Flex, Select, Spin, Tabs, Tag, theme } from 'antd';
import dayjs, { Dayjs } from 'dayjs';
import { useAtomValue } from 'jotai';
import { useLayoutEffect, useState } from 'react';
import PageBox from '../_components/page-box';
import Budgets from './budgets-tab';
import { Retry } from './components/records';
import Invoices from './invoices-tab';
import Overview from './overview-tab';
import Pricing from './pricing-tab';
import Projects from './projects-tab';
import {
  BillingSessionContext,
  currencySymbolFor,
  Period,
  Settings,
  useLabels,
  useQuery
} from './services';

export default function Billing() {
  const organizationId = useAtomValue(currentOrganizationIdAtom);
  const user = useAtomValue(userAtom);
  const normalizedOrgId = organizationId ?? null;
  // 租户或用户变化时更换 key，强制重建整个计费会话树并丢弃旧租户状态。
  const tenantKey = JSON.stringify([normalizedOrgId, user ?? null]);

  return <BillingSession key={tenantKey} organizationId={normalizedOrgId} />;
}

/**
 * 单个租户会话容器：绑定当前会话组织 ID、独立 AbortController 注册表与会话级账单幂等键表，
 * 并在卸载或切换租户时统一中止在途请求与清空未确认幂等键缓存。
 */
function BillingSession({ organizationId }: { organizationId: number | null }) {
  const [session] = useState(() => ({
    controllers: new Set<AbortController>(),
    organizationId,
    invoiceIdempotencyKeys: new Map<string, string>()
  }));
  useLayoutEffect(
    () => () => {
      session.controllers.forEach((controller) => controller.abort());
      session.controllers.clear();
      session.invoiceIdempotencyKeys.clear();
    },
    [session]
  );
  return (
    <BillingSessionContext.Provider value={session}>
      <BillingPage />
    </BillingSessionContext.Provider>
  );
}

/**
 * 计费控制台顶栏与 5 大功能页签宿主组件。
 */
function BillingPage() {
  const q = useQuery<Settings>('settings');
  const t = useLabels();
  const { token } = theme.useToken();
  const [scope, setScope] = useState<Period['scope']>('all');
  const [dates, setDates] = useState<[Dayjs, Dayjs]>([
    dayjs().startOf('month'),
    dayjs()
  ]);
  const [activeTab, setActiveTab] = useState('overview');
  const [preset, setPreset] = useState('month');

  if (q.error) {
    return (
      <PageBox>
        <Retry reload={q.reload} />
      </PageBox>
    );
  }
  if (!q.data) {
    return (
      <PageBox>
        <Flex justify="center" style={{ paddingBlock: token.paddingXL }}>
          <Spin />
        </Flex>
      </PageBox>
    );
  }

  const settings = q.data;
  const period: Period = {
    start_date: dates[0].format('YYYY-MM-DD'),
    end_date: dates[1].format('YYYY-MM-DD'),
    // 严格依据后端下发的 capabilities.can_view_all 决定是否允许全局/全组织视角。
    scope: settings.capabilities.can_view_all ? scope : 'self'
  };
  const props = { settings, period, refreshSettings: q.reload };

  return (
    <PageBox>
      <Flex vertical gap={token.margin}>
        <Flex wrap gap={token.marginSM} align="center">
          <Select
            aria-label={t('period')}
            value={preset}
            options={['last7', 'month', 'lastMonth', 'last30', 'custom'].map(
              (value) => ({ value, label: t(value) })
            )}
            onChange={(v) => {
              setPreset(v);
              const now = dayjs();
              const last = now.subtract(1, 'month');
              if (v === 'lastMonth')
                setDates([last.startOf('month'), last.endOf('month')]);
              else if (v !== 'custom')
                setDates([
                  v === 'month'
                    ? now.startOf('month')
                    : now.subtract(v === 'last7' ? 6 : 29, 'day'),
                  now
                ]);
            }}
          />
          <DatePicker.RangePicker
            value={dates}
            allowClear={false}
            placeholder={[t('period_start'), t('period_end')]}
            onChange={(v) => {
              if (v?.[0] && v[1]) {
                setDates([v[0], v[1]]);
                setPreset('custom');
              }
            }}
          />
          <Select
            aria-label={t('scope')}
            value={period.scope}
            disabled={!settings.capabilities.can_view_all}
            options={(settings.capabilities.can_view_all
              ? ['all', 'self']
              : ['self']
            ).map((value) => ({ value, label: t(value) }))}
            onChange={setScope}
          />
          <Tag>
            {t('currency')} · {t(settings.currency)} (
            {currencySymbolFor(settings.currency, settings.currency_symbol)})
          </Tag>
        </Flex>
        <Tabs
          destroyOnHidden
          activeKey={activeTab}
          onChange={setActiveTab}
          items={Object.entries({
            overview: Overview,
            invoices: Invoices,
            budgets: Budgets,
            projects: Projects,
            pricing: Pricing
          }).map(([key, Component]) => ({
            key,
            label: t(key),
            children: (
              <Component
                key={key === 'overview' ? JSON.stringify(period) : key}
                {...props}
              />
            )
          }))}
        />
      </Flex>
    </PageBox>
  );
}
