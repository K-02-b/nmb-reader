"""串首检索。索引只取候选，最终仍由数据库对标题和正文分别执行 LIKE。"""

from __future__ import annotations

import re

from sqlalchemy import Text, cast, column, literal_column, or_, select, table, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from ..models import PostBody
from .search import fts_storage

# PostgreSQL 内建 array_ops 支持单字和双字，不需要安装 pg_trgm 扩展。
_PG_CHARS = "string_to_array(coalesce(title, '') || content, NULL)"
_OP = table('op_fts', column('rowid'), column('tokens'))


def ensure_catalog(db: Session) -> None:
    dialect = db.get_bind().dialect.name
    if dialect == 'postgresql':
        db.execute(
            text(f'CREATE INDEX IF NOT EXISTS idx_op_chars ON post_body USING gin ({_PG_CHARS}) WHERE id = thread_id')
        )
        return
    if dialect != 'sqlite':
        return
    if db.scalar(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='op_fts'")):
        return
    # 旧库升级只扫一遍串首。用 SQLite 自带函数编码 UTF-8，单个汉字也能满足 trigram
    # 的长度要求。触发器与数据在同一事务更新，外部工具写库也不依赖自定义函数。
    db.execute(text('CREATE INDEX IF NOT EXISTS idx_op_id ON post_body(id) WHERE id = thread_id'))
    db.execute(text(f"CREATE VIRTUAL TABLE op_fts USING fts5(tokens, tokenize='trigram'{fts_storage()})"))
    expr = "hex(lower(coalesce(title, '') || ' ' || content))"
    db.execute(text(f'INSERT INTO op_fts(rowid, tokens) SELECT id, {expr} FROM post_body WHERE id = thread_id'))
    for event in ('INSERT', 'DELETE', 'UPDATE OF id, thread_id, title, content'):
        kind = event.split()[0].lower()
        actions = []
        if kind != 'insert':
            actions.append('DELETE FROM op_fts WHERE rowid = old.id AND old.id = old.thread_id;')
        if kind != 'delete':
            actions.append(
                "INSERT INTO op_fts(rowid, tokens) SELECT new.id, hex(lower(coalesce(new.title, '') || ' ' || new.content)) "
                'WHERE new.id = new.thread_id;'
            )
        when = {
            'insert': 'new.id=new.thread_id',
            'delete': 'old.id=old.thread_id',
            'update': 'old.id=old.thread_id OR new.id=new.thread_id',
        }[kind]
        db.execute(
            text(
                f'CREATE TRIGGER IF NOT EXISTS op_fts_{kind} AFTER {event} ON post_body WHEN {when} BEGIN {" ".join(actions)} END'
            )
        )


def matching_heads(term: str, dialect: str):
    like = f'%{term}%'
    predicate = or_(PostBody.title.like(like), PostBody.content.like(like))
    heads = select(PostBody.thread_id).where(PostBody.id == PostBody.thread_id, predicate)
    if dialect == 'postgresql':
        chars = list(dict.fromkeys(re.sub(r'[%_\\]', '', term)))[:64]
        if chars:
            heads = heads.where(literal_column(_PG_CHARS).op('@>')(cast(chars, ARRAY(Text))))
    elif dialect == 'sqlite':
        literal = max(re.split('[_%]', term), key=len)
        # SQLite 内建 lower / LIKE 只折叠 ASCII 大小写。
        key = literal.encode().lower().hex()
        if len(key) >= 3:
            candidates = select(_OP.c.rowid).where(_OP.c.tokens.match(key))
            heads = heads.where(PostBody.id.in_(candidates))
    return heads
