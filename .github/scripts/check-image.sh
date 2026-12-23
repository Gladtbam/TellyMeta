#!/usr/bin/env bash
# 启动刚构建的镜像并确认可用，只有通过后才会发布。
# 用法: check-image.sh <镜像> <sqlite|postgres|all>
#
# Telegram 连接由 tests/smoke_server.py 模拟，其余与正式运行相同：
# 数据库迁移、定时任务、HTTP 服务以及 Dockerfile 中的健康检查。
set -euo pipefail

image=$1
variant=$2
name="tellymeta-check-$variant"
network="$name-net"

cleanup() {
    docker rm -f "$name" "$name-db" >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
    echo "::error::镜像检查失败（$variant）: $1"
    docker logs "$name" 2>&1 | tail -n 80 || true
    docker inspect --format '{{json .State.Health}}' "$name" || true
    exit 1
}

docker network create "$network" >/dev/null

database_url=""
if [ "$variant" = "postgres" ]; then
    docker run -d --name "$name-db" --network "$network" \
        -e POSTGRES_PASSWORD=check -e POSTGRES_DB=tellymeta postgres:17-alpine >/dev/null
    # 初始化期间临时实例只监听本地套接字，因此通过 TCP 判断是否真正就绪
    for _ in $(seq 60); do
        docker exec "$name-db" pg_isready -q -h 127.0.0.1 -U postgres && break
        sleep 1
    done
    database_url="postgresql+asyncpg://postgres:check@$name-db:5432/tellymeta"
fi

# PostgreSQL 版检查未设置 PUID 的旧部署方式，其余检查以普通用户运行
expected_uid=0
user_options=()
if [ "$variant" != "postgres" ]; then
    expected_uid=1000
    user_options=(-e PUID=1000 -e PGID=1000)
fi

docker run -d --name "$name" "${user_options[@]}" --network "$network" -p 127.0.0.1::5080 \
    -v "$PWD/tests:/app/tests:ro" \
    -e telegram_api_id=1 \
    -e telegram_api_hash=check \
    -e telegram_bot_token=123:check \
    -e telegram_bot_name=@check_bot \
    -e telegram_chat_id=-1001 \
    -e telegram_webapp_url=https://check.example \
    -e database_url="$database_url" \
    "$image" python -m tests.smoke_server >/dev/null

for _ in $(seq 90); do
    health=$(docker inspect --format '{{.State.Health.Status}}' "$name")
    running=$(docker inspect --format '{{.State.Running}}' "$name")
    if [ "$health" = "healthy" ] || [ "$running" != "true" ]; then
        break
    fi
    sleep 2
done
[ "$running" = "true" ] || fail "程序启动后退出"
[ "$health" = "healthy" ] || fail "健康检查未通过，状态为 $health"

uid=$(docker exec "$name" awk '/^Uid:/ { print $2 }' /proc/1/status)
[ "$uid" = "$expected_uid" ] || fail "程序以用户 $uid 运行，应为 $expected_uid"

address=$(docker port "$name" 5080/tcp | head -n 1)
page=$(curl -fsS "http://$address/webapp/") || fail "小程序页面无法打开"
[[ "$page" == *'<div id="app"'* ]] || fail "小程序页面内容不正确"
docker exec "$name" mkvmerge --version || fail "缺少 mkvmerge"
docker exec "$name" python -m scripts.backup_db || fail "无法备份数据库"

docker stop --time 30 "$name" >/dev/null
code=$(docker inspect --format '{{.State.ExitCode}}' "$name")
[ "$code" = "0" ] || [ "$code" = "143" ] || fail "程序未能正常退出，退出码为 $code"

echo "镜像检查通过（$variant）"
