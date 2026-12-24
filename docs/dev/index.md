# 开发与测试

欢迎提交 [Issue](https://github.com/Gladtbam/TellyMeta/issues) 或 Pull Request。

## 检查与测试

提交前可以在本地运行与发布流程相同的检查。测试使用独立的临时数据，不会读取 `.env`，也不会连接 Telegram 或媒体服务器：

```bash
uv sync --all-extras
uv run ruff check . && uv run ruff format --check . && uv run pyright
uv run pytest
```

* 自动整理代码格式：`uv run ruff format .`
* 默认只测试 SQLite。设置 `TEST_POSTGRES_URL=postgresql+psycopg://用户:密码@主机:5432/postgres` 后会同时测试 PostgreSQL，测试会自动创建并删除临时数据库。

## 小程序

源码在 `web/`，使用 Vue 3、TypeScript 与 Vite。

```bash
cd web
npm ci
npm run dev
```

* `npm run dev`：启动开发服务器，`/api` 请求会转发到本机 `5080` 端口。
* `npm run gen:api`：修改后端接口后，重新生成 `web/src/api/schema.d.ts` 中的类型。

## 文档

源码在 `docs/`，使用 VitePress。合入 `master` 后自动发布。

```bash
cd docs
npm ci
npm run dev
```

提交前运行 `npm run build`，页面之间有失效的链接时会构建失败。
