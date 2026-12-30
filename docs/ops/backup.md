# 备份与恢复

程序每天自动备份数据库，保存在数据目录的 `backups` 中。默认 04:00 执行，保留 7 天，可以在「系统设置 → 定时任务与备份」中修改，见[定时任务](./schedules)。备份失败时会发送运维告警。

SQLite 与 PostgreSQL 的备份都是可以独立使用的 SQLite 文件，不需要 `pg_dump`。

> [!IMPORTANT]
> 备份只包含数据库。请另外保存 `.env` 与 `encryption_key`，缺少主密钥时，备份中的 API Key 无法解密。

## 保存到另一块磁盘

备份默认与数据库在同一块磁盘上，磁盘损坏时会一起丢失。设置 `backup_copy_dir` 后，每次备份会再复制一份到该目录。

Docker 部署还需要在 `docker-compose.yaml` 中挂载：

```yaml
volumes:
  - /mnt/nas/tellymeta:/backup   # 并在 .env 中设置 backup_copy_dir=/backup
```

* 目录需要事先建好，并且必须与数据目录在不同的磁盘上。
* 目录不存在，或因磁盘未挂载而仍在原来的磁盘上时，不会复制，并发送运维告警。
* Docker 部署重新挂载磁盘后，需要重启容器才能识别。

## 立即备份

文件名带时间，不会覆盖每日备份，也不会顺带清理旧备份。

::: code-group

```bash [Docker]
docker compose exec tellymeta python -m scripts.backup_db
```

```bash [Python]
uv run python -m scripts.backup_db
```

:::

## 恢复 SQLite

1. 停止服务。
2. 删除数据目录中的 `tellymeta.db`、`tellymeta.db-wal` 与 `tellymeta.db-shm`。
3. 把备份复制为 `tellymeta.db`；有同名的 `-jobs.db` 备份时，同样复制为 `tellymeta-jobs.db`。
4. 启动服务。

使用 systemd 部署时，请以服务用户复制（如 `sudo -u emby cp …`），否则文件归 root 所有，程序无法写入。

## 恢复 PostgreSQL

停止服务后执行以下命令，数据库中的现有数据会被备份内容**覆盖**。

::: code-group

```bash [Docker]
# data/backups 中的备份在容器内位于 /var/lib/tellymeta/backups
docker compose run --rm tellymeta python -m scripts.migrate_db --source /var/lib/tellymeta/backups/<备份文件> --truncate
```

```bash [Python]
uv run python -m scripts.migrate_db --source <备份文件> --truncate
```

:::

* 较旧版本的备份会自动升级，备份文件本身不会改动。
* 尚未触发的一次性定时任务（如入群验证超时）不在备份中。
* 如果是为了退回旧版本，请先删除并重新创建空的数据库。
