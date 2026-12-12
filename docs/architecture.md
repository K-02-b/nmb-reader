# 架构：两个数据层，各司其职

一句话：**关系库是事实来源，检索引擎是可重建的派生索引。** 它们不是替代关系，
所以选型时不能放在一起比。

## 1. 两个层的职责边界

```text
                    ┌──────────────────────────────┐
   浏览器 ──────────▶│  FastAPI（api 容器）          │
   (SPA 由同一个      │  /api/*  鉴权/分页/写操作      │
    进程托管)         └───────┬──────────────┬───────┘
                              │              │
                 读写（唯一事实来源）      查询（派生索引）
                              │              │
                    ┌─────────▼──────┐  ┌────▼─────────────┐
                    │ 关系库          │  │ 检索引擎          │
                    │ SQLite/PG/MySQL │  │ FTS5 / Manticore │
                    │ 帖子/串/标签/   │  │ content 全文索引  │
                    │ 用户/书签/任务  │  │ (thread_id,post_id)│
                    └─────────▲──────┘  └────▲─────────────┘
                              │              │
                              │  写索引（可重放）
                    ┌─────────┴──────────────┴───────┐
                    │  worker（独立进程/容器）        │
                    │  抓取 → 入关系库 → 推索引 → 图片 │
                    └────────────────────────────────┘
```

| | 关系库 | 检索引擎 |
| --- | --- | --- |
| 存什么 | 帖子正文与元数据、串、标签、用户、书签/进度/黑名单、下载任务、日志 | 只有正文倒排索引 + `thread_id` / `post_id` 两个属性 |
| 是不是事实来源 | **是**（要备份） | 否（随时可从关系库重建） |
| 写入时机 | 下载入库、用户操作 | worker 推送变更楼层，或 `scripts/build_index.py` 分批重建 |
| 挂了会怎样 | 站点不可用 | 小库回退到 `LIKE`，大库的全文接口返回 503。阅读仍可用，写入后索引失败可重试 |

这条边界在代码里的体现：

- `app/services/search.py` 的 `SearchBackend` 协议只有三个方法：
  `search()`（回 id 对）、`index_thread()`、`drop_thread()`——全部只碰索引，不碰业务数据
- 下载任务先通过 `import_thread_payload(index=False)` 提交数据，再由 worker 调用一次 `search.index_thread()`。
  索引失败时任务进入 `index_failed`，已入库的楼层仍然可读。独立调用导入服务默认同步索引。
- 删除串时在同一事务登记 `pending_cleanup`。提交后清理图片与检索索引，清理失败由 worker 重试。
- Manticore 检索前先归还鉴权连接。失败时记录告警，最多检查上限加一条主键记录判断能否回退，避免额外全表计数。

## 2. 选型其实是「每层各选一个」

| 形态 | 关系库 | 检索引擎 |
| --- | --- | --- |
| 单机零依赖（默认） | SQLite | **FTS5**（trigram 和短词字符索引） |
| 生产容器化 | **PostgreSQL 16** | **Manticore** |
| 已有 MySQL 的团队 | MySQL 8 | Manticore |

注意 **FTS5 与 SQLite 绑定**：它是 SQLite 的虚拟表，换掉 SQLite 就没有它，
PostgreSQL 和 MySQL 生产部署需配合 Manticore。未配置或发生故障时，
仅在 `THREAD_READER_SEARCH_FALLBACK_MAX_POSTS` 允许的范围内使用 `LIKE`（默认 50,000 楼，0 关闭）。
大库返回 `503 SEARCH_UNAVAILABLE`，串内查询和目录检索仍可用。

### 目录与全文索引

- 目录按串首的标题、正文和标签匹配，不搜回复。PostgreSQL 只给串首建内置 GIN 字符数组索引，
  SQLite 用触发器维护串首 FTS5，MySQL 保留原有匹配条件。索引仅提供候选，最终由原始 `LIKE` 条件复核。
  关键词分页用窗口函数同时取得总数，越界空页才单独计数。
