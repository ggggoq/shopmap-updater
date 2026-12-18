# 关闭生命周期

## 当前验证状态

2026-12-15 已在当前 Windows 源码环境通过聚焦导入检查、`tests/test_close_lifecycle.py` 的 30 项检查及真实 Tk/Win32 冒烟，退出码均为 0。仅验证本需求，未运行全量套件、未构建或覆盖 exe、未上传 GitHub。现有发布包不包含这些源码修改。

## 外部命令归属与清理

- `owned_process.py` 用标准库 `ctypes + subprocess` 实现单次调用独占的匿名 Windows Job，设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`。根命令先 `CREATE_SUSPENDED`，用创建时保留的进程句柄入 Job，再确认主线程归属并恢复运行；入组失败时只终止仍挂起的根命令，不会先运行再补追踪。
- 已接入 `publish/mpau_runner.run_publish`、`publish/login.runtime_status/login/check`、`publish/platforms.ensure_douyin_copy` 的 ffmpeg，以及 `dws_client.run_process_tree`。保持既有输出、返回码和业务超时处理。非 Windows 回退 `subprocess.run`。
- 正常返回、超时或异常都检查并清理该 Job 中残留后代，通过 `JobObjectBasicAccountingInformation.ActiveProcesses == 0` 确认退出后才关闭 Job。根命令已退出但后代还占着输出管道时也会清理。完全退出请求本身不强停当前提交，仍等待其既有安全边界/超时。
- 清理失败抛出 `ProcessCleanupError`，保留归属句柄及错误、停止后续 GUI 工作；退出控制器继续显示“正在退出”，点击“重试后台清理”后再次确认。没有按进程名全局查杀，也不把独立用户浏览器加入 Job。旧 `kill_process_tree` 已无调用点，新封装不使用它。
- 直接 Patchright 路径在 `catalog.py`、`publish/platforms.py`、`publish/guanghe_lookup.py`、`shop_login.py`、`publish/doudian_hangche.py` 和 `publish/goods_resolver.py` 中补齐了独立 `try/finally`：创建上下文/页面失败仍关闭浏览器；关闭上下文抛错也执行浏览器关闭。相关异常路径以 mock 验证，未启动真实浏览器。
- `build_exe.py` 的 `HIDDEN` 已加入三个生命周期模块、`owned_process` 和 `publish.recheck`；本次只更新清单，未执行构建。

## 结构

- `lifecycle.py`：`Workers` 登记所有 GUI 操作线程；主线程关闭门禁与登记共用一把锁。退出请求只设置令牌，在显式安全边界检查。Tk 主线程仍持续处理事件，不同步等待工作线程或计划任务命令。
- `process_state.py`：协调文件位于 `%LOCALAPPDATA%\ShopMap\lifecycle\<用户+BASE_ID+MAIN_TABLE_ID哈希>`；便携副本共用本机同用户同表范围，避免共享工作目录上的跨机器串扰。OS 文件锁在进程退出/崩溃时释放。目录不可写时明确报错，不换目录绕开锁。
- `windows_tray.py`：标准库 `ctypes` 实现托盘。点击恢复窗口，右键打开关闭选项。Explorer 重启后重新添加图标；失败时恢复主窗口。
- `owned_process.py`：单次命令 Job 归属、后代退出确认、清理失败门禁和重试。
- `publish/recheck.py`：暂停标记阻止新复查，活跃锁保护当前复查。禁用计划任务后还检查该任务的实际运行实例，兼容尚未结束的旧版计划任务。正常 GUI 启动重新启用计划任务后才清除标记。

GUI 单实例检查在 CLI 分支之后。`--gui-run`、`--selftest`、导入/发布等显式 CLI 操作保持独立，不能借单实例门禁拦截它们。普通 CLI 发布不会解除 GUI 完全退出留下的复查暂停；`--install-tmall-recheck` 是显式重新启用入口。

## 安全边界

- 发布：当前平台的上传/提交/核验/回写作为一个完整操作；其结果返回并入结果队列后停止下一平台及下一行。
- 素材建行：停止后续提交组；已经提交的组仍独立读回行号并清理 pending 记录。
- 素材主图：当前上传取得回执后停止下一行。并行下载队列检查停止标记，已在下载的最多四个操作自然返回，父线程等其清理完成。
- AI 文案任务：按原有每组十行的受理边界停止，已经在平台受理的任务不撤销。
- 排期/正文保存：每组最多二十行，当前组完成写入与独立读回后停止下一组。
- 对照表：当前写入组及读回结束后停止下一组。目录抓取、预览图等只读操作在分页/款号边界停止。
- 登录、外部 CLI 和网络调用沿用已有超时；退出状态持续显示剩余操作，不以超时或用户浏览器名进行全局终止。
- 软件更新下载可在进度回调中清理临时文件后停止；进入安装重启前要求所有登记任务已结束。安装重启释放托盘与单实例锁，由原更新辅助进程等待旧程序退出后启动新版。

跨进程退出范围是本机本用户本表的 GUI 和光合复查。用户另行显式启动的发布/导入 CLI，以及另一台电脑的程序，不由此 GUI 强制结束。旧版本自行从命令行启动且没有新协议锁的复查无法通过锁追踪；旧版已注册计划任务的活跃实例由任务计划程序查询覆盖。

## 隔离验证

本机缺少 `openchamber-heavy`，用户本次已明确授权直接串行运行本需求检查。工作目录为 `shopmap-updater`，实际执行的保存日志入口为：

```powershell
..\.updater_venv\Scripts\python.exe tests/run_close_checks.py
..\.updater_venv\Scripts\python.exe tests/run_close_checks.py --smoke
```

其中启动的精确检查命令（日志记录为绝对路径）：

```powershell
..\.updater_venv\Scripts\python.exe -c "import shopmap.app, shopmap.launcher, shopmap.publish_gui; import shopmap.lifecycle, shopmap.process_state, shopmap.windows_tray, shopmap.owned_process; print('targeted imports OK')"
..\.updater_venv\Scripts\python.exe -m unittest -v tests/test_close_lifecycle.py
..\.updater_venv\Scripts\python.exe tests/smoke_close_windows.py
```

运行器保存 exact command、工作目录、时间、完整输出及退出码：

- `E:\Temp\opencode\shopmap-close-verification\unit.log`
- `E:\Temp\opencode\shopmap-close-verification\windows-smoke.log`

本次 30 项单元检查覆盖工作登记、安全边界、内容保存/排期跨组停止、导入读回、发布下一平台/行停止、复查暂停和等待、单实例、托盘失败、软件更新工作登记与重启门禁。所有计划任务和平台调用均 mock。

其中真实 Job 隔离测试启动受控本地 Python 根进程及其两级后代，同时另起一个独立 Python 进程。分别验证正常返回、超时和调用层异常后，后代句柄均进入退出状态、Job 活跃计数归零、独立进程仍存活；另验证入 Job 失败绝不执行命令、清理失败保留退出界面且重试后才退出。关键日志：

```text
Ran 30 tests
OK
JOB exception: child/grandchild exited; ActiveProcesses=0; external alive
JOB normal: child/grandchild exited; ActiveProcesses=0; external alive
JOB timeout: child/grandchild exited; ActiveProcesses=0; external alive
EXIT CODE 0
```

真实 Tk/Windows 冒烟仅创建空 Tk 根窗及实际主题关闭弹窗/托盘，不创建正常 `App`，不调用 `ensure_task`。已通过四档缩放（100/125/150/200%）控件边界、实际焦点、Escape/弹窗×/取消、默认回车、隐藏后批次继续、Win32 托盘消息恢复、第二进程唤回、退出保留当前结果且不启动下一条、活跃复查锁等待、外部进程不受影响及托盘创建失败恢复。

首轮单元检查发现两处测试夹具问题：SQLite 连接未显式关闭导致 Windows 临时目录删除失败；Job 计数归零到进程句柄进入 signaled 状态存在调度间隙。已关闭连接并对句柄做有上限的退出等待后重跑通过，失败记录保留在 `unit-attempt-1.log`。

静态交接命令：

```powershell
..\.updater_venv\Scripts\python.exe E:\Temp\opencode\shopmap-close-verification\static_settle.py
```

原文件修改前已备份，校验所有备份 SHA256 未变；`implementation.diff`、`changed-files.json` 和 `static-settle.log` 位于同一验证目录，逐 hunk 重建并核对最终文件哈希。

## 未覆盖边界

- 未真实上传/发布、未读写生产钉钉表、未操作生产计划任务或验证其实际权限。活跃复查以独立进程文件锁模拟。
- 未启动真实浏览器，未验证 mpau、ffmpeg、dws 或 Patchright 驱动崩溃的端到端行为；真实 Job 证据来自本地受控 Python 后代。直接库驱动未套独占 Job，不能把 mock 清理证据等同于所有浏览器异常均无残留。
- 未启动生产 GUI；仅隔离 Tk/Win32 窗口验证。缩放测试调整 Tk scaling，不等同于多显示器实际 DPI 切换；未实际重启 Explorer。
- 未运行全量套件或 `test_update_notice_layout`；本次软件更新验证限于工作登记及安装门禁，未执行真实下载、安装或重启。
- 未重建 exe、未构建安装包、未上传 GitHub；非 Windows 回退、其他 Windows 版本及冻结环境仍需目标环境验证。
- 浏览器安装命令仍沿用既有无超时行为；安全退出等待当前操作收尾，不承诺固定退出时限，也不承诺电脑关机/睡眠时继续。
