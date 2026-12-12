"""图片本地化：存到 `data/images/<串号>/<楼号>.<ext>`，失败不重试，留给访问时回源图床。"""

from __future__ import annotations

import logging
import mimetypes
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PostBody
from ..settings import settings

log = logging.getLogger('xdnmb.images')

SUFFIXES = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp')


def image_dir(thread_id: int) -> Path:
    path = settings.images_dir / str(thread_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def guess_ext(url: str) -> str:
    suffix = Path(url.split('?')[0]).suffix.lower()
    return suffix if suffix in SUFFIXES else '.jpg'


def local_path(thread_id: int, post_id: int, url: str = '') -> Path:
    return image_dir(thread_id) / f'{post_id}{guess_ext(url)}'


def find_local(thread_id: int, post_id: int) -> Path | None:
    for suffix in SUFFIXES:
        candidate = settings.images_dir / str(thread_id) / f'{post_id}{suffix}'
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _pending_images(db: Session, thread_id: int, limit: int | None) -> list[tuple[int, str, Path]]:
    """先剔除已缓存的图片，再按待办数量截断，保证后面的图片也能补齐。"""
    if not settings.images_enabled or (limit is not None and limit <= 0):
        return []
    rows = db.execute(
        select(PostBody.id, PostBody.img_source, PostBody.img)
        .where(PostBody.thread_id == thread_id, PostBody.img_source.is_not(None) | PostBody.img.is_not(None))
        .order_by(PostBody.id)
    )
    pending: list[tuple[int, str, Path]] = []
    for post_id, original, thumbnail in rows:
        source = original or thumbnail
        if not source:
            continue
        target = local_path(thread_id, post_id, source)
        if target.is_file() and target.stat().st_size > 0:
            continue
        pending.append((post_id, source, target))
        if limit is not None and len(pending) >= limit:
            break
    return pending


def count_pending_images(db: Session, thread_id: int, limit: int | None = None) -> int:
    return len(_pending_images(db, thread_id, limit))


def fetch_thread_images_progress(
    db: Session,
    thread_id: int,
    cookie: str = '',
    limit: int | None = None,
    concurrency: int | None = None,
    on_progress=None,
) -> tuple[int, int]:
    """拉取该串尚未本地化的图片，返回 (成功张数, 待下载张数)；on_progress 在调用线程回调。"""
    if not settings.images_enabled:
        return 0, 0
    workers = max(1, int(concurrency if concurrency is not None else settings.image_concurrency))
    pending = _pending_images(db, thread_id, limit)
    # 列表中只保留图片位置，之后等待图床时无需占用读连接。
    db.commit()
    total = len(pending)
    if not pending:
        return 0, 0

    from .nmb_parse import HttpSession  # 延迟导入，避免循环依赖

    def one(item: tuple[int, str, Path]) -> bool:
        _post_id, source, target = item
        try:
            data = session.get_bytes(source)
        except Exception as exc:  # noqa: BLE001 - 单张失败不影响其它
            log.warning('图片下载失败 %s: %s', source, exc)
            return False
        if not data:
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        # 图片接口可能同时在读。仅在完整写入后发布，以免半张图片成为永久缓存。
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            temp_path = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.close()
                temp_path.replace(target)
            finally:
                temp_path.unlink(missing_ok=True)
        return True

    saved = 0
    done = 0
    # httpx.Client 支持多线程共享。同一次任务复用连接，任务结束即销毁用户会话。
    with (
        HttpSession(cookie=cookie) as session,
        ThreadPoolExecutor(max_workers=workers, thread_name_prefix='nmb-image') as pool,
    ):
        # 旧版 Python 的 map 一次为整串创建 Future。分块限制排队的图片数。
        batch = workers * 16
        for start in range(0, total, batch):
            for ok in pool.map(one, pending[start : start + batch]):
                done += 1
                if ok:
                    saved += 1
                if on_progress:
                    on_progress(done, total)
    return saved, total


def content_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or 'image/jpeg'
