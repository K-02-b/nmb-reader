import { anchorElement, headerBottom } from './viewport';

/**
 * 「读到哪一楼」的记忆：按用户名 + 串号存在浏览器本地。
 *
 * 只记楼号不记滚动像素：楼层高度会随图片加载、屏蔽变化，楼号重新定位更稳。
 */
export interface ReadPosition {
  page: number;
  postId: number;
}

function storageKey(username: string | undefined, threadId: number): string {
  return `xdnmb.readPos.${username ?? 'anonymous'}.${threadId}`;
}

export function loadReadPosition(username: string | undefined, threadId: number): ReadPosition | null {
  try {
    const raw = localStorage.getItem(storageKey(username, threadId));
    if (!raw) return null;
    const value = JSON.parse(raw) as Partial<ReadPosition>;
    if (typeof value.page !== 'number' || typeof value.postId !== 'number') return null;
    return { page: value.page, postId: value.postId };
  } catch {
    return null;
  }
}

export function saveReadPosition(username: string | undefined, threadId: number, position: ReadPosition): void {
  try {
    localStorage.setItem(storageKey(username, threadId), JSON.stringify(position));
  } catch {
    /* 存储不可用时忽略 */
  }
}

/** 视口顶部那一楼：底部还在导航栏之下的第一个楼层 */
export function topPostId(): number | null {
  const el = anchorElement('article.post[id^="p"]');
  return el ? Number(el.id.slice(1)) : null;
}

/** 只有最后一次跳转可以继续校准。用户滚动或楼层卸载后也应终止动画。 */
let activeJump = 0;

async function tweenScroll(targetY: number, stopped: () => boolean): Promise<void> {
  const startY = window.scrollY;
  const distance = targetY - startY;
  if (Math.abs(distance) < 2) {
    window.scrollTo({ top: targetY });
    return;
  }
  const duration = Math.min(480, 200 + Math.abs(distance) / 8);
  const startedAt = performance.now();
  while (!stopped()) {
    await new Promise<number>((resolve) => window.requestAnimationFrame(resolve));
    if (stopped()) return;
    const progress = Math.min(1, (performance.now() - startedAt) / duration);
    window.scrollTo({ top: startY + distance * (1 - (1 - progress) ** 3) });
    if (progress >= 1) return;
  }
}

/** 图片加载会改变楼层位置，滚动后再校准几次。取消时返回 false。 */
export async function scrollToPost(postId: number, smooth = false): Promise<boolean> {
  const jump = ++activeJump;
  const el = document.getElementById(`p${postId}`);
  if (!el) return false;
  const offset = () => el.getBoundingClientRect().top - headerBottom() - 8;
  const controller = new AbortController();
  const stop = () => controller.abort();
  const stopped = () => controller.signal.aborted || jump !== activeJump || !el.isConnected;
  for (const type of ['wheel', 'touchstart', 'keydown'])
    window.addEventListener(type, stop, { signal: controller.signal, passive: true });

  try {
    if (smooth) await tweenScroll(window.scrollY + offset(), stopped);
    else window.scrollTo({ top: window.scrollY + offset() });
    for (const delay of [0, 300, 800, 1500]) {
      if (delay) await new Promise<void>((resolve) => window.setTimeout(resolve, delay));
      if (stopped()) return false;
      const delta = offset();
      if (Math.abs(delta) >= 4) window.scrollTo({ top: window.scrollY + delta });
    }
    return true;
  } finally {
    stop();
  }
}
