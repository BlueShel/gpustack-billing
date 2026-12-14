/**
 * 计费控制台通用表格、高精度十进制/粒度感知表单、重试提示与 CRUD 列表容器组件。
 *
 * 统一复用 `@gpustack/core-ui` 的 `SealTable`、Ant Design 表单与语义标签，
 * 所有标签均通过 `useLabels()` 走国际化词典，并支持 8 位十进制字符串双向保真。
 */
import { Table as SealTable } from '@gpustack/core-ui';
import {
  Alert,
  App,
  Button,
  DatePicker,
  Empty,
  Flex,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Switch,
  Tag
} from 'antd';
import dayjs, { Dayjs } from 'dayjs';
import utc from 'dayjs/plugin/utc';
import React, { useState } from 'react';
import {
  BillingRow,
  compareDecimals,
  currencySymbolFor,
  decimalScale,
  formatDecimalInput,
  money,
  useBillingApi,
  useLabels,
  useQuery
} from '../services';
import { ProjectSelect, ProjectSelectProps } from './project-select';

dayjs.extend(utc);

/** 非零分秒数组，用于算力/存储定价小时粒度选择器禁选非整点 */
const NON_ZERO_SIXTY = Array.from({ length: 59 }, (_, idx) => idx + 1);

/** 表单字段提示文案配置（支持带插值变量的国际化键） */
export type FieldHint =
  | string
  | { key: string; values?: Record<string, string | number> };

/** 表单校验与提交时的上下文（包含原始后端行及转换后的初始表单值） */
export type FormContext = {
  original?: BillingRow;
  initial?: BillingRow;
};

/** 动态表单字段配置 */
export type Field = {
  key: string;
  type?:
    | 'number'
    | 'decimal'
    | 'boolean'
    | 'tags'
    | 'range'
    | 'url'
    | 'datetime'
    | 'project';
  choices?: string[];
  required?: boolean | ((v: BillingRow) => boolean);
  min?: number | string;
  max?: number | string;
  maxScale?: number;
  hint?: FieldHint | ((v: BillingRow) => FieldHint | undefined);
  placeholder?: string;
  options?: { label: string; value: string | number }[];
  hide?: (v: BillingRow) => boolean;
  disabled?: boolean;
  disableOnEdit?: boolean;
  maxLength?: number;
  granularity?: (v: BillingRow) => 'day' | 'hour' | 'second';
  projectProps?: Pick<
    ProjectSelectProps,
    'requireOrgOwner' | 'onProjectsLoaded' | 'onProjectSelect'
  >;
  fallbackOption?: (
    v: BillingRow
  ) => { value: number; label: string } | undefined;
};

/**
 * 编辑回填时从 `*_str` 优先提取精确十进制字符串写入表单字段，避免 float 截断 `0.00000001`。
 */
export function hydrateDecimalFields(
  row: BillingRow,
  fields: Field[]
): BillingRow {
  const next: BillingRow = { ...row };
  for (const f of fields) {
    if (f.type !== 'decimal') continue;
    const raw = row[f.key + '_str'] ?? row[f.key];
    const formatted = formatDecimalInput(raw);
    if (formatted !== undefined) {
      next[f.key] = formatted;
    }
  }
  return next;
}

/**
 * 提交前规范化表单中的十进制字符串；若编辑场景下数值与原 `*_str` 等值则直接保留高精度字符串。
 */
export function normalizeDecimalFields(
  values: BillingRow,
  fields: Field[],
  original?: BillingRow
): BillingRow {
  const next: BillingRow = { ...values };
  for (const f of fields) {
    if (f.type !== 'decimal' || !(f.key in next)) continue;
    const currentVal = next[f.key];
    if (currentVal === undefined) continue;
    if (currentVal === null || String(currentVal).trim() === '') {
      next[f.key] = null;
      continue;
    }
    const currFormatted = formatDecimalInput(currentVal);
    if (currFormatted == null) continue;

    const origStr = original?.[f.key + '_str'];
    const origFormatted =
      origStr != null ? formatDecimalInput(origStr) : undefined;
    if (
      origFormatted !== undefined &&
      compareDecimals(currFormatted, origFormatted) === 0
    ) {
      next[f.key] = origFormatted;
    } else {
      next[f.key] = currFormatted;
    }
  }
  return next;
}

