# V7-03 Task 3.2：独立 PostgreSQL 17 + pgvector 测试环境部署报告

## 最终门禁结论

**`ENVIRONMENT_READY = PASS`**

已按授权路线 A（使用 VM 本地已缓存镜像 `v201pt-candidate:1.5.1-vector2`，`pull_policy: never`）在 `192.168.150.101` 成功部署完全独立的临时测试 PostgreSQL 17.12 + `pgvector 0.8.7` 容器，完成全部六项环境验收以及本机 SSH 隧道、容器重启、数据卷持久性与隧道重连验证。原有业务环境、容器、卷、数据库及本机 `.env` 均 100% 保持原状。

---

## 1. VM 环境信息

- **目标主机**：`192.168.150.101`
- **操作系统**：`Ubuntu 26.04 LTS`（`VERSION_ID="26.04"`），内核 `7.0.0-48-generic`
- **CPU / 内存**：`2` 核；内存 `3.3Gi`（可用 `1.6Gi`），Swap `3.3Gi`
- **磁盘空间变化（`/dev/sda2` 总容量 `20G`）**：
  - 初始只读检查：`144M` 可用（`100%`）
  - 经授权清理系统冗余及 `sub2api` / `ccswitch` / `tlias` 后（部署前）：`2.5G` 可用（`87%`，`2,527,760 KB`）
  - 部署并完成全部验收与重启验证后：**`2.4G` 可用（`88%`）**（远高于 `1GB` 安全警戒线，仅新增约 `~100MB` 卷占用）

## 2. Docker 版本

- **Docker Engine**：`Docker version 29.6.2, build dfc4efb`
- **Docker Compose**：`Docker Compose version v5.3.1`

## 3. PostgreSQL 镜像版本及 Digest（路线 A：本地缓存零外网拉取）

- **镜像名称**：`v201pt-candidate:1.5.1-vector2`（`pull_policy: never`，未访问外部镜像仓库）
- **Image ID**：`sha256:748b51b8d45a51bc517424a9cd78aab4c8d268fe2155cca018b66f84c361ce85`
- **RepoDigest**：`v201pt-candidate@sha256:748b51b8d45a51bc517424a9cd78aab4c8d268fe2155cca018b66f84c361ce85`
- **镜像入口**：`Entrypoint=[docker-entrypoint.sh]`，Compose 显式启动 `command: ["postgres", "-c", "max_connections=100"]`
- **持久性参数实测**（SQL `pg_settings` 核验）：
  - `fsync = on`
  - `full_page_writes = on`
  - `synchronous_commit = on`
  - `wal_level = replica`
  - `max_connections = 100`

## 4. Container / Volume / Network 名称与目录

所有命名在创建前均已确认零冲突，与现有业务资源完全隔离：

- **独立部署目录**：`/opt/v7-03-disposable-pg17/`（`chmod 700`，属主 `white7:white7`）
  - Compose 文件：`/opt/v7-03-disposable-pg17/compose.yaml`（`chmod 600`）
  - 独立凭据文件：`/opt/v7-03-disposable-pg17/.credentials.env`（`chmod 600`，仅存随机生成的独立双账号密码，未写入仓库或本机 `.env`）
- **Compose Project**：`v703-disposable-pg17`
- **Container**：`v703-disposable-pg17`（`restart: unless-stopped`，健康检查 `pg_isready -U "$POSTGRES_USER" -d postgres`，状态 `Up ... (healthy)`）
- **Volume**：`v703_disposable_pg17_data`（持久化保留，未自动清理）
- **Network**：`v703_disposable_pg17_network`

## 5. 端口与 SSH 隧道配置

- **VM 监听地址**：严格绑定回环 `127.0.0.1:56433->5432/tcp`（经 `ss -lntp` 核验仅监听 `127.0.0.1:56433`，禁止 `0.0.0.0:5432` 与公网暴露）
- **本机 SSH 隧道命令**：
  ```powershell
  ssh -N -L 127.0.0.1:56433:127.0.0.1:56433 white7@192.168.150.101
  ```
- **本机脱敏环境变量配置说明**（请用户在本地会话安全读取 VM `/opt/v7-03-disposable-pg17/.credentials.env` 中的独立随机密码并注入，不写入项目 `.env`）：
  - `AGENT_DISPOSABLE_PG_ADMIN_URL=postgresql://v703_pg_admin:<REDACTED_ADMIN_PW>@127.0.0.1:56433/postgres`
  - `AGENT_DISPOSABLE_PG_RUNTIME_URL=postgresql://v703_pg_runtime:<REDACTED_RUNTIME_PW>@127.0.0.1:56433/postgres`

## 6. PostgreSQL 版本验证（检查 1：PASS）

- 实际 SQL `SELECT version();` 返回：
  `PostgreSQL 17.12 (Debian 17.12-1.pgdg12+1) on x86_64-pc-linux-gnu, compiled by gcc (Debian 12.2.0-14+deb12u1) 64-bit`
- 确认版本严格为 **PostgreSQL 17.12**。

## 7. pgvector 验证（检查 2：PASS）

- `pg_available_extensions` 核验：`name = vector`，`default_version = 0.8.7`。
- 在一次性探针库 `v703_t32_probe_47bacf3de2dc` 内实测执行 `CREATE EXTENSION vector;` 成功，`pg_extension` 确认安装版本为 **`0.8.7`**。
- 实测创建 `vector(3)` 字段并执行余弦距离 `<=>` 与 L2 距离 `<->` 查询：`a_updated|cos=0.0000|l2=0.0000`、`b|cos=1.0000|l2=1.4142`。

