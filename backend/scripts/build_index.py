#!/usr/bin/env python3
"""重建全文检索索引（FTS5 或 Manticore）。"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import init_db, managed_session  # noqa: E402
from app.services import search as search_service  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--thread', type=int, help='只重建某个串')
    group.add_argument('--reset', action='store_true', help='放弃断点，重新构建临时索引。在线索引保留至校验通过')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    init_db()
    with managed_session() as db:
        if args.thread is not None:
            count = search_service.index_thread(db, args.thread)
            print(f'✓ No.{args.thread} 索引 {count} 楼')
            return 0
        count = search_service.rebuild_index(db, reset=args.reset)
    print(f'✓ 索引重建完成：{count} 楼')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