- SQLite 的 `post_fts` 保留长词 trigram 匹配，`post_fts_chars` 为短词提供逐字候选。
  两张表以楼号为 rowid，字符表还记录串号词元，避免为清理一串扫描整张表。
  SQLite 3.43 起新建的目录、长词与短词索引均使用可删除的无正文表。迁移包含此类表的数据库时，目标 SQLite 也需支持此功能。
- Manticore 新建的表只索引正文，保存串号、楼号，正文由关系库按命中楼号批量读出。
  不同服务实例应配置独立的索引名，避免共享同一张表。

### 增量和全量重建

常规导入按 500 楼分批写入。正文变化和 `pending_index` 在同一事务提交。
worker 仅替换正文有变化的楼层。上次同步中断时，下一次更新会先按整串修复，
只有完成相应版本的写入才清掉记录。全量覆盖串时先移除旧文档，避免残留已消失的楼层。

重建命令按楼号递增读取，每 5,000 楼在 `search_index` 保存一次断点。
同一库只运行一个重建任务。API 和 worker 在正文提交时登记 `rebuild_change`，
发布前重放修改和删除，再锁定状态行确认没有新的变更。数量不符或中断时，旧索引继续提供服务。
SQLite 用事务切换两张虚拟表，Manticore 由关系库记录当前表名，切换后再回收旧表。
手动改库、还原数据库或清空检索卷之后，请从头构建临时索引（`build_index.py --reset`）。
重建期间请暂停绕过应用直接写库的工具。

## 3. 一次下载的数据流

```text
用户提交申请（记录 submitted_by）→ download_task(queued)
  worker claim → downloading → nmb_parse.download_thread() 抓岛上各页
  → downloaded → writing → importer 写入关系库 → written
  → indexing → search.index_thread() 推倒排索引
  → 如有缺图则另排 images 任务 → indexed（可读、可搜、可导出）
  图片消费者独立执行 images_running → images_done / images_failed
```

失败态见 [`state-machine.md`](state-machine.md)。索引失败不影响已入库的数据——
重跑 `scripts/build_index.py` 即可修复。

入库时楼层上的派生标记也一并算好：`is_po` 按「显示 ID 与串首相同」判定，信息行里的
`(PO主)` 只是展示标记、只作提示。老库（早期版本或归档器写入的库）里 `is_po` 可能整片为
false。升级时 `init_db()` 会修正一次，并在同一事务记录完成状态。后续导入旧库后可用
`scripts/init_db.py --repair-post-flags` 强制重查，无需重新抓串。

## 4. 任务队列与状态

下载任务（`download_task`）存在关系库里：重启不丢任务，管理页与所有用户看到的状态
就是表里的状态。一个 worker 进程分别消费正文和图片，两类各自按提交时间和任务号排序。
新建或重试在同一事务占用 `task_slot` 的 `(thread_id, kind)` 唯一位置，任务到达终态时释放。
领取时条件更新 `status='queued'` 的任务，只有更新成功者会继续处理。部署时仍仅运行一个 worker 进程，启动时会重新排队被中断的任务。

下载任务按提交时间、任务号稳定排序。SSE 每轮逐个复核登录态，同一服务进程内查询条件完全相同且
正在并发执行的快照可共享一次任务查询。完成后立即释放，后续轮询重新读库。
比较任务字典后只序列化要发送的事件。

## 5. Cookie 归属

抓取需要登录 Cookie，而 Cookie 等同于账号身份，所以不做成全局配置：

```text
用户在前端「设置 → Cookie」粘贴或扫码导入
  → PUT /api/me/nmb-cookie（Fernet 加密 → user_cookie 表）
worker 领到任务
  → 按 download_task.submitted_by 找到提交者
  → 解密该用户的 Cookie（解不开就提示重新导入）
  → 没有则退回服务器级 THREAD_READER_NMB_COOKIE（仅自用实例）
```

- 接口只返回状态元信息，不返回明文；日志与任务消息里也不出现
- 主密钥来自 `THREAD_READER_SECRET_KEY`，留空则自动生成 `data/secret.key`（0600）
- A 的 Cookie 只用于 A 提交的任务
