#!/usr/bin/env python3
"""建表 + 创建管理员账号。

不带参数时幂等：表已存在就只补建缺失的表。加 --reset 会先删掉所有表再重建（清空数据）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from app import models  # noqa: F401
from app.db import Base, SessionLocal, engine, init_db  # noqa: E402
from app.services import auth as auth_service  # noqa: E402
from app.settings import settings  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description='建表并创建管理员账号')
    parser.add_argument(
        '--repair-post-flags', action='store_true', help='外部导入旧数据后，强制重新校验所有楼层的 PO 标记'
    )
    parser.add_argument('--reset', action='store_true', help='先删掉所有表再重建（会清空数据）')
    args = parser.parse_args()

    if args.reset:
        if engine.dialect.name == 'sqlite':
            # 虚拟表不在 metadata 里，旧的目录索引和构建断点也要清掉。
            with engine.begin() as connection:
                for table in ('op_fts', 'post_fts', 'post_fts_chars', 'post_fts_build', 'post_fts_build_chars'):
                    connection.execute(text(f'DROP TABLE IF EXISTS {table}'))
        Base.metadata.drop_all(bind=engine)
    notes = init_db(repair_flags=args.repair_post_flags)
    print(f'✓ 建表完成：{engine.dialect.name}')
    for note in notes:
        print(f'✓ {note}')

    with SessionLocal() as db:
        created = auth_service.bootstrap(db)
    if created:
        source = (
            'THREAD_READER_ADMIN_PASSWORD 里的口令'
            if settings.admin_password != 'admin'
            else 'admin（默认口令，请尽快修改）'
        )
        print(f'✓ 创建账号：{", ".join(created)}｜admin 的口令：{source}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
