"""数据导入：把抓取结果写入关系库；全量替换楼层、增量更新统计，保留本地标签。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.orm import Session

from ..models import PendingIndex, Post, PostBody, TagRegistry, Thread, ThreadTag
from . import search as search_service

log = logging.getLogger('xdnmb.importer')

SINGLE_TYPES = {'genre', 'series', 'status', 'installment'}


@dataclass
class ImportResult:
    thread_id: int
    posts: int
    images: int
    tags: int
    # None 表示全量，空元组表示本轮没有正文变化。
    changed_ids: tuple[int, ...] | None = None
    revision: str | None = None


BATCH_SIZE = 500


def _write_batch(db: Session, thread_id: int, batch: list[dict], replace: bool) -> tuple[int, list[int]]:
    # 先按串号和楼号区分新增与更新。不能直接用 MySQL ON DUPLICATE KEY，
    # 因为还有全局楼号唯一约束，跨串冲突必须回滚，不能覆盖另一串。
    known: dict[int, tuple[Post, PostBody | None]] = {}
    if not replace:
        rows = db.execute(
            select(Post, PostBody)
            .outerjoin(PostBody, and_(Post.thread_id == PostBody.thread_id, Post.id == PostBody.id))
            .where(Post.thread_id == thread_id, Post.id.in_([int(r['id']) for r in batch]))
            .execution_options(populate_existing=True)
        )
        known = {post.id: (post, body) for post, body in rows}

    new_posts, new_bodies, edit_posts, edit_bodies, changed = [], [], [], [], []
    images = 0
    for raw in batch:
        pid = int(raw['id'])
        keys = {'thread_id': thread_id, 'id': pid}
        post = dict(
            cookie=(raw.get('cookie') or '')[:16],
            page_num=int(raw.get('pageNum') or 0),
            is_po=bool(raw.get('isPo')),
            is_sage=bool(raw.get('isSage')),
            is_admin=bool(raw.get('isAdmin')),
            created_at=int(raw.get('createdAt') or 0),
        )
        body = dict(
            content=raw.get('content') or '',
            img=raw.get('img'),
            img_source=raw.get('imgSource'),
            title=(raw.get('title') or '')[:64] or None,
            name=(raw.get('name') or '')[:64] or None,
        )
        if body['img'] or body['img_source']:
            images += 1
        previous, previous_body = known.get(pid, (None, None))
        if previous is None:
            new_posts.append(keys | post)
        elif any(getattr(previous, key) != value for key, value in post.items()):
            edit_posts.append(keys | post)
        if previous_body is None:
            new_bodies.append(keys | body)
        elif any(getattr(previous_body, key) != value for key, value in body.items()):
            edit_bodies.append(keys | body)
        if not replace and (previous_body is None or previous_body.content != body['content']):
            changed.append(pid)

    for model, added, edited in ((Post, new_posts, edit_posts), (PostBody, new_bodies, edit_bodies)):
        if added:
            db.execute(insert(model.__table__), added)
        if edited:
            db.execute(update(model), edited, execution_options={'synchronize_session': False})
    return images, changed


def _get_registry(db: Session, tag_type: str, tag_name: str) -> TagRegistry:
    registry = db.scalar(select(TagRegistry).where(TagRegistry.tag_type == tag_type, TagRegistry.tag_name == tag_name))
    if registry is None:
        registry = TagRegistry(tag_type=tag_type, tag_name=tag_name)
        db.add(registry)
        db.flush()
    return registry


def import_thread_payload(db: Session, payload: dict, replace: bool = True, *, index: bool = True) -> ImportResult:
    """payload = {"thread": Thread, "posts": Post[]}；replace=False 时只 upsert 本次带来的楼层。"""
    thread_data = payload['thread']
    posts_data = payload['posts']
    thread_id = int(thread_data['threadId'])

    if replace:
        db.execute(delete(PostBody).where(PostBody.thread_id == thread_id))
        db.execute(delete(Post).where(Post.thread_id == thread_id))
        # 普通刷新不带标签，保留用户在本地维护的标签。
        if thread_data.get('tags'):
            db.execute(delete(ThreadTag).where(ThreadTag.thread_id == thread_id))
        db.flush()

    image_count = 0
    changed: list[int] = []
    for start in range(0, len(posts_data), BATCH_SIZE):
        images, ids = _write_batch(db, thread_id, posts_data[start : start + BATCH_SIZE], replace)
        image_count += images
        changed.extend(ids)

    thread = db.get(Thread, thread_id)
    if thread is None:
        thread = Thread(thread_id=thread_id)
        db.add(thread)
    thread.cookie = (thread_data.get('cookie') or '')[:16]
    # 增量更新时可能解析不到板块，只在解析到时覆盖
    board = (thread_data.get('board') or '').strip()
    if board:
        thread.board = board[:64]
    thread.replies = int(thread_data.get('replies') or max(len(posts_data) - 1, 0))
    thread.is_sage = bool(thread_data.get('isSage'))
    thread.is_admin = bool(thread_data.get('isAdmin'))
    thread.installment = thread_data.get('installment')
    thread.created_at = int(thread_data.get('createdAt') or 0)
    thread.updated_at = int(thread_data.get('updatedAt') or thread.created_at)

    existing_pages = int(thread.page_count or 0)
    new_pages = int(thread_data.get('pageCount') or 0)
    thread.page_count = new_pages if replace else max(existing_pages, new_pages)
    if not replace:
        # Session 禁用 autoflush。先写入本批数据，再按整个串计算统计。
        db.flush()
        total_posts, image_count = db.execute(
            select(
                func.count(),
                func.count(func.coalesce(func.nullif(PostBody.img, ''), func.nullif(PostBody.img_source, ''))),
            ).where(PostBody.thread_id == thread_id)
        ).one()
        thread.replies = max(0, total_posts - 1)
    thread.image_count = image_count

    tag_count = 0
    for tag in (thread_data.get('tags') or []) if replace else []:
        tag_type = tag.get('tagType') or 'CUSTOM_TAG'
        tag_name = (tag.get('tagName') or '').strip()
        if not tag_name:
            continue
        if tag_type in SINGLE_TYPES:
            existing = db.scalars(
                select(ThreadTag).where(ThreadTag.thread_id == thread_id, ThreadTag.tag_type == tag_type)
            ).all()
            for row in existing:  # 每串每类只保留一个
                db.delete(row)
        registry = _get_registry(db, tag_type, tag_name)
        db.merge(ThreadTag(thread_id=thread_id, tag_id=registry.tag_id, tag_type=tag_type))
        tag_count += 1

    pending = db.get(PendingIndex, thread_id)
    changed_ids = None if replace or pending is not None else tuple(changed)
    revision = None
    if changed_ids != ():
        revision = uuid4().hex
        if pending is None:
            db.add(PendingIndex(thread_id=thread_id, revision=revision))
        else:
            pending.revision = revision
        search_service.note_content_change(db, thread_id)
    db.commit()
    if not replace:
        # 批量 UPDATE 绕过状态同步，后续同一会话读取楼层时须重新取值。
        db.expire_all()

    # Worker 会独立记录索引阶段及其成败。直接调用导入服务仍默认更新索引。
    if index:
        try:
            search_service.index_thread(db, thread_id, changed_ids=changed_ids, revision=revision)
        except Exception as exc:
            db.rollback()
            log.warning('index No.%s failed: %s', thread_id, type(exc).__name__)

    log.info('imported No.%s: %s posts / %s images / %s tags', thread_id, len(posts_data), image_count, tag_count)
    return ImportResult(
        thread_id=thread_id,
        posts=len(posts_data),
        images=image_count,
        tags=tag_count,
        changed_ids=changed_ids,
        revision=revision,
    )
