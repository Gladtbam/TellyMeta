# Nginx 反向代理

Telegram 只能打开 HTTPS 页面，且证书必须受信任，不能使用自签名证书。下面以 Nginx 为例，也可以使用 Nginx Proxy Manager 或 Caddy。

将 `bot.example.com` 换成 `telegram_webapp_url` 中的域名，并填写证书路径：

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name bot.example.com;
    return 301 https://$server_name$request_uri;
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name bot.example.com;

    ssl_certificate     /etc/letsencrypt/live/bot.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/bot.example.com/privkey.pem;

    # 与程序的上限一致，超过 4 MB 的请求由 Nginx 直接拒绝
    client_max_body_size 4m;

    location / {
        # Nginx 与 TellyMeta 在同一 Docker 网络内时，改为 http://tellymeta:5080
        proxy_pass http://127.0.0.1:5080;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # 只传递 Nginx 看到的真实地址，丢弃客户端自己填写的内容
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
    }
}
```

修改后检查并重新加载：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

* 不要为该站点添加 `X-Frame-Options` 或限制 `frame-ancestors` 的响应头，否则网页版 Telegram 无法打开小程序。
* 自己添加了 `Content-Security-Policy` 响应头，并启用了 [真人验证](/usage/verification#真人验证) 时，需要在 `script-src` 和 `frame-src` 中允许 `https://challenges.cloudflare.com`。
* 请使用独立的域名或子域名，不支持部署在子路径下。
* Emby、Sonarr 等的 Webhook 使用小程序中复制的 HTTPS 地址即可，不需要额外配置。

需要统计用户流量时，继续设置 [流量采集](/usage/traffic)。
