import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { api, ApiError } from '../api/client';
import { mergeTasks, openTaskStream } from '../api/taskStream';
import { DEFAULT_SETTINGS, type Bookmark, type DownloadTask, type Session, type UserSettings } from '../api/types';

/** 本地缓存仅用于该账号读取设置失败时的回退。 */
const settingsKey = (user: Session) => `xdnmb.settings.${user.userId}.${user.username}`;

export interface Notice {
  id: number;
  kind: 'info' | 'ok' | 'warn' | 'error';
  text: string;
}

/** 任务推送窗口（最新 N 条）：管理页就在这个窗口里筛选与翻页 */
const TASK_STREAM_LIMIT = 200;
/** 实时推送断了才启用的兜底轮询间隔；正常情况下一次都用不到 */
const TASK_FALLBACK_POLL_MS = 30000;
/** 这些状态算「任务已结束」，用来决定什么时候弹 toast */
const TASK_DONE = ['indexed', 'images_done', 'failed', 'write_failed', 'index_failed', 'images_failed'];

interface AppState {
  session: Session | null;
  settings: UserSettings;
  bookmarks: Bookmark[];
  notices: Notice[];
  ready: boolean;
  /** 每有一个后台任务刚结束就 +1，目录页据此刷新并播位移动画 */
  taskPulse: number;
  /** 实时任务列表（最新 TASK_STREAM_LIMIT 条，按提交时间倒序） */
  tasks: DownloadTask[];
  /** SSE 是否在线；false 表示推送断了、正在按兜底间隔刷新 */
  tasksLive: boolean;
  /** 拉一次完整任务列表：兜底轮询与手动刷新用 */
  refreshTasks: () => Promise<void>;
  /** 把接口返回的任务并进列表，省得干等下一次推送 */
  mergeTaskList: (tasks: DownloadTask[]) => void;
  login: (username: string, password: string) => Promise<void>;
  register: (username: string, password: string, inviteCode: string) => Promise<void>;
  logout: () => void;
  saveSettings: (patch: Partial<UserSettings>) => void;
  resetSettings: () => void;
  toggleBookmark: (threadId: number) => Promise<void>;
  blockCookie: (cookie: string) => void;
  unblockCookie: (cookie: string) => void;
  blockThread: (threadId: number) => void;
  unblockThread: (threadId: number) => void;
  isCookieBlocked: (cookie: string) => boolean;
  isThreadBlocked: (threadId: number) => boolean;
  notify: (text: string, kind?: Notice['kind']) => void;
  run: <T>(action: () => Promise<T>, successText?: string) => Promise<T | undefined>;
}

const AppContext = createContext<AppState | null>(null);

function loadJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? ({ ...fallback, ...(JSON.parse(raw) as object) } as T) : fallback;
  } catch {
    return fallback;
  }
}

