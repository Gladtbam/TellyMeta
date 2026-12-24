# 小程序入口

在 `@BotFather` 中选择你的机器人，进入 `Mini Apps` → `Main App`，把 `URL` 设为 `telegram_webapp_url` 加上 `/webapp/`，例如：

```text
https://telly.example.com/webapp/
```

`Menu Button` 可以填写同一个地址，设置后聊天输入框旁会显示打开按钮。

> [!TIP]
> 在群组内使用 `/info` 打开用户卡片依赖 `Main App`，请确保已正确设置。

旧版页面地址（如 `/webapp/miniapp.html`、`/webapp/settings.html`）会自动跳转到对应的新页面，已有的 BotFather 设置和历史消息中的按钮无需修改。

设置完成后，管理员可以在小程序的「系统设置」中 [添加服务器](/usage/servers)。群组创建者始终是管理员，其他管理员在「系统设置 → Bot 管理员」中开启。
