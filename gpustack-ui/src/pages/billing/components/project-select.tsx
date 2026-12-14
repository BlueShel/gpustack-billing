/**
 * 计费项目服务端分页搜索选择器组件。
 *
 * 调用 `GET /billing/projects?search=...&page=...&perPage=50` 进行防抖远程检索，
 * 支持将 `require_org_owner` 下推给服务端过滤、按名称/编码/成本中心/ID 搜索、
 * 滚动触底或点击“加载更多”真实翻页追加，并在编辑回填或跨关键词搜索时保留已选项目名称。
 */
import { Button, Divider, Flex, Select } from 'antd';
import React, { useEffect, useRef, useState } from 'react';
import { BillingRow, useBillingApi, useLabels } from '../services';

export interface ProjectSelectProps {
  value?: number | number[] | null;
  onChange?: (value: any) => void;
  mode?: 'multiple';
  allowClear?: boolean;
  disabled?: boolean;
  placeholder?: string;
  ariaLabel?: string;
  style?: React.CSSProperties;
  /** 是否仅允许选择归属于某个组织的项目（如项目级预算，将下推至服务端过滤） */
  requireOrgOwner?: boolean;
  /** 当已选项目不在当前分页结果中时提供的回显兜底选项 */
  fallbackOptions?: { value: number; label: string }[];
  /** 服务端列表返回后向上同步项目字典缓存 */
  onProjectsLoaded?: (rows: BillingRow[]) => void;
  /** 单选模式下选中变化时回调完整的项目行对象 */
  onProjectSelect?: (project: BillingRow | undefined) => void;
}

const formatProjectLabel = (row: BillingRow) =>
  row.code ? `${row.name} (${row.code})` : String(row.name ?? row.id);

