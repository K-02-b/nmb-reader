"""全文检索：可插拔后端（FTS5 / Manticore，退路为 LIKE）。只检索已下载的串。

检索词按 `query_terms` 切分：空白分隔（词与词之间是 AND），英文双引号内的整段
算一个词、要求完全匹配。三个后端都用同一套切词，结果才一致。
"""

from __future__ import annotations

import atexit
import json
import re
import sqlite3
import string
from dataclasses import dataclass
from functools import cache
from typing import Protocol
from uuid import uuid4

import httpx
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..errors import ApiError
from ..models import PendingIndex, PostBody, RebuildChange, SearchIndex
from ..settings import settings

FTS_TABLE = 'post_fts'
MIN_TRIGRAM = 3
MAX_TERMS = 8
# `"整段"` 优先，剩下的按空白切；落单的引号当普通字符
TERM_PATTERN = re.compile(r'"([^"]*)"|(\S+)')


@dataclass
class Hit:
    thread_id: int
    post_id: int


class SearchBackend(Protocol):
    name: str

    def search(self, db: Session, keyword: str, limit: int = 50) -> list[Hit]: ...

    def index_thread(self, db: Session, thread_id: int, *, changed_ids: tuple[int, ...] | None = None) -> int: ...

    def drop_thread(self, db: Session, thread_id: int) -> None: ...


def query_terms(keyword: str) -> list[str]:
    """切检索词：空白分词，英文双引号内的整段算一个词。

    `B事 量化` → ['B事', '量化']（两词都要出现）；`"B事 量化"` → ['B事 量化']（整段完全匹配）。
    """
    terms: list[str] = []
    for quoted, bare in TERM_PATTERN.findall(keyword):
        term = (quoted or bare).strip().strip('"')
        if term and term not in terms:
            terms.append(term)
    return terms[:MAX_TERMS]


def _fts_query(terms: list[str]) -> str:
    """把词列表变成 FTS5 查询：每个词一个短语，词与词之间 AND（trigram 下短语就是子串）。"""
    escaped = (term.replace('"', '""') for term in terms)
    return ' AND '.join(f'"{term}"' for term in escaped)


class LikeBackend:
    """退路：短关键词或索引不可用时。"""

    name = 'like'

    def search(self, db: Session, keyword: str, limit: int = 50) -> list[Hit]:
        terms = query_terms(keyword)
        if not terms:
            return []
        # 只读唯一索引的一小段，不为判断能否降级再做一次全表 COUNT。
        cap = settings.search_fallback_max_posts
        if cap <= 0 or db.scalar(select(PostBody.id).order_by(PostBody.id).offset(cap).limit(1)) is not None:
            raise ApiError('全文索引暂不可用，请稍后重试或联系管理员重建索引', 'SEARCH_UNAVAILABLE', 503)
        rows = db.execute(
            select(PostBody.thread_id, PostBody.id)
            .where(*(PostBody.content.like(f'%{term}%') for term in terms))
            .order_by(PostBody.id.desc())
            .limit(limit)
        ).all()
        return [Hit(thread_id=t, post_id=p) for t, p in rows]

    def index_thread(
        self, db: Session, thread_id: int, *, changed_ids: tuple[int, ...] | None = None
    ) -> int:  # pragma: no cover - 无需索引
        return 0

    def drop_thread(self, db: Session, thread_id: int) -> None:  # pragma: no cover
        return None


def _short_query(terms: list[str]) -> str:
    # % / _ 是 LIKE 通配符，空白由分词器分隔。回表只核对精确的原始模式。
    pieces = [piece for term in terms for piece in re.split(r'[\s_%]+', term) if piece]
    return _fts_query([' '.join(piece) for piece in pieces])


def _char_tokenizer() -> str:
    # 保留标点（包括英文单引号）。分别转义 FTS5 分词参数和 SQLite 字符串。
    punctuation = string.punctuation.replace("'", "''")
    return f"ascii tokenchars '{punctuation}'".replace("'", "''")


