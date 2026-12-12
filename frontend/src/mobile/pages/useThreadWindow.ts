import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { api, ApiError } from '../../api/client';
import type { Paged, Thread, ThreadQuery } from '../../api/types';

const PAGE_SIZE = 10;
const MAX_PAGES = 5;

type Load =
  | { type: 'jump'; reveal?: number | null }
  | { type: 'previous' | 'next'; page: number }
  | { type: 'refresh'; pages: number[] };

/** 直达目标页，向两边按需翻页。刷新时只重取当前窗口，和目标页码无关。 */
export function useThreadWindow(
  query: ThreadQuery,
  revealId: number | null,
  taskPulse: number,
  warn: (text: string) => void,
  isVisible: (thread: Thread) => boolean,
) {
  const [pages, setPages] = useState<Paged<Thread>[]>([]);
  const [loading, setLoading] = useState(true);
  const [more, setMore] = useState(false);
  const [error, setError] = useState('');
  const current = useRef<AbortController | null>(null);
  const failed = useRef<Load>({ type: 'jump' });
  const handled = useRef<number | null>(null);
  const anchor = useRef<{ node: Element; top: number } | null>(null);
  const highlight = useRef<number | null>(null);
  const first = pages[0]?.page ?? 1;
  const last = pages.at(-1)?.page ?? 1;
  const total = pages[0]?.total ?? 0;
  const hasMore = last * PAGE_SIZE < total;
  const items = useMemo(() => {
    // 下载完成可能改变相邻页的边界，避免重复的 React key。
    const byId = new Map<number, Thread>();
    for (const page of pages) for (const item of page.items) byId.set(item.threadId, item);
    return [...byId.values()];
  }, [pages]);
  const visible = items.filter(isVisible);
  // 黑名单可能隐藏整个窗口。连续几页仍填不满一页时，避免触底后无限请求。
  const manualMore = hasMore && pages.length >= MAX_PAGES && visible.length < PAGE_SIZE;

  useLayoutEffect(() => {
    const previous = anchor.current;
    anchor.current = null;
    if (previous?.node.isConnected) {
      window.scrollBy(0, previous.node.getBoundingClientRect().top - previous.top);
    }
    const id = highlight.current;
    highlight.current = null;
    if (id) {
      const el = document.querySelector(`[data-flip-id="${id}"]`);
      if (!el) return;
      el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      el.animate(
        [{ backgroundColor: 'color-mix(in srgb, var(--accent) 15%, transparent)' }, { backgroundColor: 'transparent' }],
        1500,
      );
    }
  }, [pages]);

  const load = useCallback(
    async (action: Load) => {
      current.current?.abort();
      const controller = new AbortController();
      const { signal } = controller;
      current.current = controller;
      setLoading(action.type === 'jump');
      setMore(action.type === 'next' || action.type === 'previous');
      setError('');
      try {
        const get = (page: number) => api.fetchThreads({ ...query, page, pageSize: PAGE_SIZE }, signal);
        let results: Paged<Thread>[];
        if (action.type === 'jump') {
          let target = 1;
          if (action.reveal) {
            try {
              const pos = await api.threadPosition(action.reveal, { ...query, pageSize: PAGE_SIZE }, signal);
              target = pos.page;
            } catch (err) {
              if (signal.aborted) return;
              if (!(err instanceof ApiError) || err.code !== 'THREAD_NOT_IN_LIST') throw err;
              warn('当前筛选条件下看不到这个串');
            }
          }
          if (signal.aborted) return;
          results = [await get(target)];
        } else if (action.type === 'refresh') {
          results = await Promise.all(action.pages.map(get));
        } else {
          results = [await get(action.page)];
        }
        if (signal.aborted) return;
        const count = results[0].total;
        const end = Math.max(1, Math.ceil(count / PAGE_SIZE));
        // 定位与取页之间若有删除，收回到有效页，避免在空页无限续载。
        if (results[0].page > end) {
          const tail = await get(end);
          if (!signal.aborted) setPages([tail]);
          return;
        }
        if (action.type === 'jump') {
          if (action.reveal) handled.current = action.reveal;
          highlight.current = action.reveal ?? null;
        } else {
          const node = Array.from(document.querySelectorAll('.m-thread[data-flip-id]')).find(
            (el) => el.getBoundingClientRect().bottom > 0,
          );
          if (node) anchor.current = { node, top: node.getBoundingClientRect().top };
        }
        setPages((prev) => {
          if (action.type === 'previous') return [...results, ...prev].slice(0, MAX_PAGES);
          if (action.type === 'next')
            return [...prev, ...results].slice(-MAX_PAGES).map((p) => ({ ...p, total: count }));
          return results.filter((p) => p.page <= end);
        });
      } catch (err) {
        if (!signal.aborted) {
          controller.abort();
          failed.current = action;
          setError(err instanceof Error ? err.message : '加载失败');
        }
      } finally {
        if (current.current === controller) {
          current.current = null;
          setLoading(false);
          setMore(false);
        }
      }
    },
    [query, warn],
  );

  useEffect(() => {
    if (!revealId) handled.current = null;
    setPages([]);
    setLoading(true);
    setMore(false);
    setError('');
    const action: Load = { type: 'jump', reveal: handled.current === revealId ? null : revealId };
    const timer = window.setTimeout(() => void load(action), query.keyword ? 250 : 0);
    return () => {
      window.clearTimeout(timer);
      current.current?.abort();
      current.current = null;
    };
  }, [load, query.keyword, revealId]);

  const lastPulse = useRef(taskPulse);
  useEffect(() => {
    if (lastPulse.current === taskPulse || loading || more || current.current || !pages.length || error) return;
    lastPulse.current = taskPulse;
    void load({ type: 'refresh', pages: pages.map((p) => p.page) });
  }, [load, taskPulse, pages, loading, more, error]);

  const loadMore = useCallback(() => {
    if (current.current || loading || more || error || !hasMore) return;
    void load({ type: 'next', page: last + 1 });
  }, [loading, more, error, hasMore, load, last]);

  const sentinel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = sentinel.current;
    if (!el || !hasMore || manualMore) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting) loadMore();
      },
      { rootMargin: '240px' },
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, [loadMore, hasMore, pages, manualMore]);

  return {
    items,
    visible,
    manualMore,
    loadMore,
    first,
    total,
    loading,
    more,
    error,
    hasMore,
    sentinel,
    retry: () => void load(failed.current),
    previous: () => void load({ type: 'previous', page: first - 1 }),
    home: () => void load({ type: 'jump' }),
  };
}
