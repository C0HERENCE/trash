# 和平精英精彩集锦工具

自动拉取近期对局的精彩时刻，匹配 B 站直播回放并裁剪成 MP4 片段。内置独立登录/下载/合并/上传脚本。

当前版本额外支持：
- 直播回放包含多个码流时，自动按时间切分并拼接精彩片段
- 默认回查 186400 秒（约 52 小时）的战绩。对局匹配窗口会相对回放开始时间向前放宽 20 分钟，减少“开播前已在对局中”导致的漏检

## 快速开始

1. 安装 Python 3.10+（需要能在命令行执行 `py --version` 或 `python --version`）。
2. 确认项目自带的 `bin/ffmpeg.exe` 和 `bin/ffprobe.exe` 均存在。
3. 要自动投稿，先将 `bilibili/upload_template_sample.json` 复制为 `bilibili/upload_template.json`，填好 `cover_path` 和 `tags`。使用已有配置时请保留原文件。
4. 先做一次 B 站扫码登录：双击 `run_bili_login.bat`（会生成 `BiliLoginInfo.json` 并同步更新 `cookie.txt`）。
5. 双击 `run_all_in_one.bat`，在菜单里选择你要的动作（登录/下载/合并/上传/一条龙）。

脚本会自动创建/复用 `venv` 并安装依赖。`run_highlight_downloader.bat` 会启动本地服务并自动打开 `http://127.0.0.1:8000`。

## 登录相关

- 使用 `run_g4p_account_manager.bat` 添加微信或 QQ 账号，设置不重复的文件名后，用对应手机应用扫描本机终端二维码。已配置虚拟环境时也可运行 `venv\Scripts\python.exe g4p_account_manager.py qq` 或把 `qq` 换成 `wx`。
- 网页默认仅监听 `127.0.0.1`。在本机导出页点击“使用 QQ 登录”后，回到终端扫码确认。网页使用 `g4p_accounts/qq.txt`，请勿将此文件名用于微信。仅在明确需要其他监听地址时设置 `HIGHLIGHT_HOST`，QQ 登录入口仅供本机使用。
- 网页状态和战绩页优先使用 `g4p_accounts/` 中最近更新的有效账号，兼容旧版 `LoginInfo.txt`。导出仍会依次处理多个账号。请勿分享登录文件、二维码或运行日志。
- 只想单独登录/刷新登录信息：双击 `run_login_check.bat`。
- B 站登录信息会保存在 `BiliLoginInfo.json`，脚本会自动尝试刷新并同步 `cookie.txt`。
- 只想单独刷新/登录 B 站：双击 `run_bili_login.bat`。

## 输出文件

- 精彩片段：`clips/<live_key>/clip_<开始时间>_<时长>.mp4`
- 合并后成片：`clips/<live_key>/clips_all.mp4`
- 页面会列出最新导出结果。重新执行会检查已有片段的时长，完整片段会跳过，缺失或损坏的片段会重新下载。
- 可选用 `run_and_log.bat` 启动菜单，终端输出同步写入项目目录下的 `_allinone_run.log`。

## 常见问题

- **cookie.txt 未配置**：先运行 `run_bili_login.bat`，或检查是否仍是 `PUT_YOUR_BILIBILI_COOKIE_HERE`。
- **依赖安装失败**：确认网络可访问 PyPI 镜像，或手动 `pip install -r requirements.txt`。
- **片段为空**：确认回放时间段覆盖精彩时刻，可调整 `main.py` 中的 `RECORDING_TAB_MODES` 或 `QUERY_RANGE_SECONDS`。
- **上传失败 DNS 错误**：`getaddrinfo failed` 通常是 DNS/代理问题，先关闭代理或更换 DNS 再试。

## 进阶：手动运行

