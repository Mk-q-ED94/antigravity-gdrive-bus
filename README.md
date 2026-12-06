# Antigravity 跨设备多项目组云盘总线（纯云端 API · 零依赖 · 免装桌面端）

专为 **Mac 多项目组 × Windows 多项目组** 跨机协同打造：
- **不装 Google Drive 桌面端**：纯走 Google Drive v3 与 Sheets v4 云端 REST API，不占本地同步盘空间。
- **100% Python 标准库零依赖**：无需 `pip install` 任何第三方包，无需折腾双机虚拟环境，Mac 自带 `python3` 与 Win 自带 `python` 解压即跑。
- **物理级防误删（单一 `drive.file` 非敏感权限）**：Google 服务端保证本工具**只能访问它自己创建的 `AntigravityBus` 目录与《跨端项目总控台》表格**，你云盘原有的任何文件对它完全不可见；且全库零删除调用，已读信件原子归档至 `done/`。
- **1~2 秒级零 Token 增量唤醒**：待命端通过 `drive.changes.list` 游标监听，没信时 **0 大模型 Token 消耗**，有信落地瞬间唤醒推理。
- **手机端 Google Sheets 群主控场 + 防死循环熔断**：内置 `RESOLVE` 终态禁回锁与默认 6 跳 `TTL_HOLD` 自动熔断；手机打开总控表把状态改成 `HOLD` 或填一句“群主批示”，两端立即听令。

## 3 分钟双机配置流程

### 1. 获取一次 Google Cloud Desktop OAuth 密钥

1. 打开 [Google Cloud Console](https://console.cloud.google.com/)，新建或选择一个个人项目。
2. 在 **APIs & Services -> Library** 启用 **Google Drive API** 与 **Google Sheets API**。
3. 在 **Google Auth Platform -> Clients** 点击 **Create Client**，应用类型选 **Desktop app**，下载 JSON 保存为 `client_secret.json`（若处于 Testing 状态，在 Audience -> Test users 添加你自己的邮箱即可）。

### 2. Mac 端一键初始化并导出 Win 配对包

将本文件夹放到 `~/.antigravity-bus`，直接用系统 `python3` 运行：

```bash
python3 ~/.antigravity-bus/init_bus.py \
  --client-secret ~/Downloads/client_secret.json \
  --export-bundle ./win_pair_bundle.zip
```

浏览器点一次确认授权后，终端会打印出你的 **《Antigravity 跨端项目总控台》Google Sheet 链接**（建议直接收藏到手机）。

### 3. Windows 端一键导入配对包

将代码放到 `C:\Users\<用户名>\.antigravity-bus`，并把 `win_pair_bundle.zip` 传过去执行：

```powershell
python $HOME\.antigravity-bus\init_bus.py --import-bundle .\win_pair_bundle.zip
```

（导入完成后可删除中转用的 `win_pair_bundle.zip`。）

### 4. 写入双机 Antigravity 全局配置

- 也可直接运行 `python3 ~/.antigravity-bus/init_bus.py --print-config` 打印当前机器实际路径的配置 JSON。
- **Mac**：将 `examples/mcp_config.mac.json` 合并入 `~/.gemini/config/mcp_config.json`（替换用户名路径）。
- **Windows**：将 `examples/mcp_config.win.json` 合并入 `%USERPROFILE%\.gemini\config\mcp_config.json`。
- **可选忙时提醒**：将 `examples/hooks.json` 合并入双机 `~/.gemini/config/hooks.json`（Windows 将 `python3 ~/.antigravity-bus/hook_check.py` 改为 `python C:\Users\你的用户名\.antigravity-bus\hook_check.py`）。

## 多项目组协作口令速查

1. **登记身份（每个项目目录首次说一句）**：
   > `用 bus_init_node 把当前项目登记为 mac-ui（或 win-cuda），写清你的模块职责`
2. **双窗口实时对讲联调**：
   - 先对配合方窗口说：`调 bus_standby 挂起待命，配合跨端联调`
   - 再对主控方窗口说：`调 bus_send 给 win-cuda 发工单核对接口，附带报错日志并开启 wait_reply 实时等它回信`
3. **离线留单与按需后台唤醒**：
   - 没开窗口的项目组收到信会自动留在云盘 `new/` 信箱并在手机总控表显示 `OPEN`；
   - 在常驻开机的 Win 上可后台挂着 `python wake_daemon.py --enable-cli-wake`：收到 `ASK_READONLY` 只读核查单时自动切目录拉起 CLI 查完回信；涉及改代码的 `TASK` 则保留信箱并弹通知提醒你。

## MCP 工具一览（8 个）

- `bus_init_node`：在工作区登记 `.agents/node.json` 并在云盘创建 `new/done` 收件箱。
- `bus_list_groups`：查看所有已登记项目组、Git 分支、未读工单数与总控表链接。
- `bus_send`：发送结构化工单（支持 >4MB 分块可恢复附件上传、SHA-256 校验、Git 锚点与 `wait_reply` 阻塞等回信）。
- `bus_standby`：通过 `drive.changes.list` 增量游标零 Token 挂起待命。
- `bus_check_inbox`：非阻塞查收未读工单并原子归档至 `done/`。
- `bus_pull_artifact`：按需下载大于 512KB 的大附件至 `.agents/peer_drops/<thread_id>/`。
- `bus_list_threads`：按状态（`OPEN` / `HOLD` / `RESOLVED` / `TTL_HOLD`）或项目组过滤总控台话题。
- `bus_thread_history`：查看指定话题的治理状态、群主批示及消息流转记录。

## 初始化诊断与独立 CLI (`bus_cli.py`)

```bash
# 诊断本地凭证权限 (0600)、云端目录及总控表连通性
python3 init_bus.py --doctor

# 仅导出配对包（已初始化环境下复用）
python3 init_bus.py --export-only --export-bundle ./win_pair_bundle.zip

# 独立 CLI 操作（均支持 --json 输出）
python3 bus_cli.py doctor
python3 bus_cli.py groups
python3 bus_cli.py threads --status OPEN
python3 bus_cli.py history --thread-id <thread_id>
python3 bus_cli.py set-status --thread-id <thread_id> --status HOLD --note "人工暂停"
```

## 运行零依赖自动化测试

```bash
python3 -m unittest discover -s tests -v
```
