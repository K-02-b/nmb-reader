#!/bin/sh
# 首次部署 / 重建索引用：建表 + 建管理员 + 把关系库里的内容推到检索引擎。
# 由 compose 的 init 服务调用：docker compose --profile init run --rm init
#
# 可反复执行。中断后自动续建，通过数量校验才切换在线索引。
set -e

echo "== 1/2 建表 + 管理员 =="
python scripts/init_db.py ${INIT_ARGS:-}

echo "== 2/2 重建检索索引（等检索引擎就绪，最多重试 20 次）=="
i=0
until python scripts/build_index.py; do
  i=$((i + 1))
  if [ "$i" -ge 20 ]; then
    echo "✗ 索引重建失败：请检查检索服务和磁盘。旧索引仍可使用，" >&2
    echo "  修好后单独重跑：make init-compose 或 make init-local" >&2
    exit 1
  fi
  echo "  …检索服务还没就绪，3 秒后重试（$i/20）"
  sleep 3
done
echo "✓ 初始化完成"