```powershell
cd D:\g4p_highlights
py -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

## 一条龙脚本

双击 `run_all_in_one.bat` 后，菜单可选：
- 登录（G4P + B 站）
- 下载剪辑
- 合并剪辑
- 上传
- 一条龙（登录 + 下载 + 合并 + 上传，仅最近 1 场直播）
- 一条龙 + 自动关机（仅最近 1 场直播）
- 一条龙（最近 N 场直播）
- 一条龙 + 自动关机（最近 N 场直播）
- 清理合并产物
- 本地视频（选项 10，自动匹配营地战绩、剪辑并投稿 B 站）

其中“最近 N 场直播”会在执行前提示输入数量，例如输入 `2` 表示最近两场直播都参与精彩片段生成、合并和上传。

上传线路故障时，会在提交稿件前尝试其他线路。如果已经开始提交但未收到回执，请先到创作中心确认结果，避免重复投稿。

### 回放自动加入合集

示例模板默认关闭自动归集。在 `bilibili/upload_template.json` 的 `replay_section` 中填写投稿账号 UID（`mid`）、合集 ID（`season_id`）、小节 ID（`section_id`）和小节名称（`title`），再将 `enabled` 设为 `true` 即可启用。

启用后，菜单 4 至 8 和 10 收到 B 站投稿回执后，会将日期标题的回放追加到指定小节，并按 BV 号核对结果。无需保持浏览器开启。

若提示归集未确认，保留已投稿的视频。审核通过后，在项目根目录运行以下命令即可单独补加。把 BV号 换成实际编号，末尾加 --check 可只检查。已经加入的稿件会跳过，其他合集或分组中的视频不会移动。

    venv\Scripts\python.exe -m bilibili.replay_section BV号

## 本地视频

双击 `run_all_in_one.bat`，输入 `10`，选择一段已经录完的原始视频。**选定后会自动投稿**，取消选择则返回菜单。无需 B 站直播回放。营地或 B 站登录失效时，按提示扫码。

- 优先读取录像里的直播时间，也可使用同目录、同名的 `.timing.json`。没有这两项时，尝试从文件名、上层文件夹、视频元数据或文件时间推算。转存导致时间丢失时，还会尝试用多次淘汰的间隔匹配近期战绩。请尽量保留原始录像和时间索引。
- 按录制时段匹配营地对局，用画面左上角的淘汰计数校准。击倒和淘汰保留前 12 秒、后 5 秒，合并重叠区间，向外对齐关键帧。无法可靠匹配时停止投稿。
- 在原片旁创建同名目录，保留 `clips_all.mp4`、分段视频、`淘汰时间对照.txt`、营地事件、剪辑记录和投稿回执。同名目录已有其他内容时，会另加文件指纹后缀。
- 沿用一键脚本的日期标题和 `bilibili/upload_template.json`。上传中断后，重新选择原片可复用校验通过的成片。若已提交但未收到回执，会先核对创作中心。已有回执或发现同名且时长相近的稿件时，不会再次投稿。

## 离线测试

在已安装依赖的环境运行 `python -m unittest discover -s tests -v`。测试使用临时文件和模拟响应，无需真实账号，不会投稿。

## 一键开播

双击 `run_one_key_live.bat` 启动一键开播脚本。

配置在 `alert_config.json`（模板 `alert_config.template.json`）的 `one_key_live` 节点：
- `exe_path`：直播姬程序路径（可空，优先从注册表查找）
- `exe_names`：直播姬可执行文件名列表
- `display_name_keywords`：注册表匹配关键词
- `window_title` / `window_class`：用于激活窗口
- `hotkey_send_method`：`scancode` / `vk`
- `delay_seconds`：激活窗口后等待再发送热键
- `pause_on_exit`：脚本结束是否暂停
- `post_live_programs`：开播后自动启动的程序列表

`post_live_programs` 示例：
```json
{
  "path": "C:/Path/To/App.exe",
  "args": ["--flag", "value"],
  "cwd": "C:/Path/To"
}
```

## 片段拼接（手动）

如果只想手动拼接某个直播回放目录：

```powershell
python concat_clips.py --dir clips/<live_key> --out clips_all.mp4 --strategy copy
```

## upload_template.json 字段说明

模板文件位置：`bilibili/upload_template.json`（标题与视频路径不在模板内填写，运行时输入）

- `tid`：分区 ID（默认 4，游戏区）
- `tags`：标签数组，如 `["游戏","FPS","直播"]`（最多 10 个）
- `cover_path`：封面本地路径（必填）
- `description`：默认简介（可空）
- `dynamic`：动态文案（可空）
- `original`：是否原创（默认 true）
- `no_reprint`：禁止转载（默认 false）
- `recreate`：允许二创（默认 false）
- `open_elec`：展示充电（默认 false）
- `up_selection_reply`：开启评论精选（默认 false）
- `up_close_danmu`：关闭弹幕（默认 false）
- `up_close_reply`：关闭评论（默认 false）
- `lossless_music`：无损音乐（默认 false）
- `dolby`：杜比音效（默认 false）
- `watermark`：水印（默认 false）
- `delay_time`：定时发布时间（时间戳秒，留空表示立即）

## alert_config 配置说明

提醒配置采用“模板 + 用户配置”两层：
- 模板：`alert_config.template.json`（提交到仓库）
- 用户配置：`alert_config.json`（已加入 `.gitignore`，不会提交）

使用方法：
1. 复制模板为用户配置：`alert_config.template.json` -> `alert_config.json`
2. 将 `enabled` 设为 `true`
3. 按需开启/填写各渠道凭据

可用事件：
- `upload_complete`：Bilibili 上传完成后提醒
- `all_in_one_complete`：一条龙完成后提醒

可用渠道：
- 企业微信机器人 `wecom_bot`
- 钉钉机器人 `dingtalk_bot`
- Bark `bark`
- Telegram 机器人 `telegram_bot`
- ntfy `ntfy`