## 8. Admin 权限验证（检查 3：PASS）

- 角色名：`v703_pg_admin`（独立随机 32 位密码，未复用 `agent_bootstrap`/`agent_app`/`agent_test`）。
- `pg_roles` 核验：`rolsuper=true, rolcreatedb=true, rolcreaterole=true, rolbypassrls=true`（仅限此独立测试容器内）。
- 实测成功创建、连接并销毁独立探针库 `v703_t32_probe_47bacf3de2dc` 与重启持久性探针库 `v703_t32_persist_12032842c5`。

## 9. Runtime 最小权限验证（检查 4：PASS）

- 角色名：`v703_pg_runtime`（独立随机 32 位密码，与 Admin 密码不同）。
- `pg_roles` 核验：`rolsuper=false, rolcreatedb=false, rolcreaterole=false, rolbypassrls=false`。
- 实测在回收 `PUBLIC` 的 `public` schema `CREATE` 权限并仅授予目标库 `CONNECT`、`public` `USAGE` 及测试表 `probe_items` 的 `SELECT/INSERT/UPDATE/DELETE` + 序列 `USAGE/SELECT` 后，以 `v703_pg_runtime` 经 TCP 执行真实 SQL 验证：
  - `CREATE TABLE illegal_tbl (x int);` → **拒绝**（`ERROR: permission denied for schema public`）
  - `DROP TABLE probe_items;` → **拒绝**（`ERROR: must be owner of table probe_items`）
  - `ALTER TABLE probe_items ADD COLUMN extra text;` → **拒绝**（`ERROR: must be owner of table probe_items`）
  - `CREATE DATABASE illegal_db;` → **拒绝**（`ERROR: permission denied to create database`）
  - `INSERT`（2 行）、`UPDATE`（1 行）、`SELECT`（含 `<=>`/`<->` 向量查询）、`DELETE`（1 行，剩余 1 行）→ **全部成功**。

## 10. 数据库创建与销毁验证（检查 5：PASS）

- 探针库名称：`v703_t32_probe_47bacf3de2dc`（随机 UUID 后缀）。
- 完整流程均实测通过：创建数据库 → 连接并收口 `public` 权限 → 安装 `vector 0.8.7` → 建表并授权 → 以 `v703_pg_runtime` 验证 DDL 拒绝与 DML/向量操作 → 以 `v703_pg_admin` 删除数据库。
- 删除后 `pg_database`（非模板库）仅保留 `['postgres']`，零残留临时库。

## 11. 本机连接、重启恢复与隧道重连验证（PASS）

- **本机 SSH 隧道直连（隧道 #1）**：Windows 宿主建立 `127.0.0.1:56433 -> VM 127.0.0.1:56433` 后，通过项目 `.venv` 中 `psycopg` 实测连接：
  - `v703_pg_admin` 连接 `127.0.0.1:56433/postgres` 成功（`PostgreSQL 17.12`）；
  - `v703_pg_runtime` 连接 `127.0.0.1:56433/postgres` 成功。
- **容器重启与 Volume 持久性**：
  - 写入重启持久性标记库 `v703_t32_persist_12032842c5`（`persist_check('marker', 'survives_restart')`）并断开隧道 #1；
  - 执行 `docker compose -p v703-disposable-pg17 -f /opt/v7-03-disposable-pg17/compose.yaml restart`，4 秒内恢复 `Health=healthy`；
  - 重新建立本机 SSH 隧道 #2，重连 `127.0.0.1:56433`，成功读回 `survives_restart` 且 `v703_pg_runtime` 登录正常；随后清理探针库 `v703_t32_persist_12032842c5`，保留 `v703_disposable_pg17_data` 卷。

## 12. 业务环境隔离验证（检查 6：PASS）

- 新实例 `v703-disposable-pg17` 内不存在且全程未访问 `agent_demo` 与 `agent_demo_test`。
- 既有 8 个项目容器（`agent-engine-demo-db-postgres-1`、`codex-v202-af45a90441`、`pg1712-*`、`codex-pg1712restore-*`、`agent-engine-demo-db-postgres-1-pg176-*`）及既有卷（`agent-engine-demo-db_agent_pg17` 等）状态与数据 100% 保持原样。
- 本机项目 `.env`、`.env.example`、业务源码与冻结设计文档均未修改；所有密码均未写入仓库、报告或日志。

## 13. 尚未解决的问题与后续备注

1. **当前环境无阻断问题**，所有六项检查及本机隧道/重启恢复验证均已 `PASS`。
2. **SSH 免密便捷性提示**：当前 `white7@192.168.150.101` 尚未配置本机公钥免密；Task 3.2 测试期间建议由用户保持一条本机 SSH 隧道窗口（或将本机公钥加入 VM `authorized_keys`）并在测试进程环境中设置 `AGENT_DISPOSABLE_PG_ADMIN_URL` 与 `AGENT_DISPOSABLE_PG_RUNTIME_URL`。
3. **既有业务容器现状说明**：原有 `agent-engine-demo-db-postgres-1` 在本次部署前即处于 `Exited (255)`，本轮按保护原则未启动或改动它，与本次独立的 `v703-disposable-pg17` 完全隔离。
4. **未进入 Task 3.2 编码**：本轮仅完成测试环境部署与验收，未执行 Migration 012、未编写 Repository、未修改业务代码。
