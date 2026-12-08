# 青龙签到脚本

本仓库提供三个青龙签到任务（订阅白名单：`ithome_ql|nodeseek_ql|tg_bot_ql`）：

- `ithome_ql.js`：IT之家签到，读取 `ITHOME_USER_HASH`。
- `nodeseek_ql.js`：NodeSeek 签到，读取 `NODESEEK_DATA`，并调用同目录的 `nodeseek_http.py`。
- `tg_bot_ql.py`：Telegram 多机器人自动签到（支持发送指令与复用/点击内联按钮），读取 `TG_SIGN_API_ID`、`TG_SIGN_API_HASH`、`TG_SIGN_SESSION` 及多条 `TG_SIGN_BOT`。

运行前需在青龙「依赖管理 → Python3」中安装依赖：

```text
curl_cffi==0.15.0
telethon==1.46.0
```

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

脚本通知统一调用青龙系统通知；账号数据由浏览器扩展或青龙环境变量维护。

## Telegram 多机器人自动签到（`tg_bot_ql.py`）

### 1. 凭证环境变量

在青龙「环境变量」中配置以下 3 项（只需配置一次）：

- `TG_SIGN_API_ID`：Telegram 官方 `https://my.telegram.org` 中的 `App api_id`
- `TG_SIGN_API_HASH`：对应的 `App api_hash`
- `TG_SIGN_SESSION`：`Telethon` 扫码登录导出的 `StringSession` 字符串（设备显示名为 `QingLong Checkin`，勿提交至代码仓库）

### 2. 机器人增删改查（青龙网页后台直接操作）

每个待签到机器人对应青龙「环境变量」中的**一条同名变量 `TG_SIGN_BOT`**，「备注」填写中文名称（推送通知时直接展示备注名）：

- **直接发指令 / 文字签到（`text` 模式）**
  - 格式：`@机器人用户名 | text | 发送内容`
  - 示例：`@madowchat_bot | text | /qd`
  - 示例：`@HDHiveBot | text | /checkin`
- **点面板内联按钮签到（`button` 模式，优先复用历史面板按钮，缺失或失效时自动发送兜底指令重新唤出）**
  - 格式：`@机器人用户名 | button | 兜底面板指令 | 按钮文字关键字`
  - 示例：`@RosembyBot | button | /start | 签到`

日常维护无需修改代码：
- **查看**：在青龙「环境变量」搜索 `TG_SIGN_BOT`；
- **新增**：新建一条名称为 `TG_SIGN_BOT` 的变量并保存，原有定时任务（`task XXhaos_ql_main/tg_bot_ql.py`）下次执行会自动包含它；
- **修改 / 暂停 / 删除**：直接在对应 `TG_SIGN_BOT` 行右侧点击「编辑」、「禁用」（临时停签，随时可重新启用）或「删除」。