export const ProjectSelect: React.FC<ProjectSelectProps> = ({
  value,
  onChange,
  mode,
  allowClear = true,
  disabled,
  placeholder,
  ariaLabel,
  style,
  requireOrgOwner,
  fallbackOptions,
  onProjectsLoaded,
  onProjectSelect
}) => {
  const { api } = useBillingApi();
  const t = useLabels();
  const [rows, setRows] = useState<BillingRow[]>([]);
  const [page, setPage] = useState(1);
  const [totalPage, setTotalPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

  // 本地缓存历次搜索与翻页加载过的项目详情，确保跨搜索回显和选中回调不丢失元数据。
  const cacheRef = useRef<Record<number, BillingRow>>({});
  const timerRef = useRef<number>();
  const abortRef = useRef<AbortController>();
  const loadedQueryRef = useRef<string | null>(null);
  const activeKeywordRef = useRef('');
  const loadingMoreRef = useRef(false);
  const apiRef = useRef(api);
  apiRef.current = api;
  const onProjectsLoadedRef = useRef(onProjectsLoaded);
  onProjectsLoadedRef.current = onProjectsLoaded;

  const fetchProjects = (keyword: string, targetPage = 1, append = false) => {
    if (append) {
      if (loadingMoreRef.current) return;
      loadingMoreRef.current = true;
      setLoadingMore(true);
    } else {
      abortRef.current?.abort();
      loadingMoreRef.current = false;
      setLoadingMore(false);
      setLoading(true);
    }

    const controller = new AbortController();
    abortRef.current = controller;
    activeKeywordRef.current = keyword;

    const params: BillingRow = {
      page: targetPage,
      perPage: 50,
      ...(keyword ? { search: keyword } : {}),
      ...(requireOrgOwner ? { require_org_owner: true } : {})
    };

    apiRef
      .current('projects', 'GET', params, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        const items: BillingRow[] = res?.items ?? [];
        items.forEach((item) => {
          if (item?.id != null) {
            cacheRef.current[Number(item.id)] = item;
          }
        });
        loadedQueryRef.current = keyword;
        const nextPage = res?.pagination?.page ?? targetPage;
        const nextTotalPage = Math.max(1, res?.pagination?.totalPage ?? 1);
        setPage(nextPage);
        setTotalPage(nextTotalPage);
        setRows((prev) => {
          if (!append) return items;
          const seen = new Set(prev.map((item) => Number(item.id)));
          const extra = items.filter((item) => !seen.has(Number(item.id)));
          return [...prev, ...extra];
        });
        onProjectsLoadedRef.current?.(items);
      })
      .catch(() => {
        // 请求中止或失败时保留已有选项，不清空正在回显的项目名称。
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          if (append) {
            loadingMoreRef.current = false;
            setLoadingMore(false);
          } else {
            setLoading(false);
          }
        }
      });
  };

  useEffect(() => {
    fetchProjects('', 1, false);
    return () => {
      if (timerRef.current) window.clearTimeout(timerRef.current);
      abortRef.current?.abort();
    };
  }, [requireOrgOwner]);

  const handleSearch = (keyword: string) => {
    if (timerRef.current) window.clearTimeout(timerRef.current);
    const trimmed = keyword.trim();
    // 选中条目时组件会触发空串检索；若当前本就在全量首屏则避免重置已加载页。
    if (trimmed === '' && loadedQueryRef.current === '') {
      return;
    }
    timerRef.current = window.setTimeout(() => {
      fetchProjects(trimmed, 1, false);
    }, 300);
  };

  const handlePopupScroll = (e: React.UIEvent<HTMLDivElement>) => {
    if (loading || loadingMore || loadingMoreRef.current || page >= totalPage) {
      return;
    }
    const target = e.currentTarget;
    if (target.scrollTop + target.clientHeight >= target.scrollHeight - 24) {
      fetchProjects(activeKeywordRef.current, page + 1, true);
    }
  };

  const visibleRows = requireOrgOwner
    ? rows.filter((row) => row.owner_principal_id != null)
    : rows;

  const optionMap = new Map<number, { value: number; label: string }>();
  visibleRows.forEach((row) => {
    optionMap.set(Number(row.id), {
      value: Number(row.id),
      label: formatProjectLabel(row)
    });
  });

  // 补充已选值与兜底回显标签，防止跨页或初始编辑时显示裸 ID。
  const selectedIds = Array.isArray(value)
    ? value
    : value != null
      ? [value]
      : [];
  selectedIds.forEach((rawId) => {
    const id = Number(rawId);
    if (!Number.isFinite(id) || optionMap.has(id)) return;
    const cached = cacheRef.current[id];
    if (cached && (!requireOrgOwner || cached.owner_principal_id != null)) {
      optionMap.set(id, { value: id, label: formatProjectLabel(cached) });
    }
  });
  fallbackOptions?.forEach((fb) => {
    if (!optionMap.has(fb.value)) {
      optionMap.set(fb.value, fb);
    }
  });

  const renderPopup = (menu: React.ReactElement) => (
    <>
      {menu}
      {page < totalPage && (
        <>
          <Divider style={{ margin: '4px 0' }} />
          <Flex justify="center" style={{ paddingBottom: 4 }}>
            <Button
              type="link"
              size="small"
              loading={loadingMore}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() =>
                fetchProjects(activeKeywordRef.current, page + 1, true)
              }
            >
              {t('loadMore')}
            </Button>
          </Flex>
        </>
      )}
    </>
  );

  return (
    <Select
      mode={mode}
      showSearch
      filterOption={false}
      allowClear={allowClear}
      disabled={disabled}
      loading={loading}
      value={value}
      style={style}
      aria-label={ariaLabel ?? t('project')}
      placeholder={placeholder ?? t('projectSearchPlaceholder')}
      maxTagCount={mode === 'multiple' ? 'responsive' : undefined}
      options={Array.from(optionMap.values())}
      onSearch={handleSearch}
      onPopupScroll={handlePopupScroll}
      popupRender={renderPopup}
      onOpenChange={(open) => {
        if (open && loadedQueryRef.current !== '') {
          fetchProjects('', 1, false);
        }
      }}
      onClear={() => {
        if (loadedQueryRef.current !== '') {
          fetchProjects('', 1, false);
        }
      }}
      onChange={(nextValue) => {
        onChange?.(nextValue);
        if (mode !== 'multiple') {
          const selected =
            nextValue != null ? cacheRef.current[Number(nextValue)] : undefined;
          onProjectSelect?.(selected);
        }
      }}
    />
  );
};
