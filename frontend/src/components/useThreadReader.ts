import { useCallback, useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { api } from '../api/client';
import type { Post, Thread, UserSettings } from '../api/types';
import { useApp } from '../state/AppContext';
import { loadReadPosition, saveReadPosition, scrollToPost, topPostId } from './readPosition';

type PagingMode = UserSettings['pagingMode'];
type Position = { page: number; postId: number; poOnly: boolean; mode: PagingMode };

function highlightPost(postId: number) {
  const el = document.getElementById(`p${postId}`);
  if (!el) return;
  el.style.transition = 'background 0.4s';
  el.style.background = 'color-mix(in srgb, var(--accent) 12%, transparent)';
  window.setTimeout(() => {
    el.style.background = '';
  }, 1400);
}

/** 全部参数属于同一页快照。换页时立即进入加载态，旧响应与错误均不能写回。 */
function useReaderPage(threadId: number, page: number, size: number, mode: PagingMode, poOnly: boolean) {
  const key = [threadId, page, size, mode, poOnly].join('/');
  const [result, setResult] = useState<{
    key: string;
    thread: Thread | null;
    posts: Post[];
    total: number;
    error: string;
  }>({ key: '', thread: null, posts: [], total: 0, error: '' });

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void Promise.all([
      api.fetchThread(threadId, signal),
      api.fetchPosts(threadId, page, size, mode, '', poOnly, signal),
    ])
      .then(([thread, data]) => {
        if (!signal.aborted) setResult({ key, thread, posts: data.items, total: data.total, error: '' });
      })
      .catch((error: unknown) => {
        if (!signal.aborted)
          setResult({
            key,
            thread: null,
            posts: [],
            total: 0,
            error: error instanceof Error ? error.message : '加载失败，请稍后重试',
          });
      });
    return () => controller.abort();
  }, [key, mode, page, poOnly, size, threadId]);

  return { ...result, loading: result.key !== key, error: result.key === key ? result.error : '' };
}

