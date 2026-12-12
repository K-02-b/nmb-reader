"""数据库运维：备份 / 恢复 / 清理（需要 db.manage 权限）。"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from ..db import engine, init_db, sqlite_access
from ..errors import ApiError, not_found
from ..models import PendingCleanup, Post, PostBody, Thread, ThreadTag
from ..settings import settings
from . import search
from .auth import now_ts

CST = timezone(timedelta(hours=8))


def _is_sqlite() -> bool:
    return settings.db_url.startswith('sqlite')


def _db_path() -> Path:
    return Path(engine.url.database or '')


def backup(db: Session) -> str:
    """SQLite 用官方 backup API 做一致性快照（直接拷文件会漏掉 WAL 数据）。"""
    stamp = datetime.now(tz=CST).strftime('%Y%m%d-%H%M%S-%f')
    if _is_sqlite():
        source_path = _db_path()
        if not source_path.is_file():
            raise ApiError('数据库文件不存在', 'DB_NOT_FOUND', 500)
        target = settings.backup_dir / f'app-{stamp}.db'
        tmp = target.with_suffix('.tmp')
        try:
            with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(tmp)) as destination:
                source.backup(destination)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        size = target.stat().st_size / 1024 / 1024
        return f'备份完成：{target}（{size:.1f} MB）'

    raise ApiError('在线备份只支持 SQLite，PostgreSQL / MySQL 请使用 pg_dump / mysqldump', 'BACKUP_UNSUPPORTED', 501)


def list_backups() -> list[Path]:
    return sorted(settings.backup_dir.glob('app-*.db'), reverse=True)


def restore(db: Session, name: str | None = None) -> str:
    if not _is_sqlite():
        raise ApiError('在线恢复只支持 SQLite，PostgreSQL / MySQL 请使用对应的导入工具', 'RESTORE_UNSUPPORTED', 501)
    backups = list_backups()
    if not backups:
        raise not_found('没有可用的备份', 'BACKUP_NOT_FOUND')
    source = next((path for path in backups if path.name == name), None) if name else backups[0]
    if source is None or source.is_symlink() or not source.is_file():
        raise not_found('找不到指定的备份', 'BACKUP_NOT_FOUND')

    # 先释放当前请求的鉴权事务和共享锁。其余请求和正在抓取的 worker
    # 仍持有共享锁，未排空前不会覆盖任何数据。
    db.close()
    gate = db.info.get('maintenance_gate')
    if gate is not None:
        gate.rollback()
    with sqlite_access(exclusive=True):
        try:
            with closing(sqlite3.connect(f'{source.resolve().as_uri()}?mode=ro', uri=True)) as snapshot:
                tables = {r[0] for r in snapshot.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                required = {'thread', 'post', 'post_body', 'app_user', 'download_task'}
                if not required.issubset(tables) or snapshot.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                    raise ApiError('备份校验失败，未执行恢复', 'INVALID_BACKUP')
                deadline = time.monotonic() + 10

                def check_busy(status: int, _remaining: int, _total: int) -> None:
                    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
                        raise ApiError('数据库仍被占用，请稍后重试', 'DB_BUSY', 409)

                # 由 SQLite 事务写回目标库，不替换打开中的文件或删除 WAL/SHM。
                engine.dispose()
                with closing(sqlite3.connect(_db_path())) as target:
                    snapshot.backup(target, progress=check_busy)
        except sqlite3.DatabaseError as exc:
            raise ApiError('无法读取或恢复 SQLite 备份', 'RESTORE_FAILED', 400) from exc

        from . import queue

        init_db()
        queue.finalize_cancelling(db)
        queue.requeue_orphans(db)
    return f'已从 {source.name} 恢复，请刷新页面'


def finish_cleanup(db: Session, thread_id: int) -> None:
    """删除已提交后运行。任一步失败都保留清理记录，图片接口会同步检查楼层是否存在。"""
    if db.get(Thread, thread_id) is None:
        try:
            directory = settings.images_dir / str(thread_id)
            if directory.is_dir():
                shutil.rmtree(directory)
            search.drop_thread(db, thread_id)
        except Exception:
            db.rollback()
            logging.getLogger(__name__).exception('No.%s 的图片或索引清理失败，将重试', thread_id)
            entry = db.get(PendingCleanup, thread_id)
            if entry:
                entry.retry_at = now_ts() + 60
                db.commit()
            return
    db.execute(delete(PendingCleanup).where(PendingCleanup.thread_id == thread_id))
    db.commit()


def retry_cleanup(db: Session) -> None:
    entry = db.scalar(select(PendingCleanup).where(PendingCleanup.retry_at <= now_ts()).limit(1))
    if entry:
        finish_cleanup(db, entry.thread_id)


def clean(db: Session) -> str:
    """清理孤立数据并 VACUUM。"""
    orphans_body = db.execute(
        delete(PostBody).where(
            ~select(Post.id).where(Post.thread_id == PostBody.thread_id, Post.id == PostBody.id).exists()
        )
    ).rowcount
    orphans_tag = db.execute(
        delete(ThreadTag).where(~select(Thread.thread_id).where(Thread.thread_id == ThreadTag.thread_id).exists())
    ).rowcount
    orphans_post = db.execute(
        delete(Post).where(~select(Thread.thread_id).where(Thread.thread_id == Post.thread_id).exists())
    ).rowcount
    if orphans_body or orphans_post:
        search.note_content_change(db)
    db.commit()

    freed = ''
    if _is_sqlite():
        before = _db_path().stat().st_size if _db_path().is_file() else 0
        db.execute(text('VACUUM'))
        db.commit()
        after = _db_path().stat().st_size if _db_path().is_file() else 0
        freed = f'，释放 {(before - after) / 1024:.0f} KB'
    return f'清理完成：孤立楼层 {orphans_post} / 正文 {orphans_body} / 标签 {orphans_tag}{freed}'


def stats(db: Session) -> dict[str, object]:
    return {
        'threads': db.scalar(select(func.count()).select_from(Thread)) or 0,
        'posts': db.scalar(select(func.count()).select_from(Post)) or 0,
        'bodies': db.scalar(select(func.count()).select_from(PostBody)) or 0,
        'backups': [path.name for path in list_backups()[:10]],
        'dbSize': (_db_path().stat().st_size if _is_sqlite() and _db_path().is_file() else 0),
    }
