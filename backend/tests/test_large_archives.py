"""以查询次数、结果一致性、断点和回滚做回归断言，不依赖机器速度或外部站点。"""

import inspect
import json
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient
from reader_fixtures import data, page_html, password, payload
from sqlalchemy import create_engine, event, func, insert, select, text
from sqlalchemy.orm import Session

# isort: split
from app.db import Base, SessionLocal, engine, repair_post_flags
from app.main import app
from app.models import Bookmark, PendingIndex, Post, PostBody, SearchIndex, Thread
from app.routers import downloads, me
from app.services import auth, cookies, exporter, images, index_rebuild, nmb_parse, search, threads
from app.services.importer import import_thread_payload
from app.settings import settings
from scripts.reparse import reparse


@contextmanager
def statements():
    queries = []

    def record(_connection, _cursor, stmt, _params, _context, _many):
        queries.append(stmt)

    event.listen(engine, 'before_cursor_execute', record)
    try:
        yield queries
    finally:
        event.remove(engine, 'before_cursor_execute', record)


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = cls.enterClassContext(TestClient(app))
        with SessionLocal() as db:
            cls.uid = auth.create_user(db, 'archiveTest', password).user_id
        cls.client.post('/api/auth/login', json={'username': 'archiveTest', 'password': password}).raise_for_status()

    def test_bookmark_cost_does_not_scale_with_count(self):
        start = 1000000
        ids = range(start, start + 500)
        with SessionLocal() as db:
            db.execute(insert(Thread.__table__), [{'thread_id': i, 'cookie': 'A'} for i in ids])
            db.execute(insert(Post.__table__), [{'thread_id': i, 'id': i, 'cookie': 'A'} for i in ids])
            db.execute(
                insert(PostBody.__table__),
                [
                    {'thread_id': i, 'id': i, 'title': ' 标题 ' if i == start else None, 'content': '\n  首行  \n下文'}
                    for i in ids
                    if i != start + 1
                ],
            )
            db.execute(
                insert(Bookmark.__table__),
                [{'thread_id': i, 'user_id': self.uid, 'page_num': 2, 'created_at': i} for i in ids],
            )
            db.commit()
        with statements() as sql:
            response = self.client.get('/api/bookmarks')
            response.raise_for_status()
        self.assertEqual(sum(q.startswith('SELECT') for q in sql), 2)
        items = response.json()
        self.assertEqual(len(items), 500)
        self.assertEqual([i['title'] for i in items[-3:]], ['首行', f'No.{start + 1}', '标题'])
        self.assertEqual(items[-1]['page'], 2)

    def test_only_modified_content_is_reindexed_and_failures_are_repaired(self):
        tid = 2000000
        with SessionLocal() as db:
            with statements() as sql:
                import_thread_payload(db, payload(tid, [0] + [1] * 999), index=False)
            self.assertLessEqual(sum(q.startswith('SELECT') for q in sql), 5)
            self.assertEqual(search.index_thread(db, tid), 1000)
            part = payload(tid, [0, 1, 1], offsets=[0, 500, 999])
            part['posts'][1]['content'] = '覆舟之水'
            part['posts'][2]['title'] = '只改标题'
            with statements() as sql:
                result = import_thread_payload(db, part, replace=False)
            self.assertEqual(result.changed_ids, (tid + 500,))
            self.assertFalse(any('DELETE FROM post_fts' in q for q in sql))
            self.assertEqual(search.search_hits(db, '覆舟', 10)[0], [search.Hit(tid, tid + 500)])
            self.assertEqual(import_thread_payload(db, part, replace=False).changed_ids, ())
            part['posts'][1]['content'] = '归舟晚照'
            with (
                patch.object(search.Fts5Backend, 'write', side_effect=RuntimeError('离线')),
                self.assertLogs('xdnmb.importer', 'WARNING'),
            ):
                import_thread_payload(db, part, replace=False)
            self.assertIsNotNone(db.get(PendingIndex, tid))
            result = import_thread_payload(db, part, replace=False)
            self.assertIsNone(result.changed_ids)
            self.assertIsNone(db.get(PendingIndex, tid))
            self.assertEqual(search.search_hits(db, '归舟晚照', 10)[0], [search.Hit(tid, tid + 500)])
            self.assertEqual(search.search_hits(db, '覆舟之水', 10)[0], [])
            import_thread_payload(db, payload(tid, [0]))
            self.assertEqual(search.search_hits(db, '归舟', 10)[0], [])
            self.assertEqual(search.search_hits(db, '归舟晚照', 10)[0], [])

    def test_short_terms_match_like_before_limit(self):
        tid = 3000000
        fixture = payload(tid, [0, 1, 1, 1, 1, 1])
        for post, words in zip(
            fixture['posts'], ['海底星河', '海底 星河', '星河海底', '海，底', '海 底', 'A.B星河'], strict=True
        ):
            post['content'] = words
        with SessionLocal() as db:
            import_thread_payload(db, fixture)
            # 三字符以上仍走 trigram，_ 是字面下划线；混合短词时保持旧 LIKE 语义。
            self.assertEqual(search.search_hits(db, '海_底', 2), ([], False))
            for keyword in [
                '海',
                '海底',
                '海底 星河',
                '"海底 星河" 海',
                'a b',
                '海_底 海',
                '海%底 星',
                '，',
                '.',
                'a.',
                '龙鲸',
            ]:
                with self.subTest(keyword=keyword):
                    ref = search.LikeBackend().search(db, keyword, 3)
                    with (
                        patch.object(search.LikeBackend, 'search', side_effect=AssertionError('unexpected scan')),
                        statements() as sql,
                    ):
                        result, truncated = search.search_hits(db, keyword, 2)
                    self.assertEqual((result, truncated), (ref[:2], len(ref) > 2))
                    self.assertFalse(any('count(' in q.lower() for q in sql))

    def test_catalog_includes_op_and_tags_but_not_replies(self):
        tid = 4000000
        with SessionLocal() as db:
            for idx in range(3):
                row = payload(tid + idx * 10, [0, 1], text='桥下观潮')
                row['posts'][0]['title'] = '灯塔星图'
                row['posts'][1]['content'] = '仅在回复中'
                row['thread']['tags'] = [{'tagName': '蓝鲸分类'}]
                import_thread_payload(db, row)
            for term in ['灯塔', '灯塔 蓝鲸分类', '桥下 灯塔', '桥%潮', '灯', '仅在回复中']:
                q = threads.ThreadQuery(keyword=term, page_size=2)
                with self.subTest(term=term), statements() as sql:
                    result, count = threads.list_threads(db, q)
                    self.assertEqual(count, 0 if term == '仅在回复中' else 3)
                    self.assertEqual(sum('op_fts' in stmt for stmt in sql), 1)
                    if result:
                        self.assertEqual(threads.thread_position(db, q, result[1].thread_id), 1)
                        q.page = 4
                        self.assertEqual(threads.list_threads(db, q), ([], 3))
            changed = payload(tid, [0], text='替换标题')
            import_thread_payload(db, changed, replace=False)
            self.assertEqual(threads.count_threads(db, threads.ThreadQuery(keyword='灯塔')), 2)

    def test_external_search_releases_connection_and_limits_fallback(self):
        with SessionLocal() as db:
            import_thread_payload(db, payload(6000000))
        checked_out = []

        def offline(*args, **kwargs):
            checked_out.append(engine.pool.checkedout())
            raise RuntimeError('离线')

        with (
            patch.object(settings, 'search_backend', 'manticore'),
            patch.object(search.ManticoreBackend, '_post', side_effect=offline) as request,
            patch.object(settings, 'search_fallback_max_posts', 1),
            statements() as sql,
        ):
            response = self.client.get('/api/search/fulltext?keyword=检索')
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['code'], 'SEARCH_UNAVAILABLE')
            self.assertEqual(request.call_count, 1)
            self.assertEqual(checked_out, [0])
            self.assertFalse(any('post_body.content LIKE' in stmt for stmt in sql))

    def test_parse_once_and_reuse_image_session(self):
        tid = 5000000
        source = [page_html(tid, n, 12) for n in range(1, 13)]
        expected = nmb_parse.build_thread(tid, list(enumerate(source, start=1)))
        with (
            patch.object(nmb_parse.HttpSession, 'get', side_effect=lambda url: source[int(url.split('=')[-1]) - 1]),
            patch.object(nmb_parse, 'parse_page', wraps=nmb_parse.parse_page) as parse,
        ):
            self.assertEqual(nmb_parse.download_thread(tid, concurrency=4, pause=0), expected)
            self.assertEqual(parse.call_count, 12)
        with (
            SessionLocal() as db,
            patch.object(settings, 'images_enabled', True),
            patch.object(nmb_parse, 'HttpSession') as session,
        ):
            session.return_value.__enter__.return_value.get_bytes.return_value = b'image'
            import_thread_payload(db, payload(tid, pictures=(0, 1, 2)))
            self.assertEqual(images.fetch_thread_images_progress(db, tid), (3, 3))
            session.assert_called_once()
            session.return_value.__exit__.assert_called_once()

    def test_slow_cookie_check_cannot_overwrite_new_cookie(self):
        self.assertFalse(inspect.iscoroutinefunction(me.put_cookie_from_qrcode))
        with SessionLocal() as db:
            user = auth.resolve_session(db, self.client.cookies.get(settings.cookie_name))
            cookies.save(db, user, 'test=old', verify=False)

            def verify(_value):
                with SessionLocal() as other:
                    cookies.save(other, user, 'test=new', verify=False)
                return True, 'ok'

            with patch.object(cookies, 'verify_cookie', side_effect=verify):
                self.assertIsNone(cookies.verify_saved(db, user).verify_ok)

    def test_legacy_rebuild_restart_and_concurrent_change(self):
        local = create_engine(f'sqlite:///{data / "old.db"}')
        self.addCleanup(local.dispose)
        Base.metadata.create_all(local)
        with Session(local, expire_on_commit=False, autoflush=False) as db:
            db.execute(
                text(
                    "CREATE VIRTUAL TABLE post_fts USING fts5(content, thread_id UNINDEXED, post_id UNINDEXED, tokenize='trigram')"
                )
            )
            db.execute(text("INSERT INTO post_fts VALUES('旧索引内容',100,100)"))
            db.commit()
            search.init_search(db)
            self.assertFalse(search.get_backend(db).modern)
            fixture = payload(100, [0, 1, 2, 3, 4])
            import_thread_payload(db, fixture, index=False)
            self.enterContext(patch.object(index_rebuild, 'CHECKPOINT', 2))
            original = search.Fts5Backend.write
            batches = []

            def stop(backend, session, rows):
                batches.append(rows[0].id)
                if len(batches) == 2:
                    raise RuntimeError('断点')
                original(backend, session, rows)

            with patch.object(search.Fts5Backend, 'write', stop), self.assertRaisesRegex(RuntimeError, '断点'):
                search.rebuild_index(db)
            self.assertEqual(db.get(SearchIndex, 'fts5').last_id, 101)
            self.assertEqual(search.search_hits(db, '旧索引', 10)[0], [search.Hit(100, 100)])
            # 已处理的页发生变化，恢复时需重放。
            fixture['posts'][0]['content'] = '潮声入梦'
            import_thread_payload(db, fixture, replace=False, index=False)
            with patch.object(search.Fts5Backend, 'write', stop):
                self.assertEqual(search.rebuild_index(db), 5)
            self.assertEqual(batches[2], 102)
            self.assertTrue(search.get_backend(db).modern)
            self.assertEqual(search.search_hits(db, '潮声', 10)[0], [search.Hit(100, 100)])
            self.assertEqual(search.search_hits(db, '旧索引', 10)[0], [])
            self.assertIsNone(db.get(SearchIndex, 'fts5').staging)
            self.assertEqual(db.scalar(select(func.count()).select_from(PendingIndex)), 0)

    def isolated(self, name):
        local = create_engine(f'sqlite:///{data / name}')
        self.addCleanup(local.dispose)
        Base.metadata.create_all(local)
        db = self.enterContext(Session(local, expire_on_commit=False, autoflush=False))
        search.init_search(db)
        return db

    def test_wrong_count_or_second_builder_keeps_live_index(self):
        db = self.isolated('incomplete.db')
        fixture = payload(300, text='完整索引')
        import_thread_payload(db, fixture)
        before = search.search_hits(db, '完整索引', 10)
        self.assertEqual(len(before[0]), 4)
        with index_rebuild._rebuild_lock(db), self.assertRaisesRegex(RuntimeError, '已有索引重建任务'):
            search.rebuild_index(db)
        with patch.object(search.Fts5Backend, 'write'), self.assertRaisesRegex(RuntimeError, '数量校验失败'):
            search.rebuild_index(db)
        self.assertEqual(search.search_hits(db, '完整索引', 10), before)
        self.assertEqual(search.rebuild_index(db, reset=True), 4)
        self.assertEqual(search.search_hits(db, '完整索引', 10), before)

    def test_short_index_works_without_contentless_delete(self):
        with patch.object(search.sqlite3, 'sqlite_version_info', (3, 40, 1)):
            db = self.isolated('bookworm.db')
            fixture = payload(500, text='第一版')
            import_thread_payload(db, fixture)
            fixture['posts'][0]['content'] = '船，只'
            import_thread_payload(db, fixture, replace=False)
            self.assertEqual(len(search.search_hits(db, '第一', 10)[0]), 3)
            self.assertEqual(search.search_hits(db, '船，', 10)[0], [search.Hit(500, 500)])
            search.drop_thread(db, 500)
            self.assertEqual(search.search_hits(db, '船', 10)[0], [])
            self.assertEqual(search.get_backend(db).count(db), 0)

    def test_manticore_incremental_failure_and_recovery(self):
        self.enterContext(patch.object(settings, 'search_backend', 'manticore'))
        self.enterContext(patch.object(settings, 'manticore_index', 'archive_test'))
        db = self.isolated('external.db')
        calls = []
        ids = []
        fail = False

        def request(backend, path, **kwargs):
            self.assertEqual(backend.index, 'archive_test')
            calls.append(path)
            if path.startswith('/sql'):
                return [{}]
            if path == '/bulk':
                ids.extend(json.loads(line)['replace']['id'] for line in kwargs['content'].splitlines())
                return {'errors': fail}
            self.assertEqual(path, '/delete')
            return {'deleted': 0}

        self.enterContext(patch.object(search.ManticoreBackend, '_post', request))
        tid = 700
        fixture = payload(tid, [0] + [1] * 500)
        import_thread_payload(db, fixture)
        self.assertEqual(ids, list(range(tid, tid + 501)))
        self.assertEqual(calls.count('/bulk'), 2)
        ids.clear()
        calls.clear()
        delta = payload(tid, [0, 1], offsets=[0, 500])
        import_thread_payload(db, delta, replace=False)
        self.assertFalse(calls)
        delta['posts'][1]['content'] = '新内容'
        fail = True
        with self.assertLogs('xdnmb.importer', 'WARNING'):
            import_thread_payload(db, delta, replace=False)
        self.assertEqual(ids, [1200])
        self.assertNotIn('/delete', calls)
        self.assertIsNotNone(db.get(PendingIndex, tid))
        ids.clear()
        fail = False
        import_thread_payload(db, delta, replace=False)
        self.assertIn('/delete', calls)
        self.assertEqual(ids, list(range(tid, tid + 501)))
        self.assertIsNone(db.get(PendingIndex, tid))
        state = db.get(SearchIndex, search.index_key())
        state.staging = state.active
        db.commit()
        calls.clear()
        with self.assertRaisesRegex(RuntimeError, '在线索引'):
            search.rebuild_index(db)
        self.assertFalse(calls)
        state.active = 'another_index'
        db.commit()
        with self.assertRaises(ValueError):
            search.get_backend(db)
        self.assertFalse(calls)

    def test_overlapping_sse_snapshots_release_waiters_and_do_not_cache(self):
        waiting, running, release = Event(), Event(), Event()

        class Tracked(Future):
            def result(self, *args, **kwargs):
                waiting.set()
                return super().result(*args, **kwargs)

        def task_list(_db, _limit, _since, status, _ahead):
            if status == 'done':
                return []
            running.set()
            if not release.wait(5):
                raise TimeoutError
            raise RuntimeError('连接中断')

        def read(status=None):
            with SessionLocal() as db:
                db.execute(text('SELECT 1'))
                return downloads._snapshot(db, 50, None, status, False)

        with (
            patch.object(downloads, 'Future', Tracked),
            patch.object(downloads, '_tasks', side_effect=task_list) as tasks,
            ThreadPoolExecutor(2) as pool,
        ):
            head = pool.submit(read)
            try:
                self.assertTrue(running.wait(5))
                follower = pool.submit(read)
                self.assertTrue(waiting.wait(5))
                self.assertEqual(engine.pool.checkedout(), 1)
                self.assertEqual(read('done'), [])
            finally:
                release.set()
            for result in (head, follower):
                with self.assertRaisesRegex(RuntimeError, '连接中断'):
                    result.result(5)
            self.assertEqual(tasks.call_count, 2)
            self.assertEqual(read('done'), [])
            self.assertEqual(tasks.call_count, 3)
        self.assertFalse(downloads._inflight)

    def test_reparse_records_one_batch_and_can_repair_external_data(self):
        tid = 7000000
        with SessionLocal() as db:
            fixture = payload(tid, [0, 1, 2, 3])
            fixture['posts'][0]['isPo'] = False
            import_thread_payload(db, fixture)
            with statements() as sql:
                self.assertEqual(repair_post_flags(once=True), 0)
            self.assertFalse(any('FROM post WHERE' in q for q in sql))
            self.assertFalse(db.get(Post, (tid, tid)).is_po)
            db.commit()
            self.assertGreaterEqual(repair_post_flags(), 1)
            db.expire_all()
            self.assertTrue(db.get(Post, (tid, tid)).is_po)
            with (
                patch.object(
                    nmb_parse.HttpSession, 'get', side_effect=lambda url: page_html(tid, int(url.split('=')[-1]))
                ),
                patch('builtins.print'),
                statements() as sql,
            ):
                self.assertEqual(reparse(db, tid, '', 0, 2), 4)
            self.assertEqual(sum(stmt.startswith('UPDATE post_body') for stmt in sql), 1)
            self.assertIsNotNone(db.get(PendingIndex, tid))
            self.assertEqual(search.index_thread(db, tid), 4)
            self.assertIsNone(db.get(PendingIndex, tid))
            self.assertTrue(search.search_hits(db, '主楼', 10)[0])

    def test_reparse_bounds_futures_and_retries_only_failed_pages(self):
        tid = 7500000
        with SessionLocal() as db:
            import_thread_payload(db, payload(tid, range(7)))
            seen = []
            batches = []
            original = db.commit

            def get(url):
                number = int(url.split('=')[-1])
                seen.append(number)
                if number == 2 and seen.count(2) == 1:
                    raise nmb_parse.FetchError('本页暂不可用')
                # 第 5 页只有一条库中不存在的回复，旧正文应保留。
                return page_html(tid, 90 if number == 5 else number, total=6)

            def commit():
                if seen:
                    batches.append(len(seen))
                original()

            with (
                patch('scripts.reparse.PAGE_BATCH', 2),
                patch('scripts.reparse.ID_BATCH', 2),
                patch.object(nmb_parse.HttpSession, 'get', side_effect=get),
                patch.object(db, 'commit', side_effect=commit),
                patch('builtins.print'),
                statements() as sql,
            ):
                self.assertEqual(reparse(db, tid, '', 0, 1), 6)
            self.assertEqual(seen, [1, 2, 3, 4, 5, 6, 2])
            self.assertEqual(batches, [2, 4, 6, 7])
            reads = [s for s in sql if s.startswith('SELECT post_body.id, post_body.content')]
            self.assertTrue(reads)
            self.assertTrue(all('post_body.id IN' in s for s in reads))
            self.assertEqual(db.get(PostBody, (tid, tid + 2)).content, '回复')
            self.assertIn('水母探险', db.get(PostBody, (tid, tid + 5)).content)
            self.assertIsNone(db.get(PostBody, (tid, tid + 90)))
            self.assertIsNotNone(db.get(PendingIndex, tid))

    def test_query_follows_a_concurrent_manticore_switch_once(self):
        self.enterContext(patch.object(settings, 'search_backend', 'manticore'))
        self.enterContext(patch.object(settings, 'manticore_index', 'search_test'))
        db = self.isolated('rotation.db')
        active = 'search_test_build_abcdef012345'
        calls = []

        def request(backend, path, *, json_body):
            self.assertFalse(db.in_transaction())
            self.assertEqual(path, '/search')
            self.assertEqual(json_body['sort'], [{'_score': 'desc'}, {'post_id': 'desc'}])
            calls.append(backend.index)
            if backend.index == 'search_test':
                with Session(db.get_bind()) as other:
                    other.get(SearchIndex, search.index_key()).active = active
                    other.commit()
                return {'error': 'old table unavailable'}
            return {'hits': {'hits': [{'_source': {'thread_id': 10, 'post_id': 20}}]}}

        with patch.object(search.ManticoreBackend, '_post', request):
            self.assertEqual(search.search_hits(db, '海底', 1), ([search.Hit(10, 20)], False))
        self.assertEqual(calls, ['search_test', active])

    def test_rebuild_rechecks_for_writes_while_validating(self):
        db = self.isolated('concurrent.db')
        data = payload(700, text='日出')
        import_thread_payload(db, data)
        calls = []
        original = search.Fts5Backend.count

        def count(backend, session):
            result = original(backend, session)
            calls.append(result)
            if len(calls) == 1:
                with Session(db.get_bind(), expire_on_commit=False, autoflush=False) as other:
                    data['posts'][1]['content'] = '蓝色晨雾'
                    import_thread_payload(other, data, replace=False)
            return result

        with patch.object(search.Fts5Backend, 'count', count):
            self.assertEqual(search.rebuild_index(db), 4)
        self.assertEqual(calls, [4, 4])
        self.assertEqual(search.search_hits(db, '蓝色晨雾', 10)[0], [search.Hit(700, 701)])
        self.assertEqual(len(search.search_hits(db, '日出', 10)[0]), 3)

    def test_export_batches_and_releases_db_before_remote_images(self):
        tid = 8000000
        with SessionLocal() as db:
            import_thread_payload(db, payload(tid, [0] + [1] * 501, pictures=(0, 1, 501)))

        def remote(*_args, **_kwargs):
            self.assertEqual(engine.pool.checkedout(), 0)
            return b'picture'

        with (
            patch.object(nmb_parse, 'HttpSession') as client,
            patch.object(exporter, '_prepare_image', return_value=b'compressed'),
            patch.object(exporter, '_render', return_value=b'output') as render,
            statements() as sql,
        ):
            session = client.return_value.__enter__.return_value
            session.get_bytes.side_effect = remote
            response = self.client.get(f'/api/threads/{tid}/export?format=docx&images=true')
            response.raise_for_status()
        client.assert_called_once()
        self.assertEqual(session.get_bytes.call_count, 3)
        client.return_value.__exit__.assert_called_once()
        self.assertEqual(len(render.call_args.args[1]), 502)
        self.assertEqual(response.content, b'output')
        self.assertEqual(sum(q.startswith('SELECT') for q in sql), 4)
        self.assertFalse(any('count(' in q.lower() for q in sql))
        self.assertEqual(self.client.get(f'/api/threads/{tid + 5}/export').status_code, 404)

    def test_missing_fts_tables_use_limited_fallback_until_rebuilt(self):
        db = self.isolated('missing.db')
        import_thread_payload(db, payload(800, text='故园风雪'))
        for missing in ('post_fts', 'post_fts_chars'):
            db.execute(text(f'DROP TABLE {missing}'))
            db.commit()
            search.init_search(db)
            self.assertIsInstance(search.get_backend(db), search.LikeBackend)
            self.assertEqual(len(search.search_hits(db, '故园风雪', 10)[0]), 4)
            with patch.object(settings, 'search_fallback_max_posts', 0), self.assertRaises(search.ApiError) as caught:
                search.search_hits(db, '故园', 10)
            self.assertEqual(caught.exception.code, 'SEARCH_UNAVAILABLE')
            self.assertEqual(search.rebuild_index(db), 4)
            self.assertIsInstance(search.get_backend(db), search.Fts5Backend)
            self.assertEqual(len(search.search_hits(db, '故园', 10)[0]), 4)
