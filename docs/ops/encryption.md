# 密钥加密

设置 `encryption_key` 后，以下内容会使用 [Fernet](https://cryptography.io/en/latest/fernet/) 加密保存在数据库中：

* 媒体服务器、Sonarr 与 Radarr 的 API Key
* qBittorrent 密码
* AI、TMDB 与 TVDB 的 API Key
* Webhook Token

未设置时仍以明文保存，并在启动时提示。

## 启用

生成主密钥，填入 `.env` 的 `encryption_key` 后重启，已有的明文会自动加密。

```bash
openssl rand -base64 32 | tr '+/' '-_'
```

> [!IMPORTANT]
> * 请另行备份主密钥，**不要与数据库备份放在一起**。主密钥丢失后无法恢复，只能重新填写全部 API Key。
> * 启用前生成的数据库备份仍是明文，确认运行正常后请删除数据目录 `backups` 中的旧备份。如果旧备份曾经外传，请到各服务重新生成 API Key。

加密只能防止数据库或备份单独泄露。服务器本身被入侵时，攻击者可以同时读取 `.env`；数据目录中的 `telegram.session` 也未加密，请妥善保管整个数据目录。

## 更换主密钥

将新密钥写在前面、旧密钥写在后面，以英文逗号分隔后重启，数据会自动改用新密钥加密：

```ini
encryption_key=新密钥,旧密钥
```

之后即可移除旧密钥，但恢复更换前的备份时仍需要它。

## 主密钥填错或缺失

程序会拒绝启动且不修改数据，填回正确的主密钥即可。

## 主密钥丢失

停止服务，填入新的主密钥，再执行以下命令清空无法解密的密钥。不加 `--yes` 时只列出受影响的项目。

::: code-group

```bash [Docker]
docker compose run --rm tellymeta python -m scripts.reset_secrets --yes
```

```bash [Python]
uv run python -m scripts.reset_secrets --yes
```

:::

启动后在小程序设置中重新填写 API Key，并把新的 Webhook 地址更新到各服务器。

## 迁移数据库与退回旧版本

* `scripts.migrate_db` 需要在相同的 `encryption_key` 下运行。
* 退回不支持加密的旧版本时，旧版本无法读取密文。请先停止服务，在当前版本中执行 `uv run alembic downgrade c6d7e8f9a0b1` 解密并还原表结构，再切换版本。使用 Docker 时改为 `docker compose run --rm tellymeta alembic downgrade c6d7e8f9a0b1`。
