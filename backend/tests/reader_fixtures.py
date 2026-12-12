"""测试独占临时 SQLite，必须先于 app 导入，忽略本地 .env 里的连接与账号配置。"""

import atexit
import os
import tempfile
from pathlib import Path

_tmp = tempfile.TemporaryDirectory(prefix='nmb-reader-test-')
atexit.register(_tmp.cleanup)
data = Path(_tmp.name)
password = 'TestAccount1234'
os.environ.update(
    THREAD_READER_DATA_DIR=str(data),
    THREAD_READER_DB_URL=f'sqlite:///{data / "test.db"}',
    THREAD_READER_SEARCH_BACKEND='fts5',
    THREAD_READER_ADMIN_PASSWORD=password,
    THREAD_READER_WORKER_ENABLED='false',
    THREAD_READER_IMAGES_ENABLED='false',
    THREAD_READER_FETCH_PAUSE='0',
    THREAD_READER_NMB_COOKIE='',
    THREAD_READER_SECRET_KEY='',
    THREAD_READER_COOKIE_SECURE='false',
)

from app.db import engine  # noqa: E402

if engine.url.database != str(data / 'test.db'):
    raise RuntimeError('请在独立进程中运行测试')
atexit.register(engine.dispose)


def payload(tid, pages=(0, 1, 2, 3), *, offsets=None, pictures=(), text='水母探险'):
    posts = []
    if offsets is None:
        offsets = range(len(pages))
    for i, page in zip(offsets, pages, strict=True):
        pic = f'https://example.invalid/{tid + i}.png' if i in pictures else None
        posts.append(
            dict(
                id=tid + i,
                pageNum=page,
                isPo=i % 3 == 0,
                cookie='Alpha' if i % 3 == 0 else 'Beta',
                content=f'{text} {tid + i}',
                img=pic,
                imgSource=pic,
            )
        )
    return {'thread': dict(threadId=tid, cookie='Alpha', pageCount=max(pages), replies=len(posts) - 1), 'posts': posts}


def page_html(tid, page, total=3):
    return (
        f'<a href="/t/{tid}?page={total}">末页</a>'
        f'<div data-threads-id="{tid}" class="h-threads-item uk-clearfix">'
        '<span class="h-threads-info-uid">ID:Alpha</span><div class="h-threads-content">主楼</div>'
        '<div class="h-threads-item-replies">'
        f'<div data-threads-id="{tid + page}" class="h-threads-item-reply">'
        '<span class="h-threads-info-uid">ID:Beta</span><div class="h-threads-content">回复</div>'
        '</div></div></div>'
    )