def fts_storage() -> str:
    # 正文由 post_body 提供。3.43 之前的 SQLite 不能对无正文虚拟表做 DELETE。
    return ", content='', contentless_delete=1" if sqlite3.sqlite_version_info >= (3, 43, 0) else ''


class Fts5Backend:
    name = 'fts5'

    def __init__(self, index: str = FTS_TABLE, *, modern: bool = True) -> None:
        self.index = index
        self.chars = f'{index}_chars'
        self.modern = modern

    @staticmethod
    def available(db: Session) -> bool:
        if db.get_bind().dialect.name != 'sqlite':
            return False
        return bool(
            db.scalar(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"), {'name': FTS_TABLE})
        )

    def create(self, db: Session) -> None:
        db.execute(
            text(
                f'CREATE VIRTUAL TABLE IF NOT EXISTS {self.index} '
                f"USING fts5(content, tokenize='trigram'{fts_storage()})"
            )
        )
        db.execute(
            text(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {self.chars} USING fts5(words, owner, tokenize='{_char_tokenizer()}'{fts_storage()})"
            )
        )

    def search(self, db: Session, keyword: str, limit: int = 50) -> list[Hit]:
        terms = query_terms(keyword)
        if not terms:
            return []
        if any(len(term) < MIN_TRIGRAM for term in terms):
            needle = _short_query(terms)
            if not self.modern or not needle:
                return LikeBackend().search(db, keyword, limit)
            # 先走倒排，再按 rowid 回表复核空白、标点和多词条件。复核必须在 LIMIT 前。
            checks = ' AND '.join(f'b.content LIKE :p{i}' for i in range(len(terms)))
            rows = db.execute(
                text(
                    f'SELECT b.thread_id, b.id FROM {self.chars} AS c CROSS JOIN post_body AS b ON b.id=c.rowid '
                    f'WHERE c.words MATCH :q AND {checks} ORDER BY c.rowid DESC LIMIT :limit'
                ),
                {'q': needle, 'limit': limit, **{f'p{i}': f'%{term}%' for i, term in enumerate(terms)}},
            )
        else:
            if self.modern:
                # FTS5 按 rank 给出 rowid，仅对命中楼号查唯一索引。
                sql = (
                    f'SELECT b.thread_id, b.id FROM {self.index} AS f CROSS JOIN post_body AS b ON b.id=f.rowid '
                    'WHERE f.content MATCH :q ORDER BY f.rank LIMIT :limit'
                )
            else:
                sql = f'SELECT thread_id, post_id FROM {self.index} WHERE content MATCH :q ORDER BY rank LIMIT :limit'
            rows = db.execute(text(sql), {'q': _fts_query(terms), 'limit': limit})
        return [Hit(thread_id=int(t), post_id=int(p)) for t, p in rows]

    def write(self, db: Session, rows: list) -> None:
        if not rows:
            return
        if not self.modern:
            db.execute(
                text(f'INSERT INTO {self.index} (content, thread_id, post_id) VALUES (:body,:tid,:pid)'),
                [{'tid': tid, 'pid': pid, 'body': body} for tid, pid, body in rows],
            )
            return
        db.execute(
            text(f'INSERT OR REPLACE INTO {self.index}(rowid, content) VALUES (:pid,:body)'),
            [{'pid': pid, 'body': body} for _tid, pid, body in rows],
        )
        db.execute(
            text(f'INSERT OR REPLACE INTO {self.chars}(rowid, words, owner) VALUES (:pid,:words,:owner)'),
            [{'owner': f't{tid}', 'pid': pid, 'words': ' '.join(body)} for tid, pid, body in rows],
        )

    def _remove(self, db: Session, thread_id: int) -> None:
        if self.modern:
            # 两张表用楼号作 rowid，避免逐串扫描 UNINDEXED 的 thread_id。
            ids = f'SELECT rowid FROM {self.chars} WHERE owner MATCH :owner'
            for target in [self.index, self.chars]:
                db.execute(text(f'DELETE FROM {target} WHERE rowid IN ({ids})'), {'owner': f't{thread_id}'})
        else:
            db.execute(text(f'DELETE FROM {self.index} WHERE thread_id = :t'), {'t': thread_id})

    def index_thread(self, db: Session, thread_id: int, *, changed_ids: tuple[int, ...] | None = None) -> int:
        if changed_ids is None or not self.modern:
            self._remove(db, thread_id)
            changed_ids = None
        total = 0
        for rows in _thread_batches(db, thread_id, changed_ids):
            self.write(db, rows)
            total += len(rows)
        db.commit()
        return total

    def drop_thread(self, db: Session, thread_id: int) -> None:
        self._remove(db, thread_id)
        db.commit()

    def count(self, db: Session) -> int:
        return int(db.scalar(text(f'SELECT count(*) FROM {self.index}_docsize')) or 0)

    def rebuild(self, db: Session) -> int:
        return rebuild_index(db)


def _thread_batches(db: Session, thread_id: int, changed_ids: tuple[int, ...] | None, batch_size: int = 500):
    stmt = select(PostBody.thread_id, PostBody.id, PostBody.content).where(PostBody.thread_id == thread_id)
    if changed_ids is not None:
        for start in range(0, len(changed_ids), batch_size):
            ids = changed_ids[start : start + batch_size]
            yield db.execute(stmt.where(PostBody.id.in_(ids))).all()
        return
    last = 0
    while rows := db.execute(stmt.where(PostBody.id > last).order_by(PostBody.id).limit(batch_size)).all():
        yield rows
        last = rows[-1].id


@cache
def _client() -> httpx.Client:
    # 进程内共享连接池。请求只发往服务端配置的检索引擎，不带用户登录态。
    client = httpx.Client()
    atexit.register(client.close)
    return client


class ManticoreBackend:
    """Manticore 后端：content 全文 + thread_id / post_id，中文按单字切分。"""

    name = 'manticore'

    def __init__(self, url: str | None = None, index: str | None = None) -> None:
        self.url = (url or settings.manticore_url).rstrip('/')
        self.index = index or settings.manticore_index
        if not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*', self.index):
            raise ValueError('无效的 Manticore 表名')
        self.timeout = settings.manticore_timeout
        self._ensured = False

    @classmethod
    def from_state(cls, name: str, *, staging: bool = False) -> ManticoreBackend:
        # 恢复旧备份或变更配置后，断点不得指向本索引命名空间之外的表。
        base = settings.manticore_index
        if (staging or name != base) and not re.fullmatch(re.escape(base) + r'_build_[0-9a-f]{12}', name):
            raise ValueError('Manticore 索引记录与当前配置不一致')
        return cls(index=name)

    # ---- 基础请求 ----
    def _post(self, path: str, *, json_body: dict | None = None, data: dict | None = None, content: str | None = None):
        response = _client().post(
            f'{self.url}{path}',
            json=json_body,
            data=data,
            content=content.encode('utf-8') if content is not None else None,
            headers={'Content-Type': 'application/x-ndjson'} if content is not None else None,
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()

    def _sql(self, query: str) -> list:
        result = self._post('/sql?mode=raw', data={'query': query})
        if not isinstance(result, list) or not result or any(item.get('error') for item in result):
            raise RuntimeError('Manticore 执行索引操作失败')
        return result

    def ensure_table(self) -> None:
        """建表（幂等）。"""
        if self._ensured:
            return
        self._sql(
            f'CREATE TABLE IF NOT EXISTS {self.index} '
            '(content text indexed, thread_id bigint, post_id bigint) '
            "ngram_len='1' ngram_chars='cjk' charset_table='non_cjk'"
        )
        self._ensured = True

    # ---- 检索 ----
    def search(self, db: Session, keyword: str, limit: int = 50) -> list[Hit]:
        terms = query_terms(keyword)
        if not terms:
            return []
        # 每个词都要求连续命中（match_phrase），词与词之间是 AND
        query: dict = {'match_phrase': {'content': terms[0]}}
        if len(terms) > 1:
            query = {'bool': {'must': [{'match_phrase': {'content': term}} for term in terms]}}
        backend = self
        while True:
            try:
                return backend._request_hits(query, limit)
            except (httpx.HTTPError, ValueError, RuntimeError, TypeError) as exc:
                # 请求与切换索引重叠时，旧表可能已回收。仅在指针变化时重试一次。
                if backend is self:
                    latest = get_backend(db)
                    if isinstance(latest, ManticoreBackend) and latest.index != self.index:
                        db.close()
                        backend = latest
                        continue
                from .auth import log

                log(db, 'warn', 'search', f'Manticore 查询失败（{type(exc).__name__}），尝试有限回退')
                return LikeBackend().search(db, keyword, limit)

    def _request_hits(self, query: dict, limit: int) -> list[Hit]:
        data = self._post(
            '/search',
            json_body={
                'index': self.index,
                'query': query,
                'limit': limit,
                # 分片合并时同分楼层的默认顺序不稳定。保持相关性优先，同分取新楼。
                'sort': [{'_score': 'desc'}, {'post_id': 'desc'}],
                '_source': ['thread_id', 'post_id'],
            },
        )
        if not isinstance(data, dict) or data.get('error') or not isinstance(data.get('hits'), dict):
            raise RuntimeError('Manticore 查询失败')
        rows = data['hits'].get('hits')
        if not isinstance(rows, list):
            raise RuntimeError('Manticore 命中列表无效')
        hits: list[Hit] = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('_source'), dict):
                raise RuntimeError('Manticore 命中文档无效')
            source = row['_source']
            thread_id = int(source.get('thread_id') or 0)
            post_id = int(source.get('post_id') or 0)
            if thread_id and post_id:
                hits.append(Hit(thread_id=thread_id, post_id=post_id))
        return hits

    def document_count(self) -> int:
        data = self._sql(f'SELECT count(*) FROM {self.index}')
        return int(data[0]['data'][0]['count(*)'])

    def count(self) -> int:
        try:
            return self.document_count()
        except Exception:  # noqa: BLE001
            return 0

    def write(self, db: Session, rows: list) -> None:
        if not rows:
            return
        lines = [
            json.dumps(
                {
                    'replace': {
                        'index': self.index,
                        'id': int(pid),
                        'doc': {'content': body or '', 'thread_id': int(tid), 'post_id': int(pid)},
                    }
                },
                ensure_ascii=False,
                separators=(',', ':'),
            )
            for tid, pid, body in rows
        ]
        result = self._post('/bulk', content='\n'.join(lines) + '\n')
        if result.get('errors') or result.get('error'):
            raise RuntimeError('Manticore 批量写入失败')

    def index_thread(
        self, db: Session, thread_id: int, batch_size: int = 500, *, changed_ids: tuple[int, ...] | None = None
    ) -> int:
        self.ensure_table()
        if changed_ids is None:
            # 整串覆盖及崩溃后的修复须清掉主库中已不存在的旧楼。
            self.drop_thread(db, thread_id)
        written = 0
        for rows in _thread_batches(db, thread_id, changed_ids, batch_size):
            db.commit()
            self.write(db, rows)
            written += len(rows)
        return written

    def drop_thread(self, db: Session, thread_id: int) -> None:
        self.ensure_table()
        result = self._post(
            '/delete',
            json_body={'index': self.index, 'query': {'equals': {'thread_id': int(thread_id)}}},
        )
        if result.get('error'):
            raise RuntimeError('Manticore 删除索引失败')


def index_key() -> str:
    return f'manticore:{settings.manticore_index}' if settings.search_backend == 'manticore' else 'fts5'


def _fts_tables(db: Session) -> set[str]:
    return set(
        db.scalars(text("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('post_fts','post_fts_chars')"))
    )


def get_backend(db: Session | None = None) -> SearchBackend:
    if settings.search_backend == 'manticore':
        active = (
            db.scalar(select(SearchIndex.active).where(SearchIndex.name == index_key())) if db is not None else None
        )
        return ManticoreBackend.from_state(active) if active is not None else ManticoreBackend()
    if db is not None and db.get_bind().dialect.name == 'sqlite':
        tables = _fts_tables(db)
        if len(tables) == 2:
            return Fts5Backend()
        if FTS_TABLE in tables and db.scalar(text("SELECT 1 FROM pragma_table_info('post_fts') WHERE name='post_id'")):
            return Fts5Backend(modern=False)
    return LikeBackend()


def search_hits(db: Session, keyword: str, limit: int) -> tuple[list[Hit], bool]:
    """多取一条判断截断。等待外部服务前归还鉴权连接，命中后再取正文。"""
    backend = get_backend(db)
    if isinstance(backend, ManticoreBackend):
        db.close()
    hits = backend.search(db, keyword, limit + 1)
    return hits[:limit], len(hits) > limit


def create_fts_table(db: Session) -> None:
    """旧版 FTS5 的 rowid 不是楼号，保留可用的旧索引，下一次重建再整体升级。"""
    if db.get_bind().dialect.name != 'sqlite':
        return
    # 不给已有内容或缺一张虚拟表的库补空索引，以免把不完整的索引当作正常的零命中。
    if _fts_tables(db) or db.scalar(select(PostBody.id).limit(1)) is not None:
        return
    Fts5Backend().create(db)
    db.commit()


def init_search(db: Session) -> None:
    create_fts_table(db)
    if not db.get(SearchIndex, index_key()):
        active = settings.manticore_index if settings.search_backend == 'manticore' else FTS_TABLE
        db.add(SearchIndex(name=index_key(), active=active))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if not db.get(SearchIndex, index_key()):
                raise


def note_content_change(db: Session, thread_id: int | None = None) -> None:
    """与正文一同提交。重建发布也会锁此行，保证检查与换表之间没有漏掉的写入。"""
    key = index_key()
    staging = db.scalar(select(SearchIndex.staging).where(SearchIndex.name == key).with_for_update())
    if not staging:
        return
    if thread_id is None:
        # 清库等全局操作会使断点失效。
        db.execute(update(SearchIndex).where(SearchIndex.name == key).values(stale=True))
    else:
        db.merge(RebuildChange(name=key, thread_id=thread_id, revision=uuid4().hex))
        db.flush()


def index_thread(
    db: Session, thread_id: int, *, changed_ids: tuple[int, ...] | None = None, revision: str | None = None
) -> int:
    if changed_ids == ():
        return 0
    backend = get_backend(db)
    if isinstance(backend, LikeBackend) and db.get_bind().dialect.name == 'sqlite':
        raise RuntimeError('SQLite 全文索引缺失，请运行 make build-index')
    if revision is None:
        revision = db.scalar(select(PendingIndex.revision).where(PendingIndex.thread_id == thread_id))
    if isinstance(backend, ManticoreBackend):
        db.commit()
    written = backend.index_thread(db, thread_id, changed_ids=changed_ids)
    if revision and not isinstance(backend, LikeBackend):
        db.execute(delete(PendingIndex).where(PendingIndex.thread_id == thread_id, PendingIndex.revision == revision))
        db.commit()
    return written


def drop_thread(db: Session, thread_id: int) -> None:
    backend = get_backend(db)
    if isinstance(backend, ManticoreBackend):
        db.commit()
    backend.drop_thread(db, thread_id)


def rebuild_index(db: Session, *, reset: bool = False) -> int:
    from .index_rebuild import rebuild

    return rebuild(db, reset=reset)


def highlight(content: str, keyword: str, radius: int = 60) -> str:
    """截一段包含关键词的摘要，供前端加 <mark>。"""
    kw = keyword.strip()
    if not kw:
        return content[: radius * 2]
    index = content.lower().find(kw.lower())
    if index < 0:
        return content[: radius * 2]
    start = max(0, index - radius)
    end = min(len(content), index + len(kw) + radius)
    prefix = '…' if start > 0 else ''
    suffix = '…' if end < len(content) else ''
    return f'{prefix}{content[start:end]}{suffix}'


def clean_keyword(keyword: str) -> str:
    return re.sub(r'\s+', ' ', keyword).strip()[:64]


__all__ = [
    'Fts5Backend',
    'Hit',
    'LikeBackend',
    'ManticoreBackend',
    'clean_keyword',
    'create_fts_table',
    'drop_thread',
    'get_backend',
    'highlight',
    'index_thread',
    'query_terms',
    'rebuild_index',
    'search_hits',
]
