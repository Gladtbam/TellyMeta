#!/bin/sh
# 以 PUID 与 PGID 指定的普通用户运行程序。
# 未设置 PUID，或已通过 user: 指定用户时，直接以容器的当前用户运行。
set -eu

if [ "$(id -u)" != 0 ]; then
    exec "$@"
fi
if [ -z "${PUID:-}" ]; then
    echo "提示：容器正以 root 运行，建议设置 PUID 与 PGID 改用普通用户，见 https://gladtbam.github.io/TellyMeta/guide/docker" >&2
    exec "$@"
fi

PGID=${PGID:-$PUID}
case "$PUID$PGID" in
    *[!0-9]*)
        echo "PUID 与 PGID 必须是数字，当前为 PUID=$PUID PGID=$PGID" >&2
        exit 1
        ;;
esac

# 与程序的配置项一致，环境变量不区分大小写
data=${data_dir:-${DATA_DIR:-/var/lib/tellymeta}}
logs=${log_dir:-${LOG_DIR:-/var/log/tellymeta}}
# 提前创建备份目录，避免首次手动备份（docker exec 以 root 执行）时归 root 所有。
# 只处理本程序的文件：同一目录下可能还有 PostgreSQL 等其他程序的数据
fix_owner() {
    find "$@" \( ! -user "$PUID" -o ! -group "$PGID" \) -exec chown -h "$PUID:$PGID" {} +
}
# database_url 可以指定其他名称的 SQLite 文件，定时任务另存为同目录的 <名称>-jobs
fix_database_owner() {
    url=${database_url:-${DATABASE_URL:-}}
    case "$url" in
        sqlite*:////*) file=${url#*:///} ;;
        *) return 0 ;;
    esac
    file=${file%%\?*}
    [ -f "$file" ] || return 0
    stem=$(basename "${file%.*}")
    fix_owner "$(dirname "$file")" -maxdepth 1 ! -type d \
        \( -name "$(basename "$file")*" -o -name "$stem-jobs*" \)
}
mkdir -p "$data/backups" "$logs" &&
    fix_owner "$data" -maxdepth 1 \( -path "$data" -o ! -type d \
        \( -name 'tellymeta*' -o -name 'telegram.session*' \) \) &&
    fix_owner "$data/backups" "$logs" &&
    fix_database_owner ||
    echo "警告：无法修改数据或日志目录的归属，请确认用户 $PUID:$PGID 可以读写" >&2

# 保留 compose 中 group_add 指定的附加组，去掉 root 组
groups=$(id -G | tr ' ' '\n' | grep -vx 0 | paste -s -d , -)
if [ -n "$groups" ]; then
    set -- --groups "$groups" "$@"
else
    set -- --clear-groups "$@"
fi
export HOME=/tmp
exec setpriv --reuid "$PUID" --regid "$PGID" --no-new-privs "$@"
