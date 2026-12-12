"""可选浏览器回归。先构建 frontend/dist，再从 backend 运行 unittest discover -s tests -p browser.py。"""

import os
import socket
import threading
import time
import unittest
from contextlib import contextmanager

import uvicorn
from PIL import Image
from playwright.sync_api import expect, sync_playwright
from reader_fixtures import password, payload

# isort: split
from app.db import SessionLocal
from app.main import app
from app.services import auth, images, threads
from app.services.importer import import_thread_payload
from app.settings import REPO_ROOT


@contextmanager
def serve():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError('测试服务启动失败')
                time.sleep(0.02)
            yield f'http://127.0.0.1:{sock.getsockname()[1]}'
        finally:
            server.should_exit = True
            thread.join(timeout=5)


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (REPO_ROOT / 'frontend' / 'dist' / 'index.html').is_file():
            raise RuntimeError('请先在 frontend 运行 npm run build')
        cls.url = cls.enterClassContext(serve())
        with SessionLocal() as db:
            auth.create_user(db, 'readerA', password)
            user = auth.create_user(db, 'readerB', password)
            for i in range(1, 16):
                pages = [0] + [j // 19 + 1 for j in range(44)] if i == 1 else [0, 1]
                import_thread_payload(db, payload(1000 * i, pages, pictures=[1] if i == 2 else []))
            threads.add_post_bookmark(db, user.user_id, 1000, 1031)
        Image.new('RGB', (2, 2)).save(images.local_path(2000, 2001, 'fixture.png'))
        pw = cls.enterClassContext(sync_playwright())
        cls.browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
        cls.addClassCleanup(cls.browser.close)

    def open(self, mobile=False, user='readerA'):
        context = self.browser.new_context(
            base_url=self.url,
            is_mobile=mobile,
            has_touch=mobile,
            viewport={'width': 390, 'height': 844} if mobile else {'width': 1440, 'height': 940},
        )
        self.addCleanup(context.close)
        result = context.request.post('/api/auth/login', data=dict(username=user, password=password))
        self.assertTrue(result.ok)
        page = context.new_page()
        page.set_default_timeout(5000)
        return page

    def test_switch_account(self):
        page = self.open(user='readerB')
        api = page.context.request
        api.put('/api/settings', data={'blacklistThreads': [11122]})
        api.post('/api/auth/logout')
        api.post('/api/auth/login', data=dict(username='readerA', password=password))
        api.put('/api/settings', data={'blacklistThreads': [33344]})
        page.goto('/home')
        page.locator('.thread-row').first.wait_for()
        with page.expect_response('**/api/auth/logout'):
            page.get_by_text('注销', exact=True).click()
        page.locator('#username').fill('readerB')
        page.locator('#password').fill(password)
        page.locator('.login-card .btn-primary').click()
        page.locator('a[href="/settings"]').click()
        page.get_by_text('黑名单', exact=True).click()
        expect(page.locator('.tag')).to_have_text(['No.11122×'])
        page.get_by_text('阅读外观', exact=True).first.click()
        with page.expect_response(lambda r: r.request.method == 'PUT' and r.url.endswith('/api/settings')):
            page.get_by_text('浅色', exact=True).click()
        self.assertEqual(api.get('/api/settings').json()['blacklistThreads'], [11122])

    def test_mobile_retry_then_skip_hidden_page(self):
        page = self.open(True)
        api = page.context.request
        ids = [row['threadId'] for row in api.get('/api/threads?pageSize=10').json()['items']]
        api.put('/api/settings', data={'blacklistThreads': ids})
        self.addCleanup(api.put, '/api/settings', data={'blacklistThreads': []})
        page.route('**/api/threads?*', lambda route: route.fulfill(status=503, json={'detail': '测试离线'}), times=1)
        page.goto('/m/home')
        page.get_by_role('button', name='重新加载').click()
        expect(page.locator('.m-thread')).to_have_count(5)
        expect(page.locator('.error-text')).to_have_count(0)

    def test_reader_paging_race_and_custom_jump(self):
        for mobile in [False, True]:
            with self.subTest(mobile=mobile):
                page = self.open(mobile)
                prefix = '/m' if mobile else ''
                api = page.context.request
                api.put('/api/settings', data={'pagingMode': 'island', 'pageSize': 20})
                paused = []
                page.route('**/api/threads/1000/posts?page=2&*', paused.append)
                page.goto(f'{prefix}/t/1000?page=1')
                page.locator('#p1000').wait_for()
                with page.expect_request('**/api/threads/1000/posts?page=2&*'):
                    page.get_by_role('button', name='下一页' if mobile else '2', exact=True).first.click()
                page.get_by_role('button', name='下一页' if mobile else '3', exact=True).first.click()
                page.locator('#p1040').wait_for()
                paused[0].continue_()
                # 让延后的请求有机会覆盖新页。
                page.wait_for_timeout(200)
                expect(page.locator('#p1040')).to_be_attached()
                api.put('/api/settings', data={'pagingMode': 'custom', 'pageSize': 5})
                page.goto(f'{prefix}/t/1000?post=1031&page=1')
                expect(page.locator('#p1031')).to_be_attached()
                expect(page).to_have_url(f'{self.url}{prefix}/t/1000?page=7')
                page.goto(f'{prefix}/t/2000?page=1')
                page.locator('#p2001').scroll_into_view_if_needed()
                page.wait_for_function('document.querySelector("#p2001 img")?.naturalWidth === 2')

    def test_bookmark_filter_and_multi_tag_input(self):
        for mobile in [False, True]:
            with self.subTest(mobile=mobile):
                page = self.open(mobile, 'readerB')
                api = page.context.request
                if not api.get('/api/bookmarks').json():
                    api.post('/api/bookmarks/1000/toggle')
                page.goto('/m/home' if mobile else '/home')
                rows = page.locator('.m-thread' if mobile else '.thread-row')
                rows.first.wait_for()
                page.get_by_role('button', name='筛选' if mobile else '目录筛选', exact=True).click()
                tags = page.locator('#filter-tags')
                tags.press_sequentially('推理,长团')
                expect(tags).to_have_value('推理,长团')
                tags.fill('')
                page.get_by_text('仅看我的收藏', exact=True).click()
                expect(rows).to_have_count(1)
                if mobile:
                    page.goto('/m/bookmarks')
                    expect(page.get_by_role('link', name='新标签页').first).to_have_attribute(
                        'href', '/m/t/1000?post=1031'
                    )

    def test_mobile_deep_jump_bounded_requests_and_retry(self):
        from urllib.parse import parse_qs, urlsplit

        page = self.open(True)
        api = page.context.request
        template = api.get('/api/threads?pageSize=10').json()['items'][0]
        calls = []

        def fetch(route):
            n = int(parse_qs(urlsplit(route.request.url).query)['page'][0])
            calls.append(n)
            if calls == [20000, 19999]:
                route.fulfill(status=503, json={'detail': '测试离线'})
                return
            items = [{**template, 'threadId': 200001 - 10 * (n - 1) - k} for k in range(1, 11)]
            route.fulfill(json={'page': n, 'pageSize': 10, 'total': 200000, 'items': items})

        page.route('**/api/threads?*', fetch)
        page.route('**/api/threads/1/position?*', lambda r: r.fulfill(json={'index': 199999, 'page': 20000}))
        page.goto('/m/home?thread=1')
        rows = page.locator('.m-thread')
        expect(rows).to_have_count(10)
        expect(rows.last).to_have_attribute('data-flip-id', '1')
        self.assertEqual(calls, [20000])
        page.get_by_role('button', name='加载上一页').click()
        page.get_by_role('button', name='重新加载').click()
        expect(rows).to_have_count(20)
        self.assertEqual(calls, [20000, 19999, 19999])
        for n in range(19998, 19993, -1):
            page.get_by_role('button', name='加载上一页').click()
            expect(rows.first).to_have_attribute('data-flip-id', str(200010 - 10 * n))
        expect(rows).to_have_count(50)
        page.get_by_role('button', name='回到首页').click()
        expect(rows.first).to_have_attribute('data-flip-id', '200000')
        self.assertEqual(calls[-1], 1)
        self.assertLessEqual(len(calls), 10)

        # 已点回首页，清空或调整关键词时不应再次定位 URL 里的旧串号。
        field = page.get_by_placeholder('搜标题 / 摘要 / 标签')
        for kw in ['甲', '乙']:
            with page.expect_request('**/api/threads?*'):
                field.fill(kw)
            expect(rows.first).to_have_attribute('data-flip-id', '200000')
            self.assertEqual(calls[-1], 1)

    def test_mobile_auto_load_stops_when_window_is_hidden(self):
        from urllib.parse import parse_qs, urlsplit

        page = self.open(True)
        api = page.context.request
        self.assertTrue(api.put('/api/settings', data={'blacklistCookies': ['Hidden']}).ok)
        self.addCleanup(api.put, '/api/settings', data={'blacklistCookies': []})
        template = api.get('/api/threads?pageSize=10').json()['items'][0]
        calls = []

        def fetch(route):
            n = int(parse_qs(urlsplit(route.request.url).query)['page'][0])
            calls.append(n)
            items = [
                {**template, 'threadId': 10 * n + k, 'cookie': 'Hidden' if n <= 5 else 'Visible'} for k in range(10)
            ]
            route.fulfill(json={'page': n, 'pageSize': 10, 'total': 200000, 'items': items})

        page.route('**/api/threads?*', fetch)
        page.goto('/m/home')
        button = page.get_by_role('button', name='继续加载')
        expect(button).to_be_visible()
        self.assertEqual(calls, [1, 2, 3, 4, 5])
        button.click()
        expect(page.locator('.m-thread')).to_have_count(10)
        self.assertEqual(calls, [1, 2, 3, 4, 5, 6])