/**
 * 支持按日 / 按整点 / 按秒三种桶边界对齐的日期时间选择器（日/小时模式产出 UTC 墙钟 Dayjs）。
 */
function GranularDatePicker({
  mode,
  value,
  onChange,
  disabled,
  placeholder
}: {
  mode: 'day' | 'hour' | 'second';
  value?: Dayjs | null;
  onChange?: (val: Dayjs | null) => void;
  disabled?: boolean;
  placeholder?: string;
}) {
  if (mode === 'day') {
    return (
      <DatePicker
        key="day"
        style={{ width: '100%' }}
        format="YYYY-MM-DD"
        value={value}
        disabled={disabled}
        placeholder={placeholder}
        onChange={(d) =>
          onChange?.(
            d
              ? dayjs.utc(Date.UTC(d.year(), d.month(), d.date(), 0, 0, 0, 0))
              : null
          )
        }
      />
    );
  }
  if (mode === 'hour') {
    return (
      <DatePicker
        key="hour"
        style={{ width: '100%' }}
        showTime={{ format: 'HH:00' }}
        format="YYYY-MM-DD HH:00"
        disabledTime={() => ({
          disabledMinutes: () => NON_ZERO_SIXTY,
          disabledSeconds: () => NON_ZERO_SIXTY
        })}
        value={value}
        disabled={disabled}
        placeholder={placeholder}
        onChange={(d) =>
          onChange?.(
            d
              ? dayjs.utc(
                  Date.UTC(d.year(), d.month(), d.date(), d.hour(), 0, 0, 0)
                )
              : null
          )
        }
      />
    );
  }
  return (
    <DatePicker
      key="second"
      style={{ width: '100%' }}
      showTime
      value={value}
      disabled={disabled}
      placeholder={placeholder}
      onChange={(d) => onChange?.(d)}
    />
  );
}

/**
 * 根据字段描述列表渲染联动的 Ant Design 表单项。
 */
