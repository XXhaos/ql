# 青龙签到脚本

本仓库提供三个每日签到任务与一个统一汇总推送任务（订阅白名单：`ithome_ql|nodeseek_ql|tg_bot_ql|checkin_push_ql`）：

- `ithome_ql.js`：IT之家签到（默认 `8 0 * * *`），读取 `ITHOME_USER_HASH`，结果上报至统一汇总队列。
- `nodeseek_ql.js`：NodeSeek 签到（默认 `8 0 * * *`），读取 `NODESEEK_DATA` 并调用同目录 `nodeseek_http.py`，结果上报至统一汇总队列，并在签到成功后联动清理 `@nodemaid_bot` 的签到未读消息。
- `tg_bot_ql.py`：Telegram 多机器人自动签到（默认 `8 0 * * *`，支持发送指令、复用/点击面板内联按钮、多模态视觉看图选按钮三种模式），签到成功后自动将对应机器人会话标为已读，并将结果上报至统一汇总队列。
- `checkin_push_ql.py`：签到汇总推送任务（默认 `9 0 * * *`），提供统一结果接收接口，自动等待所有运行中的签到任务结束后，按分类合并为**单条** Telegram 消息推送。

运行前需在青龙「依赖管理 → Python3」中安装依赖：

```text
curl_cffi==0.15.0
telethon==1.46.0
```

---

## 统一汇总推送与未读消息自动清理（`checkin_push_ql.py`）

### 1. 统一推送工作机制

- **定时批量汇总**：所有签到任务在 `00:08` 启动后不会各自单独发通知，而是通过 `checkin_push_ql.py` 写入本地汇总队列（`/ql/data/config/checkin_digest_state.json`，带文件排他锁并发保护）。`00:09` 启动的「签到汇总推送」会自动轮询等待所有仍在运行中的 `*_ql.*` 签到任务完成后，按分类（如 `🌐 社区与资讯`、`🤖 Telegram 机器人`）合并发送**一条** HTML 格式汇总通知。
- **顶部状态与未读清理自检展示**：通知最顶部同时展示**签到状态**（如 `全部成功（6/6）`）与**未读清理真实复核结果**（如 `✅ 全部已读（5/5 个机器人）`）。汇总脚本在发送前会逐一复核各关联机器人的实际 `unread_count` 是否归零；一旦未读清理失效（如会话过期或仍有残留未读），顶部标题会自动切换为 `⚠️ 异常` 并列出具体报错原因。
- **支持原路返回的机器人跳转链接**：通知中每个关联机器人（含 4 个 TG 签到机器人与 NodeSeek 对应的 `@nodemaid_bot`）均自动解析其数字 `user_id` 并渲染为 `tg://openmessage?user_id=<id>` 内部链接——规避了 Telegram 客户端点击普通 `@bot` 时默认销毁上一层会话栈的行为，点进目标机器人查看后按左上角返回箭头可直接回到「青龙面板」通知会话。
- **NodeSeek 结果以 `@nodemaid_bot` 为准复核**：NodeSeek 脚本若因请求超时、Cloudflare、后备浏览器不可用等「结果不确定」原因报告失败，签到请求可能其实已在服务端完成（例如脚本 `00:10:22` 报超时，`@nodemaid_bot` 于 `00:10:36` 才发来签到收益）。汇总脚本会在推送前轮询 `@nodemaid_bot`（默认最多等待 `300` 秒，可用环境变量 `NODESEEK_CONFIRM_WAIT` 调整）：只要收到今天 `00:00` 之后的签到收益通知，就将 NodeSeek 修正为 ✅ 并注明「已由 @nodemaid_bot 于 HH:MM:SS 确认签到成功」，同时将该通知标为已读；超时仍未收到则维持 ❌ 并注明已等待时长。账号过期类错误不等待，只即时查询一次；多账号时因无法区分归属而跳过复核。
- **手动运行自动触发**：在非 `00:08` 时段手动运行单个或多个签到任务时，上报接口会自动唤醒青龙的「签到汇总推送」任务完成合并推送，无需手动再去点推送任务。
- **崩溃兜底与回退保护**：若某个签到脚本异常崩溃未上报，汇总脚本会自动扫描近期失败日志并补入异常提醒；若统一队列写入异常（或临时设置 `CHECKIN_DIRECT_PUSH=1`），各脚本会自动回退为原有的青龙单独通知，确保不漏报。

