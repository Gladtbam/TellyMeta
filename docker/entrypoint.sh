#!/bin/sh
# 以 PUID 与 PGID 指定的普通用户运行程序。
# 未设置 PUID，或已通过 user: 指定用户时，直接以容器的当前用户运行。
set -eu

if [ "$(id -u)" != 0 ]; then
    exec "$@"
fi
if [ -z "${PUID:-}" ]; then
    echo "提示：容器正以 root 运行，建议设置 PUID 与 PGID 改用普通用户，见 README" >&2
    exec "$@"
fi

PGID=${PGID:-$PUID}
case "$PUID$PGID" in
    *[!0-9]*)
        echo "PUID 与 PGID 必须是数字，当前为 PUID=$PUID PGID=$PGID" >&2
        exit 1
        ;;
esac

# 提前创建备份目录，避免首次手动备份（docker exec 以 root 执行）时归 root 所有
mkdir -p /var/lib/tellymeta/backups
find /var/lib/tellymeta /var/log/tellymeta \
    \( ! -user "$PUID" -o ! -group "$PGID" \) \
    -exec chown -h "$PUID:$PGID" {} + ||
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