export function Fields({
  fields,
  isEdit
}: {
  fields: Field[];
  isEdit?: boolean;
}) {
  const t = useLabels();
  const values = Form.useWatch([], { preserve: true }) || {};
  return (
    <>
      {fields
        .filter((f) => !f.hide?.(values))
        .map((f) => {
          const disabled = f.disabled || Boolean(isEdit && f.disableOnEdit);
          const isRequired =
            typeof f.required === 'function'
              ? f.required(values)
              : Boolean(f.required);
          const resolvedHint =
            typeof f.hint === 'function' ? f.hint(values) : f.hint;
          const extra =
            typeof resolvedHint === 'string'
              ? t(resolvedHint)
              : resolvedHint
                ? t(resolvedHint.key, resolvedHint.values)
                : undefined;
          const placeholder = f.placeholder ? t(f.placeholder) : undefined;
          const fallbackOpt = f.fallbackOption?.(values);
          return (
            <Form.Item
              preserve={false}
              key={f.key}
              name={f.key}
              label={t(f.key)}
              extra={extra}
              valuePropName={f.type === 'boolean' ? 'checked' : 'value'}
              rules={[
                { required: isRequired, message: t('required') },
                ...(f.type === 'number'
                  ? [
                      {
                        type: 'number' as const,
                        min: f.min != null ? Number(f.min) : undefined,
                        max: f.max != null ? Number(f.max) : undefined,
                        message: t('invalidNumber')
                      }
                    ]
                  : []),
                ...(f.type === 'decimal'
                  ? [
                      {
                        validator: (
                          _: unknown,
                          v: string | number | null | undefined
                        ) => {
                          if (v == null || String(v).trim() === '') {
                            return Promise.resolve();
                          }
                          const normalized = formatDecimalInput(v);
                          if (normalized == null) {
                            return Promise.reject(
                              new Error(t('invalidNumber'))
                            );
                          }
                          if (
                            f.min != null &&
                            compareDecimals(normalized, f.min) < 0
                          ) {
                            return Promise.reject(
                              new Error(t('invalidNumber'))
                            );
                          }
                          if (
                            f.max != null &&
                            compareDecimals(normalized, f.max) > 0
                          ) {
                            return Promise.reject(
                              new Error(t('invalidNumber'))
                            );
                          }
                          if (
                            f.maxScale != null &&
                            decimalScale(normalized) > f.maxScale
                          ) {
                            return Promise.reject(
                              new Error(t('invalidNumber'))
                            );
                          }
                          return Promise.resolve();
                        }
                      }
                    ]
                  : []),
                ...(f.type === 'url'
                  ? [{ type: 'url' as const, message: t('invalidUrl') }]
                  : []),
                ...(f.type === 'tags'
                  ? [
                      {
                        validator: (_: unknown, v: (string | number)[]) =>
                          v?.length &&
                          v.every(
                            (n) =>
                              String(n).trim() !== '' &&
                              Number.isInteger(Number(n)) &&
                              Number(n) >= 1 &&
                              Number(n) <= 1000
                          )
                            ? Promise.resolve()
                            : Promise.reject(new Error(t('alert_thresholds')))
                      }
                    ]
                  : [])
              ]}
            >
              {f.type === 'project' ? (
                <ProjectSelect
                  allowClear={!isRequired}
                  disabled={disabled}
                  placeholder={placeholder ?? t('projectSearchPlaceholder')}
                  fallbackOptions={fallbackOpt ? [fallbackOpt] : undefined}
                  {...f.projectProps}
                />
              ) : f.choices || f.options ? (
                <Select
                  allowClear={!isRequired}
                  disabled={disabled}
                  placeholder={placeholder}
                  options={
                    f.options ??
                    f.choices?.map((value) => ({ value, label: t(value) }))
                  }
                />
              ) : f.type === 'decimal' ? (
                <InputNumber<string>
                  stringMode
                  style={{ width: '100%' }}
                  min={f.min != null ? String(f.min) : undefined}
                  max={f.max != null ? String(f.max) : undefined}
                  disabled={disabled}
                  placeholder={placeholder}
                />
              ) : f.type === 'number' ? (
                <InputNumber
                  style={{ width: '100%' }}
                  min={f.min != null ? Number(f.min) : undefined}
                  max={f.max != null ? Number(f.max) : undefined}
                  disabled={disabled}
                  placeholder={placeholder}
                />
              ) : f.type === 'boolean' ? (
                <Switch disabled={disabled} />
              ) : f.type === 'tags' ? (
                <Select
                  mode="tags"
                  tokenSeparators={[',']}
                  disabled={disabled}
                  placeholder={placeholder}
                />
              ) : f.type === 'range' ? (
                <DatePicker.RangePicker
                  allowClear={false}
                  disabled={disabled}
                  placeholder={[t('period_start'), t('period_end')]}
                />
              ) : f.type === 'datetime' ? (
                <GranularDatePicker
                  mode={f.granularity?.(values) ?? 'second'}
                  disabled={disabled}
                  placeholder={placeholder ?? t(f.key)}
                />
              ) : (
                <Input
                  disabled={disabled}
                  maxLength={f.maxLength}
                  placeholder={placeholder}
                />
              )}
            </Form.Item>
          );
        })}
    </>
  );
}

/**
 * 通用新建/编辑弹窗表单。
 */
export function Editor({
  title,
  initial,
  fields,
  isEdit,
  original,
  validate,
  onSave,
  onClose
}: {
  title: string;
  initial: BillingRow;
  fields: Field[];
  isEdit?: boolean;
  original?: BillingRow;
  validate?: (v: BillingRow, context?: FormContext) => string | null;
  onSave: (v: BillingRow, context?: FormContext) => Promise<unknown>;
  onClose: () => void;
}) {
  const [form] = Form.useForm();
  const [busy, setBusy] = useState(false);
  const { message } = App.useApp();
  const t = useLabels();
  const hydratedInitial = hydrateDecimalFields(initial, fields);
  const context: FormContext = {
    original: original ?? initial,
    initial: hydratedInitial
  };
  return (
    <Modal
      open
      title={t(title)}
      okText={t('save')}
      cancelText={t('cancel')}
      confirmLoading={busy}
      onCancel={() => {
        if (!busy) onClose();
      }}
      onOk={() => form.submit()}
    >
      <Form
        form={form}
        layout="vertical"
        disabled={busy}
        initialValues={hydratedInitial}
        onFinish={async (v) => {
          const normalized = normalizeDecimalFields(
            v,
            fields,
            original ?? initial
          );
          if (validate) {
            const errorMsg = validate(normalized, context);
            if (errorMsg) {
              message.error(errorMsg);
              return;
            }
          }
          setBusy(true);
          try {
            await onSave(normalized, context);
            onClose();
          } catch {
            // 请求层已展示错误，保留表单供用户修正或重试。
          } finally {
            setBusy(false);
          }
        }}
      >
        <Fields fields={fields} isEdit={isEdit} />
      </Form>
    </Modal>
  );
}