### 2. 接入新签到脚本（统一上报接口）

后续新增任何语言的签到脚本，只需将 JSON 通过标准输入传给 `python3 checkin_push_ql.py --report`（Python 脚本也可直接 `import checkin_push_ql; checkin_push_ql.submit_report({...})`）：

```json
{
  "source": "custom_site",
  "category": "社区与资讯",
  "name": "站点名称",
  "order": 25,
  "status": "ok",
  "items": [
    {
      "status": "ok",
      "label": "站点名称",
      "detail": "签到成功，获得 10 积分"
    }
  ],
  "mark_read_bots": []
}
```

### 3. 自动标为已读机制（不删除消息）

- **直接交互的签到机器人**：`tg_bot_ql.py` 中每个签到成功的机器人会自动执行 `send_read_acknowledge` 清除未读角标（并在全部机器人跑完退出前再做一次兜底已读确认）；若某个机器人签到失败，则会保留其未读状态以便醒目排查。
- **NodeSeek 通知机器人（`@nodemaid_bot`）**：NodeSeek 签到成功后，`checkin_push_ql.py` 会在汇总阶段连接 Telegram 检查 `@nodemaid_bot`：
  - 自动等待刚到达的签到收益通知（`🍗` / `签到`）并将其标为已读；
  - **防漏看保护**：由于 `@nodemaid_bot` 同时承载论坛私信、帖子评论与 `@` 提醒，若检测到在签到通知之前还存在未读的私信/评论/互动提醒，默认会保留未读角标并在汇总末尾附带一行提示（若希望无论如何一律全部标为已读，可在青龙新增环境变量 `TG_READ_NODEMAID_FORCE=1`）。

---

## NodeSeek Cloudflare 后备

NodeSeek 对数据中心出口启用 Managed Challenge 时，仅轮换 User-Agent 或 TLS 指纹无法通过。`nodeseek_http.py` 平时继续使用轻量的 `curl_cffi`；遇到挑战后，将目标 API 请求交给青龙同一 Docker 网络中的真实 Camoufox 浏览器完成。挑战、延迟生成的 `fog` 工作量证明和签到发生在同一个浏览器上下文，避免跨 IP/指纹重放验证 Cookie 时再次被拒绝。签到成功后的账号资料与排行榜也在这一个浏览器会话中预取，不会重复挑战。

浏览器服务默认地址为 `http://nodeseek-browser:8191/nodeseek`，可用 `NODESEEK_BROWSER_URL` 覆盖。登录 Cookie 只通过青龙内部 Docker 网络的请求体传递，不会出现在命令行、任务输出或容器日志中。后备 API 只允许 NodeSeek 的签到、账号资料和排行榜三个固定路径，不能充当通用代理。

先在仓库目录构建受限后备镜像：

```sh
docker build -f Dockerfile.nodeseek-browser -t nodeseek-browser:1.0.0 .
```

再以仅容器内可访问的方式运行：

```sh
docker run -d \
  --name nodeseek-browser \
  --restart unless-stopped \
  --init \
  --pids-limit 512 \
  --network 1panel-network \
  --shm-size 512m \
  --memory 1g \
  nodeseek-browser:1.0.0
```

`--init` 用来回收浏览器退出后留下的子进程，PID 上限可防止异常情况下拖垮宿主机。镜像内置的健康检查只访问轻量的 OpenAPI 路由，不会周期性启动浏览器。不要为该服务映射公网端口。

---

## Telegram 多机器人自动签到（`tg_bot_ql.py`）

### 1. 环境变量说明

#### 基础凭证（必填，只需配置一次）

- `TG_SIGN_API_ID`：Telegram 官方 `https://my.telegram.org` 中的 `App api_id`
- `TG_SIGN_API_HASH`：对应的 `App api_hash`
- `TG_SIGN_SESSION`：`Telethon` 扫码登录导出的 `StringSession` 字符串（设备显示名为 `QingLong Checkin`，勿提交至代码仓库）

