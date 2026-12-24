# 流量采集

Nginx 把 Emby / Jellyfin 的访问日志以 JSON 格式通过 UDP 发给 TellyMeta，用来统计每个账号的流量。只有经过 Nginx 的播放才会被统计。

## 1. 开启采集

在「系统设置 → 流量采集与配额」中开启「采集流量」。监听地址默认为 `0.0.0.0:5140`：

* **Docker 部署**：保持 `0.0.0.0`，并在 `docker-compose.yaml` 中放开 `127.0.0.1:5140:5140/udp`。
* **Python 直接部署**：程序不验证日志来源，Nginx 在同一台机器时，请把监听地址改为 `127.0.0.1`。

> [!WARNING]
> 日志中包含用户的登录令牌，不要通过公网发送。

## 2. 定义日志格式

在 `http` 块中定义，例如保存为 `/etc/nginx/conf.d/tellymeta-log.conf`：

```nginx
# 站点对应的服务器 ID（见小程序的服务器设置），填写 server_name 中的第一个域名
# 没有列出的站点按后台填写的访问地址和对外地址自动匹配
map $server_name $tellymeta_server_id {
    default "";
    # emby.example.com     1;
    # jellyfin.example.com 2;
}

log_format tellymeta escape=json
    '{"timestamp":"$time_iso8601",'
    '"server_id":"$tellymeta_server_id",'
    '"http_ip":"$remote_addr",'
    '"method":"$request_method",'
    '"url":"$request_uri",'
    '"status":$status,'
    '"body_bytes_sent":$body_bytes_sent,'
    '"host":"$server_name",'
    '"http_range":"$http_range",'
    '"http_user_agent":"$http_user_agent",'
    '"http_x_emby_token":"$http_x_emby_token",'
    '"http_x_mediabrowser_token":"$http_x_mediabrowser_token",'
    '"http_x_emby_device_id":"$http_x_emby_device_id",'
    '"http_x_mediabrowser_device_id":"$http_x_mediabrowser_device_id",'
    '"http_authorization":"$http_authorization",'
    '"http_x_emby_authorization":"$http_x_emby_authorization"}';
```

> [!IMPORTANT]
> `host` 必须使用 `$server_name`。早期文档使用的 `$http_host` 由客户端填写，可以伪造域名绕过统计，请改用上面的写法。

## 3. 发送日志

在 Emby / Jellyfin 站点的 `server` 块中添加：

```nginx
access_log /var/log/nginx/access.log;
access_log syslog:server=127.0.0.1:5140,facility=local7,tag=tellymeta tellymeta;
```

请保留第一行：`server` 块中只要出现 `access_log`，就不再继承外层的设置，去掉后该站点不再写入日志文件。

修改后检查并重新加载：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

## 何时填写服务器 ID

* **域名无法自动匹配**：后台填写的访问地址和对外地址都不是这个域名时，需要在 `map` 中填写。
* **多台服务器共用一个域名**：在各自的 `location` 中用 `set $tellymeta_server_id 1;` 指定。

## 4. 设置配额

在每台媒体服务器的「功能」中开启「统计流量」，再设置每月配额、用量提醒、超出后是否自动停用，以及是否允许兑换流量包。
