# B 站扫码登录排查

手机确认成功后，如果程序仍然提示 `sessdata` 为空，请先确认运行的是项目虚拟环境里的脚本。

## 为什么会出现这个问题

部分版本的 `bilibili-api-python` 从跳转地址获取登录结果。如果服务端只在响应 Cookie 中返回相应字段，旧逻辑可能将不完整的登录状态写入文件，后续刷新和投稿都会失败。

`bilibili/bili_login.py` 保留 SDK 的二维码生成流程。扫码确认后优先使用响应 Cookie，兼容原有的跳转地址格式。未确认登录成功、二维码过期或缺少会话字段时，程序会提示重试，保留先前的登录文件。

## 如何确认修复

1. 在项目根目录运行 `venv\Scripts\python.exe -m bilibili.bili_login --force`，使用本人 B 站客户端扫码并确认。
2. 再运行 `venv\Scripts\python.exe -m bilibili.bili_login --no-open`，检查是否能够刷新登录并显示预期账号。
3. 若持续失败，请记录依赖版本和错误提示。不要分享二维码、完整链接、`BiliLoginInfo.json` 或 `cookie.txt`。

升级依赖时需重新核对扫码流程。当前实现会读取 SDK 的二维码标识，若 SDK 更新了接口，需同步调整。
