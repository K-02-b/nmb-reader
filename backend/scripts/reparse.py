#!/usr/bin/env python3
"""按当前解析规则重刷已入库的正文：重新抓一遍页面，只更新变化的 post_body.content。

抓取规则修好之后（例如换行处理），老数据的正文不会自己变，用这个脚本补齐。
跑完记得执行 `make build-index`：正文变了，全文索引要重建。
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select, update  # noqa: E402

from app.db import init_db, managed_session  # noqa: E402
from app.models import PendingIndex, Post, PostBody, Thread  # noqa: E402
from app.services.cookies import decrypt_for_user  # noqa: E402
from app.services.nmb_parse import BASE, FetchError, HttpSession, parse_page  # noqa: E402
from app.services.search import note_content_change


def page_count(db, thread_id: int) -> int:
    return int(db.scalar(select(func.max(Post.page_num)).where(Post.thread_id == thread_id)) or 1)


PAGE_BATCH = 50
ID_BATCH = 500


def _update_batch(db, thread_id: int, contents: dict[int, str]) -> int:
    """只比较本批抓到的楼号，保留未抓到的回复，忽略库中不存在的楼层。"""
    ids = list(contents)
    edits = []
    for start in range(0, len(ids), ID_BATCH):
        existing = db.execute(
            select(PostBody.id, PostBody.content).where(
                PostBody.thread_id == thread_id, PostBody.id.in_(ids[start : start + ID_BATCH])
            )
        )
        edits.extend(
            {'thread_id': thread_id, 'id': pid, 'content': contents[pid]}
            for pid, body in existing
            if body != contents[pid]
        )
    if edits:
        db.execute(update(PostBody), edits, execution_options={'synchronize_session': False})
        db.merge(PendingIndex(thread_id=thread_id, revision=uuid4().hex))
        note_content_change(db, thread_id)
    # 即使正文未变化，也要在下一轮网络请求前释放读事务。
    db.commit()
    if edits:
        db.expire_all()
    return len(edits)


def reparse(db, thread_id: int, cookie: str, pause: float, workers: int, from_page: int = 1, retries: int = 2) -> int:
    """重刷一个串的正文，返回改动的楼层数。抓失败的页会再补抓几轮。"""
    pages: range | list[int] = range(max(1, from_page), page_count(db, thread_id) + 1)
    db.commit()
    changed = 0

    with (
        HttpSession(cookie=cookie) as session,
        ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix='nmb-reparse') as pool,
    ):

        def fetch(number: int) -> list[dict]:
            time.sleep(pause)
            html = session.get(f'{BASE}/t/{thread_id}?page={number}')
            op, replies = parse_page(html, thread_id, number)
            return ([op] if op else []) + replies

        for round_no in range(1, retries + 2):
            failed: list[int] = []
            for start in range(0, len(pages), PAGE_BATCH):
                # Future 会保留解析结果。分批提交，避免在长串上同时持有整串新旧两份正文。
                batch = pages[start : start + PAGE_BATCH]
                futures = {number: pool.submit(fetch, number) for number in batch}
                contents: dict[int, str] = {}
                for number, future in futures.items():
                    try:
                        for post in future.result():
                            contents.setdefault(post['id'], post['content'])
                    except FetchError as exc:
                        failed.append(number)
                        print(f'  第 {number} 页抓取失败：{exc}')
                changed += _update_batch(db, thread_id, contents)
                print(f'  第 {round_no} 轮 {start + len(batch)}/{len(pages)} 页，累计更新 {changed} 楼')
            if not failed:
                break
            if round_no <= retries:
                print(f'  这一轮有 {len(failed)} 页没抓到，重试：{failed}')
            else:
                print(f'  仍有 {len(failed)} 页抓取失败：{failed}')
            pages = failed
    return changed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--thread', type=int, action='append', default=[], help='串号，可重复；省略 = 全部串')
    parser.add_argument('--user', default='admin', help='用哪个账号的 Cookie 抓取')
    parser.add_argument('--pause', type=float, default=1.0, help='每个抓取通道的间隔（秒）')
    parser.add_argument('--concurrency', type=int, default=4, help='并发通道数')
    parser.add_argument('--from-page', type=int, default=1, help='从第几页开始（上次抓失败的页可以补抓）')
    parser.add_argument('--retries', type=int, default=2, help='抓失败的页再补抓几轮')
    parser.add_argument('--dry-run', action='store_true', help='只列出要处理的串，不发请求')
    args = parser.parse_args()

    init_db()
    with managed_session() as db:
        if args.thread:
            existing = set(db.scalars(select(Thread.thread_id).where(Thread.thread_id.in_(args.thread))))
            targets = [tid for tid in args.thread if tid in existing]
        else:
            targets = list(db.scalars(select(Thread.thread_id).order_by(Thread.thread_id)))
        if not targets:
            print('没有需要处理的串')
            return 0
        print(f'待重刷 {len(targets)} 个串：{targets}')
        if args.dry_run:
            return 0

        cookie, _source = decrypt_for_user(db, args.user)
        if not cookie:
            print(f'账号 {args.user} 没有可用的 Cookie，先到「设置 → 账号与权限」导入')
            return 1

        total = 0
        for thread_id in targets:
            pages = page_count(db, thread_id)
            print(f'No.{thread_id}（{pages} 页）')
            total += reparse(db, thread_id, cookie, args.pause, args.concurrency, args.from_page, args.retries)

    print(f'完成：共更新 {total} 楼正文。正文变了，记得跑一次 make build-index 重建索引')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
