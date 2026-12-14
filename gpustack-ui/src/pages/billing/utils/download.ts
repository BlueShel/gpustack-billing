/**
 * 计费请求头租户绑定、错误状态映射、幂等键管理与 Blob 下载校验工具。
 *
 * 严格校验下载响应的 HTTP 状态码与 `Content-Type`，防止接口返回 JSON 错误体时
 * 被误存为 `.csv` 或 `.html` 文件；同时确保所有计费请求显式携带当前会话选中的组织头。
 */

export type DownloadValidationResult =
  | { ok: true; blob: Blob }
  | { ok: false; errorKey: string };

/** 账单生成草稿幂等键状态 */
export type DraftIdempotency = {
  fingerprint: string;
  key: string;
};

/**
 * 合并租户请求头与会话选中的组织上下文：
 * - 先读取 `tenantHeadersProvider(method)`（如 `getTenantHeaders`）并叠加 `extraHeaders`
 * - 当 `organizationId != null` 时强制注入 `'X-Organization-Id': String(organizationId)`，并清除同名不同大小写旧键
 * - 当 `organizationId == null` 时不主动写入 `X-Organization-Id`，保留基础租户头与扩展头
 */
export function buildBillingRequestHeaders(
  method: string | undefined,
  organizationId: number | null | undefined,
  tenantHeadersProvider: (method?: string) => Record<string, string>,
  extraHeaders?: Record<string, any>
): Record<string, any> {
  const merged: Record<string, any> = {
    ...tenantHeadersProvider(method),
    ...extraHeaders
  };
  if (organizationId != null) {
    Object.keys(merged).forEach((key) => {
      if (key.toLowerCase() === 'x-organization-id') {
        delete merged[key];
      }
    });
    merged['X-Organization-Id'] = String(organizationId);
  }
  return merged;
}

function defaultIdempotencyKey(): string {
  if (
    typeof crypto !== 'undefined' &&
    typeof crypto.randomUUID === 'function'
  ) {
    return crypto.randomUUID();
  }
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) =>
    n.toString(16).padStart(8, '0')
  ).join('');
}

/**
 * 根据请求参数指纹解析账单生成幂等键：
 * 参数指纹与当前草稿一致时复用原幂等键；仅在首次生成或参数发生变更时签发新键。
 */
export function resolveDraftIdempotencyKey(
  current: DraftIdempotency | null,
  nextFingerprint: string,
  keyFactory: () => string = defaultIdempotencyKey
): DraftIdempotency {
  if (current && current.fingerprint === nextFingerprint) {
    return current;
  }
  return {
    fingerprint: nextFingerprint,
    key: keyFactory()
  };
}

/**
 * 从会话级 Map 中按参数指纹获取或生成未确认账单的幂等键；
 * 支持多草稿并存及跨页签切换后按相同参数指纹精准复用原幂等键。
 */
export function getOrCreateSessionIdempotencyKey(
  store: Map<string, string>,
  fingerprint: string,
  keyFactory: () => string = defaultIdempotencyKey
): string {
  const existing = store.get(fingerprint);
  if (existing) {
    return existing;
  }
  const next = keyFactory();
  store.set(fingerprint, next);
  return next;
}

/**
 * 账单生成确认成功后，从会话级 Map 中删除该指纹对应的幂等键。
 */
export function clearSessionIdempotencyKey(
  store: Map<string, string>,
  fingerprint: string
): void {
  store.delete(fingerprint);
}

/**
 * 将 HTTP 状态码映射为 `billing.*` 国际化错误键名。
 */
export function resolveErrorKey(status?: number): string {
  if (status === 403) return 'forbidden';
  if (status === 409) return 'conflictError';
  if (status === 400 || status === 422) return 'invalidRequest';
  return 'actionError';
}

/**
 * 从响应头对象（兼容 AxiosHeaders `.get()` 与普通键值对对象）中读取规范化后的 MIME 类型。
 */
function readContentType(
  headers?: { get?: (name: string) => unknown } & Record<string, any>
): string {
  const raw =
    headers?.get?.('content-type') ??
    headers?.['content-type'] ??
    headers?.['Content-Type'];
  return typeof raw === 'string' ? raw.split(';')[0].trim().toLowerCase() : '';
}

/**
 * 校验导出接口的响应是否确实为预期的文件 Blob。
 * 当状态码非 2xx、非 Blob 或 `Content-Type` 不匹配时解析错误体并返回国际化错误键。
 */
export async function validateDownloadResponse(
  response: {
    data: unknown;
    status: number;
    headers?: { get?: (name: string) => unknown } & Record<string, any>;
  },
  expectedMime: 'text/csv' | 'text/html'
): Promise<DownloadValidationResult> {
  const contentType = readContentType(response.headers);
  if (
    response.status >= 200 &&
    response.status < 300 &&
    response.data instanceof Blob &&
    contentType === expectedMime
  ) {
    return { ok: true, blob: response.data };
  }

  let errorKey = response.status === 422 ? 'exportRange' : 'exportError';
  if (
    response.data instanceof Blob &&
    (contentType === 'application/json' || contentType.endsWith('+json'))
  ) {
    const problem = await response.data
      .text()
      .then((text) => JSON.parse(text))
      .catch(() => null);
    // 状态码为 200 却返回 JSON 错误体时保持 exportError，避免误报成功或动作失败。
    if (
      (problem?.detail || problem?.message || problem?.error) &&
      response.status !== 422 &&
      response.status >= 400
    ) {
      errorKey = resolveErrorKey(response.status);
    }
  }
  return { ok: false, errorKey };
}
