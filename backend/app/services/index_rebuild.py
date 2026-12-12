"""按楼号分批重建。断点和待重放的串保存在事实库，完成校验前不替换在线索引。"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from uuid import uuid4

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from ..models import PendingIndex, PostBody, RebuildChange, SearchIndex
from ..settings import settings
from .search import FTS_TABLE, Fts5Backend, ManticoreBackend, get_backend, index_key

CHUNK = 500
CHECKPOINT = 5000
STAGING = 'post_fts_build'
log = logging.getLogger(__name__)


@contextmanager
def _rebuild_lock(db: Session) -> Iterator[None]:
    """独立于批次事务的锁。进程断开后由数据库回收。"""
    bind = db.get_bind()
    dialect = bind.dialect.name
    if dialect == 'sqlite':
        with closing(sqlite3.connect(f'{bind.url.database}.rebuild', timeout=0.1)) as lock:
            try:
                lock.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                raise RuntimeError('已有索引重建任务') from exc
            yield
        return
    with bind.connect() as lock:
        if dialect == 'postgresql':
            if not lock.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext('xdnmb_rebuild'))")):
                raise RuntimeError('已有索引重建任务')
            yield
        else:
            if not lock.scalar(text("SELECT GET_LOCK('xdnmb_rebuild', 0)")):
                raise RuntimeError('已有索引重建任务')
            try:
                yield
            finally:
                lock.execute(text("SELECT RELEASE_LOCK('xdnmb_rebuild')"))


def _lock_state(db: Session) -> SearchIndex:
    if db.get_bind().dialect.name == 'sqlite':
        db.execute(text('BEGIN IMMEDIATE'))
    return db.scalars(
        select(SearchIndex)
        .where(SearchIndex.name == index_key())
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _prepare(db: Session, reset: bool) -> tuple[Fts5Backend | ManticoreBackend, int, int]:
    backend = get_backend(db)
    if db.get_bind().dialect.name == 'sqlite' and not isinstance(backend, ManticoreBackend):
        # 也允许在在线表不完整、当前只能用 LIKE 搜索的 SQLite 库上重新建索引。
        backend = Fts5Backend()
    if not isinstance(backend, (Fts5Backend, ManticoreBackend)):
        raise RuntimeError('当前数据库没有可重建的检索后端')
    db.commit()
    state = _lock_state(db)
    if state.staging and state.staging == state.active and not reset:
        raise RuntimeError('断点异常，拒绝写入在线索引，请加 --reset 新建临时索引')
    if reset or not state.staging or state.stale:
        if isinstance(backend, Fts5Backend):
            for table in (STAGING, f'{STAGING}_chars'):
                db.execute(text(f'DROP TABLE IF EXISTS {table}'))
            state.staging = STAGING
            Fts5Backend(STAGING).create(db)
        else:
            if state.staging and state.staging != state.active:
                try:
                    previous = ManticoreBackend.from_state(state.staging, staging=True)
                except ValueError:
                    log.warning('旧断点指向未知表，已跳过清理')
                else:
                    previous._sql(f'DROP TABLE IF EXISTS {previous.index}')
            state.staging = f'{settings.manticore_index}_build_{uuid4().hex[:12]}'
        state.last_id = state.written = 0
        state.stale = False
        db.execute(delete(RebuildChange).where(RebuildChange.name == state.name))
    stage, last_id, written = state.staging, state.last_id, state.written
    db.commit()
    if isinstance(backend, Fts5Backend):
        return Fts5Backend(STAGING), last_id, written
    target = ManticoreBackend.from_state(stage, staging=True)
    target.ensure_table()
    return target, last_id, written


def _copy(db: Session, target: Fts5Backend | ManticoreBackend, last_id: int, written: int) -> None:
    while True:
        rows = db.execute(
            select(PostBody.thread_id, PostBody.id, PostBody.content)
            .where(PostBody.id > last_id)
            .order_by(PostBody.id)
            .limit(CHECKPOINT)
        ).all()
        if not rows:
            db.commit()
            return
        if isinstance(target, ManticoreBackend):
            # 等待 HTTP 期间不持有读事务。遇到中断时重复 replace 同一批楼号是幂等的。
            db.commit()
        for start in range(0, len(rows), CHUNK):
            target.write(db, rows[start : start + CHUNK])
        last_id = rows[-1].id
        written += len(rows)
        result = db.execute(
            update(SearchIndex)
            .where(SearchIndex.name == index_key(), SearchIndex.staging == target.index, SearchIndex.stale.is_(False))
            .values(last_id=last_id, written=written)
        )
        if result.rowcount != 1:
            raise RuntimeError('主库在重建期间被清空或清理，请重新运行建索引命令')
        db.commit()
        if written % 100000 == 0:
            log.info('已建立 %d 楼索引', written)


def _publish(db: Session, target: Fts5Backend | ManticoreBackend) -> int:
    key = index_key()
    changes = select(RebuildChange.thread_id, RebuildChange.revision).where(RebuildChange.name == key).limit(1)
    while True:
        while change := db.execute(changes).first():
            tid, revision = change
            db.commit()
            # 串若已删除，整串替换只会删除旧文档。并发修改会生成新 revision，留给下一轮。
            target.index_thread(db, tid)
            db.execute(
                delete(RebuildChange).where(
                    RebuildChange.name == key, RebuildChange.thread_id == tid, RebuildChange.revision == revision
                )
            )
            db.commit()
        expected = db.scalar(select(func.count()).select_from(PostBody))
        db.commit()
        if isinstance(target, ManticoreBackend):
            counts = [target.document_count()]
        else:
            counts = [target.count(db), db.scalar(text(f'SELECT count(*) FROM {target.chars}_docsize'))]
            db.commit()
        state = _lock_state(db)
        if state.stale or state.staging != target.index:
            raise RuntimeError('重建断点已失效，在线索引未变动，请重新执行')
        if db.execute(changes).first():
            db.commit()
            continue
        if any(count != expected for count in counts):
            raise RuntimeError('索引数量校验失败，在线索引未变动。请加 --reset 重建临时索引')
        old = state.active
        if isinstance(target, Fts5Backend):
            for suffix in ('', '_chars'):
                db.execute(text(f'DROP TABLE IF EXISTS {FTS_TABLE}{suffix}'))
                db.execute(text(f'ALTER TABLE {STAGING}{suffix} RENAME TO {FTS_TABLE}{suffix}'))
        else:
            state.active = target.index
        state.staging = None
        state.last_id = state.written = 0
        db.execute(delete(PendingIndex))
        db.commit()
        if isinstance(target, ManticoreBackend) and old != target.index:
            try:
                previous = ManticoreBackend.from_state(old)
                previous._sql(f'DROP TABLE IF EXISTS {previous.index}')
            except Exception:
                log.warning('切换成功，旧索引 %s 未能清理', old)
        return int(expected)


def rebuild(db: Session, *, reset: bool = False) -> int:
    with _rebuild_lock(db):
        try:
            target, last, written = _prepare(db, reset)
            _copy(db, target, last, written)
            return _publish(db, target)
        except BaseException:
            db.rollback()
            raise