const enums = new Set([
  'status',
  'webhook_status',
  'resource_category',
  'scope_type',
  'period_type',
  'unit',
  'currency',
  'operation'
]);

/** 状态与投递状态语义色映射 */
const statusTagColors: Record<string, string> = {
  paid: 'success',
  normal: 'success',
  acknowledged: 'success',
  active: 'success',
  sent: 'success',
  issued: 'processing',
  pending: 'processing',
  warning: 'warning',
  triggered: 'warning',
  exceeded: 'error',
  failed: 'error',
  void: 'error'
};

/**
 * 通用计费数据表格（基于 core-ui SealTable），自动按行币种与字段类型格式化金额、数量、占比与状态标签。
 */
export function Grid({
  rows,
  columns,
  currency,
  currencySymbol,
  render = {},
  loading,
  total,
  page = 1,
  onPage,
  rowKey = 'id'
}: {
  rows: BillingRow[];
  columns: string[];
  currency: string;
  currencySymbol?: string;
  render?: Record<string, (r: BillingRow) => React.ReactNode>;
  loading?: boolean;
  total?: number;
  page?: number;
  onPage?: (p: number) => void;
  rowKey?: string;
}) {
  const t = useLabels();
  const [localPage, setLocalPage] = useState(1);
  const current = onPage
    ? page
    : Math.min(localPage, Math.max(1, Math.ceil(rows.length / 20)));
  return (
    <SealTable
      scroll={{ x: true }}
      rowKey={rowKey}
      loading={loading}
      loadend={!loading}
      dataSource={onPage ? rows : rows.slice((current - 1) * 20, current * 20)}
      empty={
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('empty')} />
      }
      pagination={{
        current,
        total: onPage ? total : rows.length,
        pageSize: 20,
        showSizeChanger: false,
        hideOnSinglePage: true,
        onChange: onPage ?? setLocalPage
      }}
      columns={columns.map((key) => ({
        dataIndex: key,
        key,
        title: t(key),
        minWidth: key === 'actions' ? 280 : 135,
        render: (_, row: BillingRow) => {
          if (render[key]) return render[key](row);
          const raw = row[key];
          if (raw == null || raw === '') return '—';
          if (typeof raw === 'boolean') {
            return (
              <Tag color={raw ? 'success' : undefined}>
                {t(raw ? 'enabled' : 'disabled')}
              </Tag>
            );
          }
          // 仅对金额及单价字段读取后端 *_str 高精度字符串，并强制按行币种解析货币符号。
          if (/(_cost|_price|price_per_1m|amount|current_spend)$/.test(key)) {
            const rowCurrency = row.currency ?? currency;
            return money(
              row[key + '_str'] ?? raw,
              rowCurrency,
              currencySymbolFor(
                rowCurrency,
                row.currency_symbol ?? currencySymbol
              )
            );
          }
          if (enums.has(key)) {
            const color =
              key === 'status' || key === 'webhook_status'
                ? statusTagColors[String(raw)]
                : undefined;
            return <Tag color={color}>{t(String(raw))}</Tag>;
          }
          if (/(?:_at|_from|_to)$/.test(key) && dayjs(raw).isValid()) {
            return dayjs(raw).format('YYYY-MM-DD HH:mm');
          }
          if (/percent$/.test(key)) {
            return (
              Number(raw).toLocaleString(undefined, {
                maximumFractionDigits: 2
              }) + '%'
            );
          }
          if (/(tokens|requests|request_count|rule_count)$/.test(key)) {
            return Math.round(Number(raw)).toLocaleString();
          }
          if (
            /(gpu_hours|cpu_unit_hours|storage_gb_days|quantity)$/.test(key)
          ) {
            return Number(raw).toLocaleString(undefined, {
              maximumFractionDigits: 4
            });
          }
          if (key === 'period_key' && raw === 'total') return t('total');
          return String(raw);
        }
      }))}
    />
  );
}