/** 两端共用翻页、进度恢复和楼层跳转，串号变化时由路由重新挂载。 */
export function useThreadReader(threadId: number) {
  const { session, settings, isCookieBlocked, isThreadBlocked, notify } = useApp();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();
  const mobile = useLocation().pathname.startsWith('/m/');
  const [opened] = useState(() => {
    const explicit = Number(searchParams.get('page')) || 0;
    const target = Number(searchParams.get('post')) || null;
    const resume = !explicit && !target && !searchParams.has('quote') && !searchParams.has('po');
    return { explicit, target, resume, saved: resume ? loadReadPosition(session?.username, threadId) : null };
  });
  const [page, setPage] = useState(opened.explicit || opened.saved?.page || 1);
  const [poOnly, setPoOnly] = useState(searchParams.get('po') === '1');
  const [pagingMode, setPagingMode] = useState(settings.pagingMode);
  const [jumpTarget, setJumpTarget] = useState(opened.target ?? opened.saved?.postId ?? null);
  const [returnTo, setReturnTo] = useState<Position | null>(null);
  const { thread, posts, total, error, loading } = useReaderPage(threadId, page, settings.pageSize, pagingMode, poOnly);
  const [checkingProgress, setCheckingProgress] = useState(opened.resume && !opened.saved);
  const skipPageTop = useRef(false);
  const restoring = useRef(opened.saved?.postId ?? null);

  const rememberPosition = useCallback(() => {
    setReturnTo((prev) => prev ?? { page, postId: topPostId() ?? 0, poOnly, mode: pagingMode });
  }, [page, pagingMode, poOnly]);

  const restorePosition = () => {
    if (!returnTo) return;
    setPage(returnTo.page);
    setPagingMode(returnTo.mode);
    setPoOnly(returnTo.poOnly);
    setJumpTarget(returnTo.postId || null);
    setReturnTo(null);
  };

  useEffect(() => {
    if (!checkingProgress) return;
    let active = true;
    void api
      .fetchProgress()
      .then((items) => {
        const found = items.find((item) => item.threadId === threadId);
        if (active && found && found.page > 1 && !jumpTarget && page === 1) setPage(found.page);
      })
      .catch(() => undefined)
      .finally(() => {
        if (active) setCheckingProgress(false);
      });
    return () => {
      active = false;
    };
  }, [checkingProgress, jumpTarget, page, threadId]);

  useEffect(() => {
    if (loading || error || checkingProgress || jumpTarget || !thread) return;
    void api.saveProgress(threadId, page).catch(() => undefined);
    if (skipPageTop.current) {
      skipPageTop.current = false;
      return;
    }
    window.scrollTo({ top: 0 });
  }, [checkingProgress, error, loading, page, thread, threadId, jumpTarget]);

  useEffect(() => {
    if (loading || error || jumpTarget || checkingProgress) return;
    let raf = 0;
    const remember = () => {
      if (raf) return;
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        const postId = topPostId();
        if (postId) saveReadPosition(session?.username, threadId, { page, postId });
      });
    };
    window.addEventListener('scroll', remember, { passive: true });
    remember();
    return () => {
      window.removeEventListener('scroll', remember);
      window.cancelAnimationFrame(raf);
    };
  }, [page, posts, session?.username, threadId, loading, error, jumpTarget, checkingProgress]);

  useEffect(() => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set('page', String(page));
        if (poOnly) next.set('po', '1');
        else next.delete('po');
        if (jumpTarget) next.set('post', String(jumpTarget));
        else next.delete('post');
        return next;
      },
      { replace: true },
    );
  }, [jumpTarget, page, poOnly, setSearchParams]);

  useEffect(() => {
    if (!jumpTarget || loading || error) return;
    const target = jumpTarget;
    const post = posts.find((item) => item.id === target);
    if (post) {
      const smooth = restoring.current !== target;
      restoring.current = null;
      skipPageTop.current = true;
      setJumpTarget(null);
      if (isThreadBlocked(threadId)) notify(`No.${threadId} 已被你屏蔽，这次是临时打开的`, 'warn');
      if (isCookieBlocked(post.cookie)) {
        notify(`No.${target} 的饼干 ${post.cookie} 在你的黑名单里，这一楼已被隐藏`, 'warn');
      } else {
        void scrollToPost(target, smooth).then((completed) => {
          if (smooth && completed) highlightPost(target);
        });
      }
      return;
    }
    let active = true;
    void api
      .postPosition(target, settings.pageSize, pagingMode, poOnly)
      .then((found) => {
        if (!active) return;
        if (found.threadId !== threadId) {
          navigate(`${mobile ? '/m' : ''}/t/${found.threadId}?post=${target}`);
        } else if (found.page !== page || found.poOnly !== poOnly) {
          setPoOnly(found.poOnly);
          setPage(found.page);
        } else {
          setJumpTarget(null);
          notify(`找不到 No.${target} 的正文，可能还没下载到`, 'warn');
        }
      })
      .catch(() => {
        if (!active) return;
        setJumpTarget(null);
        notify(`找不到 No.${target}（可能未被下载）`, 'warn');
      });
    return () => {
      active = false;
    };
  }, [
    error,
    isCookieBlocked,
    isThreadBlocked,
    jumpTarget,
    loading,
    mobile,
    navigate,
    notify,
    page,
    pagingMode,
    poOnly,
    posts,
    settings.pageSize,
    threadId,
  ]);

  return {
    page,
    setPage: (next: number) => {
      // 用户手动翻页优先于稍后返回的进度或楼层定位。
      setCheckingProgress(false);
      setJumpTarget(null);
      restoring.current = null;
      setPage(next);
    },
    poOnly,
    setPoOnly,
    pagingMode,
    setPagingMode,
    setJumpTarget,
    thread,
    posts,
    total,
    error,
    loading,
    returnTo,
    restorePosition,
    rememberPosition,
  };
}