#### 多模态视觉接口（使用 `vision` 模式时配置，基于标准库调用，无需额外安装 Python 包）

- `TG_VISION_API_KEY`：OpenAI 兼容多模态接口的 API Key（启用 `vision` 模式的机器人时必填）
- `TG_VISION_API_BASE`：可选，默认 `https://open.bigmodel.cn/api/paas/v4`
- `TG_VISION_MODEL`：可选，默认 `glm-4v-flash`

#### 运行控制（可选）

- `TG_SIGN_JITTER_MAX`：启动前防风控随机延迟上限秒数，默认 `25`（在 `3 ~ 25` 秒间随机；设为 `0` 关闭延迟）
- `TG_SIGN_NO_JITTER`：设为 `1` 时跳过启动前随机延迟，便于手动调试
- `TG_READ_NODEMAID_FORCE`：设为 `1` 时强制将 `@nodemaid_bot` 所有未读消息一并标为已读（默认未开启，自动保护未读私信/评论不被误消）
- `NODESEEK_CONFIRM_WAIT`：NodeSeek 脚本报告不确定失败时，汇总脚本等待 `@nodemaid_bot` 今日签到通知的最长秒数，默认 `300`（设为 `0` 则只即时查询一次）

### 2. 机器人配置格式（`TG_SIGN_BOT`）

每个待签到机器人对应青龙「环境变量」中的**一条同名变量 `TG_SIGN_BOT`**，「备注」填写中文名称（推送汇总通知时直接展示备注名；单条变量值也支持多行，以 `#` 开头的行会被忽略）：

1. **直接发指令 / 文字签到（`text` 模式，支持别名 `cmd` / `command` / `文字` / `指令`）**
   - 格式：`@机器人用户名 | text | 发送内容 [| 可选二次点击按钮关键字]`（也可简写为两列 `@机器人用户名 | 发送内容`）
   - 示例：`@madowchat_bot | text | /qd`
   - 示例：`@HDHiveBot | text | /checkin`
2. **点面板内联按钮签到（`button` 模式，支持别名 `btn` / `click` / `按钮`）**
   - 格式：`@机器人用户名 | button | [兜底面板指令，默认 /start] | [按钮文字关键字，默认 签到]`
   - 示例：`@RosembyBot | button | /start | 签到`
   - 机制：优先扫描最近 50 条历史消息复用已有内联回调按钮（不刷屏，自动识别新消息回复、回调弹窗提示与原面板编辑）；仅在无历史面板或按钮失效时才发送兜底指令唤出新面板。
3. **多模态视觉看图选按钮签到（`vision` 模式，支持别名 `captcha` / `img` / `看图` / `图像`）**
   - 格式：`@机器人用户名 | vision | [触发指令，默认 /checkin] [| 可选前置入口按钮关键字]`
   - 示例（发指令直接出图）：`@某某Bot | vision | /checkin`
   - 示例（发指令出面板后先点前置按钮再出图）：`@某某Bot | vision | /start | 签到`
   - 机制：高频轮询获取图片与候选内联按钮（检测到「今日已签/已签到」状态直接跳过防误触，自动剔除「刷新/换一张/取消/关闭/返回/放弃」等控制按钮），调用 `TG_VISION_*` 接口选出匹配按钮并自动完成点击。

### 3. 日常增删改查（青龙网页后台直接操作）

日常维护无需修改代码或定时任务：
- **查看**：在青龙「环境变量」搜索 `TG_SIGN_BOT`；
- **新增**：新建一条名称为 `TG_SIGN_BOT` 的变量并保存，原有定时任务（`task XXhaos_ql_main/tg_bot_ql.py`，默认 `8 0 * * *`）下次执行会自动包含它并自动汇总至统一通知；
- **修改 / 暂停 / 删除**：直接在对应 `TG_SIGN_BOT` 行右侧点击「编辑」、「禁用」（临时停签，随时可重新启用）或「删除」。
