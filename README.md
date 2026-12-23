# Claude 中文汉化助手（ClaudeZh）

给 Claude Desktop（Windows MSIX 版）用的中文汉化小工具：**官方入口不变 + 更新后事件触发自动重新汉化 + 平时零常驻**。

## 下载

- 便携版（Windows x64）：[Releases v1.1.0](https://github.com/ningyue520/claude-zh/releases/tag/v1.1.0) → `ClaudeZh-portable-v1.1.0.zip`（解压后双击 `ClaudeZh.exe`）

## 成品位置

- 主程序：`D:\dsh\claude-zh\ClaudeZh\ClaudeZh.exe`（目录 `ClaudeZh\` 整体即绿色软件，`_internal` 是运行库，别拆开）
- 数据/状态/备份/日志：`D:\dsh\claude-zh\ClaudeZh\data\`
  - `state.json` 当前适配状态（版本、文件哈希、修改时间）
  - `backups\<版本>\` 官方原版三件套备份（`app.asar` / `ion-dist.asar` / `Claude.exe`）
  - `logs\engine.log` 引擎日志
  - `config.json` 自动补译配置（默认走本机 `http://127.0.0.1:3425/v1/messages`）
- 桌面快捷方式：
  - `Claude.lnk`（官方入口：`explorer.exe shell:AppsFolder\<PackageFamily>!Claude`）
  - `Claude 汉化助手.lnk`（打开图形界面）

## 使用方式

1. 双击「Claude 汉化助手」（会弹一次 UAC 请求管理员权限）。
2. 第一次：先退出 Claude，界面点「立即汉化 / 修复」，再点「开启自动汉化」。
3. 之后正常使用官方 Claude 图标（桌面 / 开始菜单 / 任务栏 / 搜索均可）。

### 更新后自动汉化的原理

- 注册了一个**事件触发**的计划任务 `ClaudeZh-AutoPatch`：
  - 只监听 `Microsoft-Windows-AppXDeploymentServer/Operational` 的 **Event ID 400**，且 `PackageDisplayName = Claude`（Claude 新版注册成功那一刻）。
  - 平时休眠：不轮询、不常驻、无进程、不占 CPU/内存。
- 事件触发后以最高权限静默运行 `ClaudeZh.exe --auto`：检测到版本变化 → 备份原版 → 合并内置词典 → 新英文自动送本地网关补译 → 探测新版结构 → 重建 asar 并同步 `Claude.exe` 哈希槽 → 校验 → 写入 → 退出。
- 不依赖外部"中文补丁安装器"；旧轮询任务 `ClaudeZhRepatch-Auto/Now` 已移除。

### 内置词库（`tm\`）

- `frontend-zh-CN.json` 52,358 条前端消息 ID 译文
- `desktop-zh-CN.json` + `desktop-extra-zh-CN.json` 桌面/壳层词条
- `dynamic-zh-CN.json` / `statsig-zh-CN.json` 动态词库
- `frontend-hardcoded-zh-CN.json` 4,159 条 JS 硬编码 UI 译文
- `text_cache.json` 14,939 条「英文原文 → 中文」文本缓存（已有 + 自动补译写回 `data\text_cache_user.json`）

### 新版结构自适应

- 语言词库：在 asar 树中按特征查找 `en-US.json`（不写死路径）
- 语言白名单：正则匹配 `["en-US","de-DE",...]` 自动追加 `"zh-CN"`
- `DisplayNames` 语言名补丁自动追加
- `Claude.exe` 哈希槽：由 asar 头哈希精确匹配替换（唯一性校验）
- 找不到锚点/词库时中止并回退官方原版，不会改坏文件

## 界面按钮

| 按钮 | 作用 |
|---|---|
| 立即汉化 / 修复 | 对当前 Claude 版本重新执行汉化（Claude 需已退出） |
| 开启自动汉化 | 汉化当前版本 + 注册事件触发任务 + 清理旧任务/快捷方式 |
| 关闭自动汉化 | 删除事件任务（已打好的汉化保留） |
| 恢复官方原版 | 用 `backups\<版本>` 还原三个官方文件并清除汉化状态 |
| 一键切断自动更新 / 恢复自动更新 | 一键禁止/恢复 Claude 桌面版自动更新（同时写入 Claude-3p 配置库 `disableAutoUpdates` 与系统策略 `HKCU\Software\Policies\Claude`；需完全退出并重开 Claude 生效） |
| 刷新状态 | 重新检测版本/汉化/任务状态 |
| 打开日志目录 | 打开 `data\logs` |

## 安全与回滚

- 只在新产物完整生成且校验通过（asar 头哈希、JSON 可解析、exe 哈希槽唯一命中）后才替换文件。
- 替换前自动备份官方原版；替换中任何异常都会立刻回滚原版。
- Claude 运行中不会写文件（手动操作会提示先退出；自动任务会等 Claude 退出，最多 300 秒）。
- 失败最坏结果 = 保持官方原版正常启动，原因写入 `data\logs\engine.log`。
- 数据目录放在 `ClaudeZh\data`（不是 `%LOCALAPPDATA%`），避免某些机器 `AppData\Local` 启用 EFS 加密后计划任务无法读取状态的问题。

## 卸载

1. 退出 Claude；打开「Claude 汉化助手」→ 点「关闭自动汉化」→ 点「恢复官方原版」。
2. 删除 `D:\dsh\claude-zh\ClaudeZh` 文件夹和桌面「Claude 汉化助手」快捷方式即可。

（命令行：`ClaudeZh.exe --unregister-task`、`ClaudeZh.exe --restore`）

## 源码与重新打包

- 源码：`D:\dsh\claude-zh\{main.py, gui.py, cli.py, tm\, zhcore\}`
- 重新打包（Python 3.12 + PyInstaller 6.22）：
  ```
  python -m PyInstaller --noconfirm --clean --onedir --noconsole --name ClaudeZh ^
    --icon "D:\dsh\claude-zh-tool\claude.ico" --add-data "D:\dsh\claude-zh\tm;tm" ^
    --distpath build\newdist --workpath build\onedir2 --specpath build main.py
  ```
  然后把 `build\newdist\ClaudeZh\ClaudeZh.exe` 与 `_internal\` 覆盖到 `ClaudeZh\`（保留 `data\`）。
  注意：必须用 `--onedir`；当前机器上 `--onefile` 解包会报 `Could not create temporary directory!`。
- CLI 参数：`--status` `--patch` `--auto` `--restore` `--register-task` `--unregister-task` `--cleanup-legacy` `--install` `--setup-elevated` `--disable-updates` `--enable-updates` `--update-status` `--no-translate` `--force`

## 已知限制

- 更新事件触发依赖 AppXDeploymentServer 日志；若事件被系统禁用/漏掉，打开助手点「立即汉化 / 修复」即可。
- 若 Claude 更新刚完成、自动任务还没跑完时抢先打开官方图标，该次会话可能看到英文界面；关掉重开即为中文（文件不会被改坏）。
- 自动补译依赖可访问的翻译网关（默认本机网关）；不可用时新文案保留英文，不影响其他词库和启动。