export function AppProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<Session | null>(null);
  const [settings, setSettings] = useState<UserSettings>(DEFAULT_SETTINGS);
  const accountVersion = useRef(0);
  const logoutRequest = useRef<Promise<void>>(Promise.resolve());
  const settingsTimer = useRef<number | null>(null);
  const pendingSettings = useRef<Partial<UserSettings>>({});
  const writes = useRef<Promise<void>>(Promise.resolve());
  const [bookmarks, setBookmarks] = useState<Bookmark[]>([]);
  const [notices, setNotices] = useState<Notice[]>([]);
  const [ready, setReady] = useState(false);

  const notify = useCallback((text: string, kind: Notice['kind'] = 'info') => {
    const id = Date.now() + Math.random();
    setNotices((prev) => [...prev, { id, kind, text }]);
    window.setTimeout(() => setNotices((prev) => prev.filter((n) => n.id !== id)), 3600);
  }, []);

  /** 统一的「调用接口 + 提示」包装，避免每个页面重复 try/catch */
  const run = useCallback(
    async <T,>(action: () => Promise<T>, successText?: string): Promise<T | undefined> => {
      try {
        const result = await action();
        if (successText) notify(successText, 'ok');
        return result;
      } catch (error) {
        notify(error instanceof Error ? error.message : '操作失败', 'error');
        return undefined;
      }
    },
    [notify],
  );

  useEffect(() => {
    try {
      // 旧版本全局缓存没有归属信息，不能用于任何账号。
      localStorage.removeItem('xdnmb.settings');
      if (session) localStorage.setItem(settingsKey(session), JSON.stringify(settings));
    } catch {
      // 禁用存储时仍然可以读取服务端设置。
    }
    const root = document.documentElement;
    root.dataset.theme = settings.theme;
    root.dataset.font = settings.fontFamily;
    root.style.setProperty('--accent', settings.accent);
    root.style.setProperty('--font-size-base', `${settings.fontSize}px`);
    root.style.setProperty('--line-height-base', String(settings.lineHeight));
    root.style.setProperty('--brightness', `${settings.brightness}%`);
  }, [settings, session]);

  const resetAccount = useCallback(() => {
    accountVersion.current += 1;
    if (settingsTimer.current !== null) window.clearTimeout(settingsTimer.current);
    pendingSettings.current = {};
    setSession(null);
    setSettings(DEFAULT_SETTINGS);
    setBookmarks([]);
    setNotices([]);
    return accountVersion.current;
  }, []);

  // 初次打开与切换账号使用同一条加载路径。所有个人状态就绪后才挂载页面。
  const loadAccount = useCallback(async (current: Session, version: number) => {
    const [remote, list] = await Promise.all([
      api.fetchSettings(current.userId).catch((error: unknown) => {
        if (error instanceof ApiError && ['ACCOUNT_CHANGED', 'UNAUTHORIZED'].includes(error.code)) throw error;
        return null;
      }),
      api.fetchBookmarks(current.userId).catch(() => []),
    ]);
    if (version !== accountVersion.current) return;
    setSettings(remote ? { ...DEFAULT_SETTINGS, ...remote } : loadJson(settingsKey(current), DEFAULT_SETTINGS));
    setBookmarks(list);
    setSession(current);
  }, []);

  useEffect(() => {
    const version = ++accountVersion.current;
    void api
      .me()
      .then(async (current) => {
        if (current && version === accountVersion.current) await loadAccount(current, version);
      })
      .catch(() => undefined)
      .finally(() => {
        if (version === accountVersion.current) setReady(true);
      });
    return () => {
      accountVersion.current += 1;
      if (settingsTimer.current !== null) window.clearTimeout(settingsTimer.current);
    };
  }, [loadAccount]);

  // 后台任务：一条 SSE 连接推实时状态（任何页面都能收到「任务结束」的提示）。
  // 以前是每 6 秒 fetch 一次任务列表，现在服务端只在真有变化时推，空闲只发心跳。
  const [taskPulse, setTaskPulse] = useState(0);
  const [tasks, setTasks] = useState<DownloadTask[]>([]);
  const [tasksLive, setTasksLive] = useState(false);
  /** 第一份来自服务端的列表到手后，才开始比对「谁刚结束」，免得把历史任务全弹一遍 */
  const [tasksReady, setTasksReady] = useState(false);
  const seenDone = useRef<Set<string> | null>(null);

  const refreshTasks = useCallback(async () => {
    const version = accountVersion.current;
    const list = await api.fetchTasks({ limit: TASK_STREAM_LIMIT, withAhead: true }).catch(() => null);
    if (!list || version !== accountVersion.current) return;
    setTasks(list);
    setTasksReady(true);
  }, []);

  const mergeTaskList = useCallback((changed: DownloadTask[]) => {
    setTasks((prev) => mergeTasks(prev, changed));
  }, []);

  useEffect(() => {
    seenDone.current = null;
    setTasksReady(false);
    if (!session) {
      setTasks([]);
      setTasksLive(false);
      return;
    }
    setTasksLive(false);
    // 先拉一次让首屏不用等第一条推送
    void refreshTasks();
    return openTaskStream(
      { limit: TASK_STREAM_LIMIT, withAhead: true },
      {
        onSnapshot: (list) => {
          setTasks(list);
          setTasksReady(true);
        },
        onPatch: mergeTaskList,
        onRemove: (ids) => setTasks((prev) => prev.filter((task) => !ids.includes(task.taskId))),
        onState: (state) => setTasksLive(state === 'live'),
      },
    );
  }, [mergeTaskList, refreshTasks, session]);

  // 推送断了才兜底轮询（正常情况下不会走到）；间隔放长，别把省下来的请求又打回去
  useEffect(() => {
    if (!session || tasksLive) return;
    const timer = window.setInterval(() => void refreshTasks(), TASK_FALLBACK_POLL_MS);
    return () => window.clearInterval(timer);
  }, [refreshTasks, session, tasksLive]);

  // 任务刚结束就弹 toast，并给目录页一个刷新信号
  useEffect(() => {
    if (!tasksReady) return;
    const done = tasks.filter((task) => TASK_DONE.includes(task.status));
    const ids = new Set(done.map((task) => task.taskId));
    // 首次只登记，避免把登录前就结束的任务全弹一遍
    if (seenDone.current === null) {
      seenDone.current = ids;
      return;
    }
    const fresh = done.filter((task) => !seenDone.current?.has(task.taskId));
    seenDone.current = ids;
    if (fresh.length === 0) return;
    for (const task of fresh) {
      const bad = task.status.endsWith('failed');
      const what = task.kind === 'images' ? '图片本地化' : '下载';
      const reason = bad && task.message ? `：${task.message.slice(0, 60)}` : '';
      notify(`No.${task.threadId} ${what}${bad ? '失败' : '完成'}${reason}`, bad ? 'error' : 'ok');
    }
    setTaskPulse((prev) => prev + 1);
  }, [notify, tasks, tasksReady]);

  const login = useCallback(
    async (username: string, password: string) => {
      const version = resetAccount();
      setReady(false);
      try {
        await logoutRequest.current;
        const next = await api.login(username, password);
        if (version !== accountVersion.current) return;
        await loadAccount(next, version);
        if (version === accountVersion.current) notify(`欢迎回来，${next.username}`, 'ok');
      } finally {
        if (version === accountVersion.current) setReady(true);
      }
    },
    [loadAccount, notify, resetAccount],
  );

  const register = useCallback(
    async (username: string, password: string, inviteCode: string) => {
      await api.register(username, password, inviteCode);
      notify('注册成功，请登录', 'ok');
    },
    [notify],
  );

  const logout = useCallback(() => {
    resetAccount();
    logoutRequest.current = api
      .logout()
      .then(() => notify('已注销'))
      .catch(() => notify('注销请求失败，请检查网络后重试', 'error'));
  }, [notify, resetAccount]);

  const saveSettings = useCallback(
    (patch: Partial<UserSettings>) => {
      if (!session || !ready) return;
      setSettings((prev) => ({ ...prev, ...patch }));
      // 合并连续输入，只提交实际改过的字段。写请求串行执行，避免旧请求后到。
      const version = accountVersion.current;
      pendingSettings.current = { ...pendingSettings.current, ...patch };
      if (settingsTimer.current !== null) window.clearTimeout(settingsTimer.current);
      settingsTimer.current = window.setTimeout(() => {
        if (version !== accountVersion.current) return;
        const changes = pendingSettings.current;
        pendingSettings.current = {};
        writes.current = writes.current.then(async () => {
          if (version !== accountVersion.current) return;
          try {
            await api.saveSettings(session.userId, changes);
          } catch {
            if (version === accountVersion.current) notify('设置同步失败，请刷新确认当前账号', 'error');
          }
        });
      }, 500);
    },
    [notify, ready, session],
  );

  const resetSettings = useCallback(() => {
    const defaults: Partial<UserSettings> = { ...DEFAULT_SETTINGS };
    delete defaults.blacklistCookies;
    delete defaults.blacklistThreads;
    saveSettings(defaults);
  }, [saveSettings]);

  const toggleBookmark = useCallback(
    async (threadId: number) => {
      const version = accountVersion.current;
      const added = await run(() => api.toggleBookmark(threadId));
      if (added === undefined || version !== accountVersion.current) return;
      notify(added ? '已加入书签' : '已移出书签', 'ok');
      const list = await api.fetchBookmarks(session?.userId).catch(() => []);
      if (version === accountVersion.current) setBookmarks(list);
    },
    [notify, run, session?.userId],
  );

  const blockCookie = useCallback(
    (cookie: string) => {
      const value = cookie.trim().toUpperCase();
      if (!value) return;
      saveSettings({ blacklistCookies: [...new Set([...settings.blacklistCookies, value])] });
      notify(`已屏蔽饼干 ${value}`, 'ok');
    },
    [notify, saveSettings, settings.blacklistCookies],
  );

  const unblockCookie = useCallback(
    (cookie: string) => saveSettings({ blacklistCookies: settings.blacklistCookies.filter((c) => c !== cookie) }),
    [saveSettings, settings.blacklistCookies],
  );

  const blockThread = useCallback(
    (threadId: number) => {
      saveSettings({ blacklistThreads: [...new Set([...settings.blacklistThreads, threadId])] });
      notify(`已屏蔽串 No.${threadId}`, 'ok');
    },
    [notify, saveSettings, settings.blacklistThreads],
  );

  const unblockThread = useCallback(
    (threadId: number) => saveSettings({ blacklistThreads: settings.blacklistThreads.filter((t) => t !== threadId) }),
    [saveSettings, settings.blacklistThreads],
  );

  const isCookieBlocked = useCallback(
    (cookie: string) => settings.blacklistCookies.some((item) => item.toUpperCase() === cookie.toUpperCase()),
    [settings.blacklistCookies],
  );
  const isThreadBlocked = useCallback(
    (threadId: number) => settings.blacklistThreads.includes(threadId),
    [settings.blacklistThreads],
  );

  const value = useMemo<AppState>(
    () => ({
      session,
      settings,
      bookmarks,
      notices,
      ready,
      taskPulse,
      tasks,
      tasksLive,
      refreshTasks,
      mergeTaskList,
      login,
      register,
      logout,
      saveSettings,
      resetSettings,
      toggleBookmark,
      blockCookie,
      unblockCookie,
      blockThread,
      unblockThread,
      isCookieBlocked,
      isThreadBlocked,
      notify,
      run,
    }),
    [
      session,
      settings,
      bookmarks,
      notices,
      ready,
      taskPulse,
      tasks,
      tasksLive,
      refreshTasks,
      mergeTaskList,
      login,
      register,
      logout,
      saveSettings,
      resetSettings,
      toggleBookmark,
      blockCookie,
      unblockCookie,
      blockThread,
      unblockThread,
      isCookieBlocked,
      isThreadBlocked,
      notify,
      run,
    ],
  );

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

// Provider 与 hook 同文件，关掉 react-refresh 提示
// eslint-disable-next-line react-refresh/only-export-components
export function useApp(): AppState {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp 必须在 AppProvider 内使用');
  return ctx;
}
