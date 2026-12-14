/**
 * 企业计费模块的接口请求封装、会话租户上下文绑定与通用类型定义。
 *
 * 注意：`@umijs/max` 的 `request` 默认已挂载 `baseURL: '/v2'`，
 * 因此所有计费 API 路径必须以 `'/billing/...'` 发起，禁止重复拼接 `'/v2/billing/...'`；
 * 同时通过 `BillingSessionContext` 将当前会话选定的 `organizationId` 显式写入全部请求头。
 */
import { getTenantHeaders } from '@/request.extensions';
import { request, useIntl } from '@umijs/max';
import { App } from 'antd';
import { createContext, useContext, useEffect, useRef, useState } from 'react';
import {
  buildBillingRequestHeaders,
  resolveErrorKey,
  validateDownloadResponse
} from './utils/download';

export {
  compareDecimals,
  currencySymbolFor,
  decimalScale,
  formatDecimalInput,
  money
} from './utils/currency';
export {
  clearSessionIdempotencyKey,
  getOrCreateSessionIdempotencyKey,
  resolveDraftIdempotencyKey,
  type DraftIdempotency
} from './utils/download';
export {
  formatBoundaryForDisplay,
  formatBoundaryForSubmit,
  formatRollupTimezoneLabel,
  formatUtcOffset,
  parseBoundaryForPicker
} from './utils/time';

/** 通用计费行数据结构 */
export type BillingRow = Record<string, any>;

/** 全局计费配置与当前会话能力矩阵 */
export interface Settings extends BillingRow {
  currency: 'CNY' | 'USD';
  currency_symbol: string;
  token_unit_size?: number;
  rollup_timezone?: string;
  rollup_utc_offset_minutes?: number;
  capabilities: {
    is_platform_admin: boolean;
    is_org_owner: boolean;
    current_principal_id: number | null;
    current_is_personal_scope: boolean;
    can_view_all: boolean;
    can_manage_pricing: boolean;
    can_generate_invoices: boolean;
    can_manage_projects: boolean;
    can_manage_budgets: boolean;
    can_manage_settings: boolean;
  };
}

/** 计费查询账期与统计范围参数 */
export interface Period {
  start_date: string;
  end_date: string;
  scope: 'all' | 'self';
}

/** 计费各业务页签统一接收的属性 */
export interface TabProps {
  settings: Settings;
  period: Period;
  refreshSettings: () => void;
}

/** 会话级请求控制、组织上下文与账单幂等键缓存 */
export interface BillingSessionValue {
  controllers: Set<AbortController>;
  organizationId: number | null;
  invoiceIdempotencyKeys: Map<string, string>;
}

/**
 * 返回绑定 `billing.` 前缀的国际化文案读取函数。
 */
export function useLabels() {
  const intl = useIntl();
  return (key: string, values?: Record<string, string | number>) =>
    intl.formatMessage({ id: 'billing.' + key }, values);
}

/** 租户会话级上下文：同时持有当前组织 ID 与请求控制器集合，切换组织或用户时统一中止在途请求防止串租户 */
export const BillingSessionContext = createContext<BillingSessionValue | null>(
  null
);

type RequestError = {
  response?: { status?: number; data?: unknown };
};

/**
 * 提供受 `BillingSessionContext` 统一生命周期管控的计费接口调用与安全文件下载能力。
 */
