"""cd backend && python -m unittest discover -s tests -v，网络仅用本地模拟。"""

import asyncio
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient
from reader_fixtures import data, page_html, password, payload
from sqlalchemy import event, select
from starlette.requests import Request

# isort: split
from app import worker
from app.db import SessionLocal, engine, managed_session
from app.errors import ApiError
from app.main import app
from app.models import DownloadTask, PendingCleanup, Thread
from app.routers import downloads
from app.services import auth, exporter, images, maintenance, nmb_parse, queue, search
from app.services.importer import import_thread_payload
from app.settings import settings


class ReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = cls.enterClassContext(TestClient(app))
        with SessionLocal() as db:
            auth.create_user(db, 'other', password)

    def setUp(self):
        self.login('admin')

    def login(self, username):
        response = self.client.post('/api/auth/login', json=dict(username=username, password=password))
        self.assertEqual(response.status_code, 200)
        return response.json()['userId']

    def submit(self, tid):
        with SessionLocal() as db:
            return queue.submit_task(db, tid, 'XD', None, 'admin').task_id

    def run_worker(self, task_id, result=None):
        with (
            SessionLocal() as db,
            patch.object(worker.cookie_service, 'decrypt_for_user', return_value=('fixture', 'test')),
            patch.object(worker.cookie_service, 'verify_cookie', return_value=(True, '')),
        ):
            if result is not None:
                with patch.object(nmb_parse, 'download_thread', return_value=result):
                    self.assertTrue(worker.run_once(db))
            else:
                self.assertTrue(worker.run_once(db))
        with SessionLocal() as db:
            return db.get(DownloadTask, task_id).status

    def test_incremental_counts_pages_tags_and_index(self):
        tid = 1000
        with SessionLocal() as db:
            import_thread_payload(db, payload(tid, [0, 1, 3], offsets=[0, 1, 3], pictures=[1]))
            self.assertEqual(queue.first_missing_page(db, tid, 3), 2)
        tag = {'tagType': 'CUSTOM_TAG', 'tagName': '推理'}
        self.client.put('/api/threads/1000/tags', json={'tags': [tag]}).raise_for_status()
        task = self.submit(tid)
        with patch.object(search, 'index_thread', wraps=search.index_thread) as index:
            self.assertEqual(
                self.run_worker(task, payload(tid, [0, 2, 3, 4, 4], offsets=[0, 2, 3, 4, 5], pictures=[4])), 'indexed'
            )
            index.assert_called_once()
        with SessionLocal() as db:
            thread = db.get(Thread, tid)
            self.assertEqual((thread.replies, thread.image_count, queue.first_missing_page(db, tid, 4)), (5, 2, 4))
        self.assertEqual(self.client.get('/api/threads/1000').json()['tags'][0]['tagName'], '推理')

    def test_incomplete_page_does_not_publish_partial_download(self):
        def get(url):
            page = int(url.split('page=')[1])
            return '<html>暂不可用</html>' if page == 2 else page_html(2000, page)

        for concurrency in (1, 3):
            with patch.object(nmb_parse.HttpSession, 'get', side_effect=get), self.assertRaises(nmb_parse.FetchError):
                nmb_parse.download_thread(2000, concurrency=concurrency, pause=0)
        with patch.object(nmb_parse.HttpSession, 'get', side_effect=get):
            self.assertEqual(self.run_worker(self.submit(2000)), 'failed')
        self.assertEqual(self.client.get('/api/threads/2000').status_code, 404)
        with patch.object(nmb_parse.HttpSession, 'get', side_effect=lambda url: page_html(2000, int(url[-1]))):
            self.assertEqual(self.run_worker(self.submit(2000)), 'indexed')
        self.assertEqual(self.client.get('/api/threads/2000/posts?page=2').json()['items'][0]['id'], 2002)

    def test_cancel_last_request_prevents_write(self):
        task = self.submit(3000)

        def cancel(_url):
            response = self.client.post(f'/api/downloads/{task}/cancel')
            self.assertEqual(response.json()['status'], 'cancelling')
            return page_html(3000, 1, 1)

        with patch.object(nmb_parse.HttpSession, 'get', side_effect=cancel):
            self.assertEqual(self.run_worker(task), 'cancelled')
        self.assertEqual(self.client.get('/api/threads/3000').status_code, 404)

    def test_write_failure_rolls_back_and_releases_slot(self):
        with SessionLocal() as db:
            import_thread_payload(db, payload(4000))
        duplicate = payload(4100)
        duplicate['posts'][1]['id'] = 4001
        old = self.submit(4100)
        self.assertEqual(self.run_worker(old, duplicate), 'write_failed')
        self.assertEqual(self.client.get('/api/threads/4100').status_code, 404)
        fresh = self.submit(4100)
        self.assertEqual(self.client.post(f'/api/downloads/{old}/retry').json()['code'], 'TASK_EXISTS')
        self.assertEqual(self.client.post(f'/api/downloads/{fresh}/cancel').json()['status'], 'cancelled')
        self.client.post(f'/api/downloads/{old}/retry').raise_for_status()
        self.assertEqual(self.run_worker(old, payload(4100)), 'indexed')

    def test_simultaneous_submission(self):
        gate = threading.Barrier(2)

        def submit(name):
            with SessionLocal() as db:
                event.listen(db, 'before_commit', lambda _db: gate.wait(timeout=5), once=True)
                try:
                    return queue.submit_task(db, 5000, 'XD', None, name).status
                except ApiError as exc:
                    return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(submit, ['a', 'b']), ['queued', 'TASK_EXISTS'])
        with SessionLocal() as db:
            task = db.scalars(select(DownloadTask).where(DownloadTask.thread_id == 5000)).one()
            queue.cancel_task(db, task.task_id)

    def test_image_queue_skips_cached_files_and_reports_failure(self):
        with SessionLocal() as db, patch.object(settings, 'images_enabled', True):
            import_thread_payload(db, payload(6000, pictures=(0, 1, 2)))
            images.local_path(6000, 6000, 'test.png').write_bytes(b'cached')
            self.assertEqual(images.count_pending_images(db, 6000, limit=1), 1)
            self.assertEqual(images.count_pending_images(db, 6000), 2)
            image_task = queue.enqueue_images(db, 6000, 'admin', 2)
            image_task.submitted_at -= 10
            db.commit()
            download = self.submit(6100)
            self.assertEqual(queue.ahead_positions(db)[download], 0)
            self.assertEqual(self.run_worker(download, payload(6100)), 'indexed')
            with patch.object(
                nmb_parse.HttpSession, 'get_bytes', side_effect=lambda url: b'image' if '6001' in url else b''
            ):
                self.assertEqual(self.run_worker(image_task.task_id), 'images_failed')
            self.assertEqual(images.count_pending_images(db, 6000), 1)

    def test_bookmarks_and_post_position(self):
        with SessionLocal() as db:
            import_thread_payload(db, payload(7000, [0] + [1] * 19 + [2] * 18))
        self.client.post('/api/bookmarks/7000/toggle').raise_for_status()
        query = '?bookmarkedOnly=true'
        self.assertEqual(self.client.get('/api/threads' + query).json()['total'], 1)
        self.assertEqual(self.client.get('/api/threads/7000/position' + query).json()['index'], 0)
        for post, only, expected_page, expected_po in (
            (7031, False, 7, False),
            (7031, True, 7, False),
            (7030, True, 3, True),
        ):
            q = f'?pagingMode=custom&pageSize=5&poOnly={only}'
            result = self.client.get(f'/api/posts/{post}/position' + q).json()
            self.assertEqual(result, dict(threadId=7000, page=expected_page, poOnly=expected_po))
        self.login('other')
        self.assertEqual(self.client.get('/api/threads' + query).json()['total'], 0)
        self.assertEqual(self.client.get('/api/threads/7000/position' + query).status_code, 404)

    def test_account_switch_rejects_stale_settings(self):
        uid = self.client.get('/api/auth/me').json()['userId']
        self.login('other')
        self.client.put('/api/settings', json={'blacklistThreads': [7010]}).raise_for_status()
        stale = self.client.put('/api/settings', json={'expectedUserId': uid, 'blacklistThreads': [7020]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(f'/api/settings?expectedUserId={uid}').status_code, 409)
        response = self.client.put('/api/settings', json={'theme': 'light'})
        self.assertEqual(response.json()['blacklistThreads'], [7010])

    def test_delete_and_retry_external_cleanup(self):
        with SessionLocal() as db:
            import_thread_payload(db, payload(8000, pictures=[1], text='北极星轨'))
        path = images.local_path(8000, 8001, 'test.png')
        path.write_bytes(b'image')
        self.assertEqual(self.client.get('/api/images/8000/8001').content, b'image')
        self.client.post('/api/bookmarks/8000/toggle').raise_for_status()
        self.client.post('/api/threads/8000/post-bookmarks/8001').raise_for_status()
        with (
            patch.object(search, 'drop_thread', side_effect=RuntimeError('模拟离线')),
            self.assertLogs(maintenance.__name__, level='ERROR'),
        ):
            self.assertEqual(self.client.delete('/api/threads/8000').status_code, 204)
        self.assertFalse(path.exists())
        self.assertEqual(self.client.get('/api/images/8000/8001').status_code, 404)
        self.assertNotIn(8000, [b['threadId'] for b in self.client.get('/api/bookmarks').json()])
        self.assertEqual(self.client.get('/api/post-bookmarks?threadId=8000').json(), [])
        with SessionLocal() as db:
            entry = db.get(PendingCleanup, 8000)
            entry.retry_at = 0
            db.commit()
            maintenance.retry_cleanup(db)
            self.assertIsNone(db.get(PendingCleanup, 8000))
            self.assertEqual(search.get_backend(db).search(db, '北极星轨'), [])

    def test_stream_does_not_hold_connections_or_survive_logout(self):
        async def exercise():
            request = Mock(
                spec=Request, cookies=dict(self.client.cookies), is_disconnected=AsyncMock(return_value=False)
            )
            response = await downloads.stream(request, 10, None, None, False)
            events = response.body_iterator
            self.assertIn('retry:', await anext(events))
            self.assertIn('event: tasks', await anext(events))
            self.assertEqual(engine.pool.checkedout(), 0)
            self.client.post('/api/auth/logout').raise_for_status()
            self.assertNotIn(settings.cookie_name, self.client.cookies)
            with self.assertRaises(StopAsyncIteration):
                await asyncio.wait_for(anext(events), timeout=2)

        with patch.object(downloads, 'TICK_IDLE', 0), patch.object(downloads, 'TICK_ACTIVE', 0):
            asyncio.run(exercise())
        self.assertEqual(self.client.get('/api/downloads/stream').status_code, 401)

    def test_restore_busy_invalid_and_live(self):
        self.client.post('/api/db/backup').raise_for_status()
        backup = maintenance.list_backups()[0].name
        with SessionLocal() as db:
            import_thread_payload(db, payload(9000))
        invalid = settings.backup_dir / 'app-invalid.db'
        invalid.write_bytes(b'invalid database')
        self.assertEqual(self.client.post('/api/db/restore', json={'name': invalid.name}).status_code, 400)
        with managed_session():
            busy = self.client.post('/api/db/restore', json={'name': backup})
            self.assertEqual((busy.status_code, busy.json()['code']), (409, 'DB_BUSY'))
        self.assertEqual(self.client.get('/api/threads/9000').status_code, 200)
        self.client.post('/api/db/restore', json={'name': backup}).raise_for_status()
        self.assertEqual(self.client.get('/api/threads/9000').status_code, 404)
        with closing(sqlite3.connect(data / 'test.db')) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_plain_text_export_and_schema_limits(self):
        text = '1 < 2 > 0，list<T>，A &amp; B'
        with SessionLocal() as db:
            import_thread_payload(db, payload(10000, [0], text=text))
            row = exporter._payload(exporter._posts(db, 10000))[0]
            self.assertEqual(exporter.nmb_export.html_to_plain_text(row['content']), text + ' 10000')
        for body in ({'threadId': 2**31}, {'threadId': 10000, 'title': '长' * 256}):
            self.assertEqual(self.client.post('/api/downloads', json=body).status_code, 422)

    def test_incremental_last_page_without_self_link(self):
        # 末页只有上一页的链接。正文内其他串的链接不能改变抓取范围。
        def get(url):
            if url.endswith('page=3'):
                return page_html(11000, 3, 2) + '<a href="/t/11001?page=300">其他串</a>'
            self.assertTrue(url.endswith('page=1'))
            return page_html(11000, 1)

        with patch.object(nmb_parse.HttpSession, 'get', side_effect=get) as request:
            result = nmb_parse.download_thread(11000, start_page=3, pause=0)
        self.assertEqual(request.call_count, 2)
        self.assertEqual([p['pageNum'] for p in result['posts']], [0, 1, 3])

    def test_running_image_does_not_block_a_new_download(self):
        started = threading.Event()
        release = threading.Event()
        completed = threading.Event()
        stop = threading.Event()

        def process(db, task):
            if task.kind == 'images':
                started.set()
                release.wait(5)
                queue.set_status(db, task.task_id, 'images_done')
            else:
                queue.set_status(db, task.task_id, 'indexed')
                completed.set()

        with SessionLocal() as db:
            queue.enqueue_images(db, 12000, 'admin', 1)
        with patch.object(worker, '_run_task', side_effect=process):
            runner = threading.Thread(target=worker.worker_loop, args=(stop, 0.02), daemon=True)
            runner.start()
            try:
                self.assertTrue(started.wait(5))
                self.submit(13000)
                self.assertTrue(completed.wait(2))
            finally:
                stop.set()
                release.set()
                runner.join(timeout=5)
            self.assertFalse(runner.is_alive())
