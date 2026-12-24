# 从 v1 升级到 v2

> [!CAUTION]
> 升级前请先停止服务，并备份整个数据目录。

## Docker 部署

容器内的数据与日志路径已经改变，升级前必须修改 `docker-compose.yaml` 中的挂载路径，否则无法读取旧的数据库与 Session 文件：

| | v1 | v2 |
| :--- | :--- | :--- |
| 数据 | `/app/data` | `/var/lib/tellymeta` |
| 日志 | `/app/logs` | `/var/log/tellymeta` |

## Python 直接部署

### 安装依赖

数据库驱动改为可选依赖。更新代码后不能再直接运行 `uv sync`，请按所用数据库指定 `--extra`，见 [安装依赖](/guide/python#_2-安装依赖)。

### 迁移数据目录

不再默认写入项目目录下的 `./data` 与 `./logs`，改用 [系统标准路径](/ops/storage#默认路径)。可以用内置脚本迁移：

```bash
uv run python -m scripts.migrate_dirs
```

使用 systemd 以特定用户（如 `jellyfin`）运行时，请**以同一用户**执行迁移，或在迁移后修正目录的所有者与权限，否则会出现目录位置不一致或数据库只读的错误。

也可以在 `.env` 中设置 `data_dir` 与 `log_dir`，继续使用旧目录。
