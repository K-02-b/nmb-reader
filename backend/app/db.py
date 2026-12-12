"""SQLAlchemy 引擎 / 会话 / Base。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .errors import conflict
from .settings import settings

connect_args = {'check_same_thread': False} if settings.db_url.startswith('sqlite') else {}
engine = create_engine(settings.db_url, future=True, pool_pre_ping=True, connect_args=connect_args)

if settings.db_url.startswith('sqlite'):

    @event.listens_for(engine, 'connect')
    def _sqlite_pragma(dbapi_connection, _record):  # pragma: no cover - 连接级设置
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        # api 与 worker 共用库文件，WAL 让读写不互相阻塞
        cursor.execute('PRAGMA journal_mode=WAL')
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


class Base(DeclarativeBase):
    pass


@contextmanager
def sqlite_access(*, exclusive: bool = False) -> Iterator[sqlite3.Connection | None]:
    """跨进程的维护锁。读事务允许 API、worker 并行工作，恢复需要独占。

    用独立的小文件，避免业务库 WAL 读写和网络抓取期间的多次 commit 释放锁。
    """
    if engine.dialect.name != 'sqlite' or engine.url.database in (None, ':memory:'):
        yield None
        return
    gate = sqlite3.connect(f'{engine.url.database}.maintenance', timeout=0.5, check_same_thread=False)
    try:
        try:
            gate.execute('BEGIN EXCLUSIVE' if exclusive else 'BEGIN')
            gate.execute('SELECT count(*) FROM sqlite_master').fetchone()
        except sqlite3.OperationalError as exc:
            raise conflict('数据库正在使用或维护，请稍后重试', 'DB_BUSY') from exc
        yield gate
    finally:
        gate.close()


@contextmanager
def managed_session() -> Iterator[Session]:
    with sqlite_access() as gate, SessionLocal() as db:
        db.info['maintenance_gate'] = gate
        yield db


def get_db() -> Iterator[Session]:
    with managed_session() as db:
        yield db


def _literal(value: object) -> str:
    """DDL 里不能绑参数，这里只处理我们自己写的标量默认值。"""
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, int | float):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def add_missing_columns() -> list[str]:
    """给已存在的老库补上模型里新增的列。

    create_all 只建缺失的表、不会 ALTER，所以这里按模型逐个比对；
    新加的列请在模型里给 scalar 默认值（SQLite 加 NOT NULL 列必须带默认值）。
    """
    from sqlalchemy import inspect, text
    from sqlalchemy import types as sqltypes

    inspector = inspect(engine)
    added: list[str] = []
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {column['name'] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            default = column.default.arg if column.default is not None and column.default.is_scalar else None
            if default is None and not column.nullable:
                default = '' if isinstance(column.type, sqltypes.String) else 0
            clause = f'ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(engine.dialect)}'
            if default is not None:
                clause += f' DEFAULT {_literal(default)}'
            with engine.begin() as connection:
                connection.execute(text(clause))
            added.append(f'{table.name}.{column.name}')
    return added


def repair_post_flags(*, once: bool = False) -> int:
    """按 ID 重算派生字段 `is_po`，返回修正的楼层数（幂等）。

    同一串里显示 ID 与串首相同就是楼主。老库（早期版本或归档器写入的库）里 `is_po`
    可能整片为 false，用这条规则纯 SQL 补回，不必重新抓串。
    仅升级时全量校验一次。外部直接写入旧数据后可由管理员强制重查。
    """
    from sqlalchemy import text

    match = 'thread.cookie = post.cookie'
    conditions = []
    if engine.dialect.name == 'mysql':
        # MySQL 常用的排序规则忽略大小写。修正旧版曾误补的标记，再按字节精确匹配。
        binary = 'CAST(thread.cookie AS BINARY) = CAST(post.cookie AS BINARY)'
        conditions.append((f'{match} AND NOT ({binary})', False))
        match = binary
    conditions.append((match, True))
    fixed = 0
    with engine.begin() as connection:
        if once:
            # API、worker 和维护命令共用同一条完成记录。失败或中断会一同回滚。
            mark = "INSERT INTO data_migration (name) VALUES ('po_exact_v1')"
            if engine.dialect.name == 'mysql':
                mark = mark.replace('INSERT INTO', 'INSERT IGNORE INTO')
            else:
                mark += ' ON CONFLICT (name) DO NOTHING'
            if connection.execute(text(mark)).rowcount == 0:
                return 0
        for predicate, target in conditions:
            where = (
                "is_po <> :target AND cookie <> '' "
                f'AND EXISTS (SELECT 1 FROM thread WHERE thread.thread_id = post.thread_id AND {predicate})'
            )
            params = {'target': target}
            if connection.execute(text(f'SELECT 1 FROM post WHERE {where} LIMIT 1'), params).first() is not None:
                fixed += connection.execute(text(f'UPDATE post SET is_po = :target WHERE {where}'), params).rowcount
    return fixed


def init_db(*, repair_flags: bool = False) -> list[str]:
    """建表（结构见 app/models.py）、补新增列、修正派生标记、创建 FTS5 虚拟表；返回本次改动。"""
    from . import models
    from .services.catalog import ensure_catalog
    from .services.search import init_search

    Base.metadata.create_all(bind=engine)
    notes = [f'新增列 {name}' for name in add_missing_columns()]
    # create_all 不会给既有表补新索引。
    models.TASK_NEWEST_INDEX.create(bind=engine, checkfirst=True)
    fixed = repair_post_flags(once=not repair_flags)
    if fixed:
        notes.append(f'修正 {fixed} 个楼层的 PO 标记')
    with SessionLocal() as db:
        # sqlite3 默认不为 DDL 隐式开事务。老库首次构建目录索引时必须原子提交。
        if engine.dialect.name == 'sqlite':
            from sqlalchemy import text

            db.execute(text('BEGIN IMMEDIATE'))
        ensure_catalog(db)
        db.commit()
        init_search(db)
    return notes