export function useBillingApi() {
  const session = useContext(BillingSessionContext);
  const controllers = session?.controllers;
  const organizationId = session?.organizationId ?? null;
  const { message } = App.useApp();
  const t = useLabels();

  async function send<T>(
    path: string,
    options: BillingRow,
    signal?: AbortSignal
  ) {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal?.aborted) abort();
    signal?.addEventListener('abort', abort, { once: true });
    controllers?.add(controller);
    try {
      // 合并基础租户头与当前会话选定的 X-Organization-Id，保证纯仓构建下组织上下文也 100% 对齐。
      const headers = buildBillingRequestHeaders(
        options.method,
        organizationId,
        getTenantHeaders,
        options.headers
      );
      // baseURL 已默认指向 /v2，此处严格拼接 /billing/ 前缀。
      const result = await request<T>('/billing/' + path, {
        ...options,
        headers,
        skipErrorHandler: true,
        signal: controller.signal
      });
      controller.signal.throwIfAborted();
      return result;
    } catch (error) {
      controller.signal.throwIfAborted();
      throw error;
    } finally {
      controllers?.delete(controller);
      signal?.removeEventListener('abort', abort);
    }
  }

  /**
   * 发起 JSON 计费 API 请求；未传外部 signal 时自动弹出国际化错误提示。
   */
  async function api<T = BillingRow>(
    path: string,
    method = 'GET',
    payload?: BillingRow,
    signal?: AbortSignal,
    options?: { errorKeys?: Partial<Record<number, string>> }
  ) {
    try {
      return await send<T>(
        path,
        {
          method,
          ...(method === 'GET' ? { params: payload } : { data: payload })
        },
        signal
      );
    } catch (error) {
      if (!signal && (error as Error).name !== 'AbortError') {
        const status = (error as RequestError).response?.status;
        const key =
          (status != null && options?.errorKeys?.[status]) ||
          resolveErrorKey(status);
        message.error(t(key));
      }
      throw error;
    }
  }

  /**
   * 发起文件导出请求：保存前先校验 HTTP 状态码与 Content-Type，防止把错误 JSON 存成报表文件。
   */
  async function download(
    path: string,
    filename: string,
    method = 'GET',
    payload?: BillingRow
  ) {
    type DownloadResponse = {
      data: unknown;
      status: number;
      headers: Record<string, any>;
    };
    const controller = new AbortController();
    controllers?.add(controller);
    try {
      const response = await send<DownloadResponse>(
        path,
        {
          method,
          responseType: 'blob',
          getResponse: true,
          validateStatus: () => true,
          ...(method === 'GET' ? { params: payload } : { data: payload })
        },
        controller.signal
      );
      const expected = filename.endsWith('.html') ? 'text/html' : 'text/csv';
      const validation = await validateDownloadResponse(response, expected);
      controller.signal.throwIfAborted();
      if (!validation.ok) {
        message.error(t(validation.errorKey));
        return;
      }
      const url = URL.createObjectURL(validation.blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      // 挂载到 body 后再触发点击与移除，兼容 Safari / Firefox 的下载行为。
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (error) {
      if (
        !controller.signal.aborted &&
        (error as Error).name !== 'AbortError'
      ) {
        message.error(t('exportError'));
      }
    } finally {
      controllers?.delete(controller);
    }
  }

  return { api, download };
}

/**
 * 声明式查询 Hook，参数变化或组件卸载时自动中止上一次请求。
 */
export function useQuery<T = BillingRow>(
  path: string,
  method = 'GET',
  payload?: BillingRow,
  enabled = true,
  onSuccess?: (data: T) => void
) {
  const { api } = useBillingApi();
  const [version, setVersion] = useState(0);
  const onSuccessRef = useRef(onSuccess);
  onSuccessRef.current = onSuccess;
  const key = JSON.stringify([path, method, payload, version, enabled]);
  const [result, setResult] = useState<{
    key: string;
    data?: T;
    error?: boolean;
  }>();
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    api<T>(path, method, payload, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setResult({ key, data });
          onSuccessRef.current?.(data);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setResult({ key, error: true });
      });
    return () => controller.abort();
  }, [key]);
  return {
    data: enabled && result?.key === key ? result.data : undefined,
    loading: enabled && result?.key !== key,
    error: enabled && result?.key === key && result.error,
    reload: () => setVersion((v) => v + 1)
  };
}

/** 计费支持的资源类别枚举（顺序与堆叠柱状图/饼图保持一致） */
export const categories = [
  'llm_token',
  'gpu_instance',
  'cpu_instance',
  'persistent_volume'
];