/**
 * 计费接口加载失败时的错误提示与手动重试控件。
 */
export function Retry({ reload }: { reload: () => void }) {
  const t = useLabels();
  return (
    <Alert
      type="error"
      title={t('error')}
      action={<Button onClick={reload}>{t('retry')}</Button>}
    />
  );
}

/**
 * 通用分页 CRUD 列表容器，集成查询、创建、编辑、删除与自定义行操作渲染。
 */
export function Records({
  path,
  currency,
  currencySymbol,
  columns,
  fields,
  defaults,
  manage,
  render = {},
  renderActions,
  prepare,
  prepareInitial,
  validate,
  onChange,
  onLoaded,
  params
}: {
  path: string;
  currency: string;
  currencySymbol?: string;
  columns: string[];
  fields?: Field[];
  defaults?: BillingRow;
  manage?: boolean;
  render?: Record<string, (r: BillingRow) => React.ReactNode>;
  renderActions?: (r: BillingRow, reload: () => void) => React.ReactNode;
  prepare?: (v: BillingRow, context?: FormContext) => BillingRow;
  prepareInitial?: (v: BillingRow) => BillingRow;
  validate?: (v: BillingRow, context?: FormContext) => string | null;
  onChange?: () => void;
  onLoaded?: (items: BillingRow[]) => void;
  params?: BillingRow;
}) {
  const { api } = useBillingApi();
  const { message } = App.useApp();
  const [page, setPage] = useState(1);
  const q = useQuery(
    path,
    'GET',
    { ...params, page, perPage: 20 },
    true,
    (res) => {
      const items = res?.items ?? (Array.isArray(res) ? res : []);
      onLoaded?.(items);
    }
  );
  const [editing, setEditing] = useState<BillingRow>();
  const t = useLabels();
  const reload = () => {
    q.reload();
    onChange?.();
  };
  return (
    <Flex vertical gap="middle">
      {manage && fields && (
        <div>
          <Button onClick={() => setEditing({})}>{t('create')}</Button>
        </div>
      )}
      {q.error ? (
        <Retry reload={q.reload} />
      ) : (
        <Grid
          rows={q.data?.items ?? (Array.isArray(q.data) ? q.data : [])}
          columns={[
            ...columns,
            ...((manage && fields) || renderActions ? ['actions'] : [])
          ]}
          currency={currency}
          currencySymbol={currencySymbol}
          loading={q.loading}
          page={page}
          total={q.data?.pagination?.total}
          onPage={q.data?.pagination ? setPage : undefined}
          render={{
            ...render,
            actions: (r) => (
              <Space wrap size={[4, 4]}>
                {renderActions?.(r, reload)}
                {manage && fields && (
                  <>
                    <Button size="small" onClick={() => setEditing(r)}>
                      {t('edit')}
                    </Button>
                    <Popconfirm
                      title={t('confirm')}
                      okText={t('confirmButton')}
                      cancelText={t('cancel')}
                      onConfirm={async () => {
                        await api(path + '/' + r.id, 'DELETE');
                        message.success(t('deleteSuccess'));
                        if (page > 1 && q.data?.items?.length === 1)
                          setPage(page - 1);
                        reload();
                      }}
                    >
                      <Button size="small" danger>
                        {t('delete')}
                      </Button>
                    </Popconfirm>
                  </>
                )}
              </Space>
            )
          }}
        />
      )}
      {editing && fields && (
        <Editor
          title={editing.id ? 'edit' : 'create'}
          isEdit={Boolean(editing.id)}
          original={editing}
          initial={{
            ...defaults,
            ...(prepareInitial ? prepareInitial(editing) : editing)
          }}
          fields={fields}
          validate={validate}
          onClose={() => setEditing(undefined)}
          onSave={async (v, ctx) => {
            await api(
              editing.id ? path + '/' + editing.id : path,
              editing.id ? 'PUT' : 'POST',
              prepare ? prepare(v, ctx) : v
            );
            message.success(t('saveSuccess'));
            reload();
          }}
        />
      )}
    </Flex>
  );
}
