# 更新与回退

新版本启动时可能会升级数据库，而旧版本无法使用升级后的数据库。因此每次更新前都要备份，回退时也要连同备份一起恢复。

## Docker

### 更新

停止服务并备份整个数据目录，再更新。以下命令需要整段执行，任何一步失败都不会继续：

```bash
docker compose down &&
cp -a data "data.bak-$(date +%Y%m%d-%H%M%S)" &&
docker compose pull &&
docker compose up -d
```

每次更新都会留下一份 `data.bak-日期-时间`，确认新版本运行正常后可以删除较早的备份。

### 回退

1. 停止服务，把当前的 `data` 目录改名，再将更新前的备份复制为 `data`。请把 `data.bak-日期-时间` 换成实际的目录名：

   ```bash
   docker compose down &&
   mv data "data.failed-$(date +%Y%m%d-%H%M%S)" &&
   cp -a data.bak-日期-时间 data
   ```

2. 将 `docker-compose.yaml` 中的 `latest` 改为之前版本的 [固定标签](/guide/docker#镜像标签)。
3. 执行 `docker compose up -d`。更新之后产生的数据不会保留。

### 使用 PostgreSQL

数据库不在 `data` 目录中，需要另外备份与恢复：

* **更新**：停止服务之前，先执行以下命令，看到“备份完成”后再继续。

  ```bash
  docker compose exec tellymeta python -m scripts.backup_db
  ```

* **回退**：先**删除并重新创建空的数据库**，再换回旧版本，按 [备份与恢复](/ops/backup#恢复-postgresql) 导回。旧版本不认识升级后的表结构，不能直接覆盖原来的数据库。

> [!NOTE]
> 提示 `No module named scripts.backup_db` 说明当前版本还没有这个命令，这一次请改用 `pg_dump` 备份，回退时用 `psql` 或 `pg_restore` 导回。

## systemd

```bash
cd /opt/TellyMeta &&
sudo -u emby .venv/bin/python -m scripts.backup_db &&
sudo systemctl stop tellymeta &&
sudo git pull &&
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" sync --no-dev --extra sqlite &&
(cd web && sudo npm ci && sudo npm run build) &&
sudo systemctl start tellymeta
```

任何一步失败都不会继续执行。

> [!NOTE]
> 提示 `No module named scripts.backup_db` 说明当前版本还没有备份命令。这一次请先停止服务，复制整个数据目录（使用 PostgreSQL 时改用 `pg_dump`），再从 `sudo git pull` 开始执行。
