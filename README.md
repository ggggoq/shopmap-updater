# 一键分发工具

跨平台内容分发的**全流程**工具：图形界面、进度条、双击即用，
适合运营同事在别的电脑上跑。

一个窗口三个页签，串起完整流程：

```
① 对照表自动更新  →  ② 素材批量导入  →  ③ 发布执行（点【发布选中的】即授权）
```

**③ 页签直接调 mpau 发布，不再经过钉钉表格里的「点击发布」按钮和后台轮询进程。**
表格仍然用来存内容（标题/正文/话题/AI 标注/定时），也仍然可选地把发布结果写回。

---

## 它解决什么

淘宝光合（淘宝）的商品ID是 12 位、抖音（抖店）的是 19 位，**两套体系，平台不提供映射**。
跨平台挂商品时，唯一能对上的键是**货号（商家编码）**。

但货号**不唯一**：实测同一个货号 `YF96464410` 对应两个抖音商品ID，而且两个商品标题一字不差，
只有 ID 和售价不同。所以「按货号自动猜」在原理上就不可能选对 —— 必须由人定一次。

这个工具的分工：

| 页签 | 做什么 |
|---|---|
| **① 对照表自动更新** | 抓抖店全部商品 + 读你的淘宝商品表 → 按货号联表 → **增量**维护「商品对应表」（只新增/只改自动行/永不删）|
| **② 素材批量导入** | 扫描素材文件夹 → 按文件名里的款号查对应表 → 写进分发主表：视频绝对路径、两个商品ID、抖店主图、AI 生成的标题/正文/话题 |
| **③ 发布执行** | 读主表 → 勾选行与目标平台 → 汇总确认 → 直接调 mpau 发布三个平台 → 逐行给结果和证据截图 |

**任何一环查不到商品，一律拒绝发布**，并在表里标 **【请更新商品对照表】**。

---

## 下载与使用

新电脑请到 [最新版 Release](https://github.com/ggggoq/shopmap-updater/releases/latest) 下载
`OneClickDistributorSetup.exe`。关闭旧程序后双击安装，再点【重新自检】。完整离线包自带
Chromium、dws、ffmpeg 和 mpau 运行环境；抖店和光合的账号仍需在目标电脑登录。

### 国内更新目录（可选）

只在办公室使用时，同一个 `update_mirror` 也接受 Windows UNC 路径，例如 JSON 配置项 `"update_mirror": "\\\\文件服务器\\软件更新"`。这种模式直接用当前 Windows 账号读共享目录中的 `latest.json` 和版本子目录，不访问 GitHub。普通员工只需读取权限，仅发布者应能更改该目录的文件。旧版需先手动安装一次带共享目录支持的版本。

在支持国内更新的客户端，把自有 HTTPS 下载目录填入 exe 旁 `settings.json` 的 `update_mirror` 字段（保留原有配置）。客户端优先从该目录检查版本和下载文件，网络不可用时尝试 GitHub；不配置则沿用 GitHub。目录允许客户端下载，写权限仅给发布者。

发布新版时，先把 GitHub Release 的两个原始 `.exe` 上传到 `<目录>/<原始标签>/`（例如 `v1.2.3/`），再把 GitHub API `https://api.github.com/repos/ggggoq/shopmap-updater/releases/latest` 返回的正式版本 JSON 上传为 `<目录>/latest.json`。确认清单里的 `tag_name` 是本次发布标签。不要改清单内的 GitHub 附件 URL 或 SHA-256。所有文件须支持直接 HTTPS GET，不需要客户端登录或网页跳转。

### 旧版单文件程序的手动配置

1. **装「千问办公」客户端**（提供读表格用的 `dws.exe`）。
   同一台电脑只能有一个钉钉登录态，切换账号用 `dws auth login` / `dws profile switch`。
   ⚠️ 必须是**带 `dws.cmd` 的版本**（v1.0.69+）：附件上传和 AI 生成这两个功能
   只在 shim 上有，老的 `dws.exe`（v1.0.60）没有。界面里的【环境自检】会验这一项。
2. **登录钉钉**：命令行执行 `dws auth login`，登录**有该表权限**的账号。
3. **打开 exe**。两个页签顶部都有「环境准备」按钮，先点【环境自检】看缺什么：

   | 自检项 | 缺了怎么办 |
   |---|---|
   | 钉钉登录 | 命令行 `dws auth login` |
   | 浏览器运行时 | 点【准备浏览器】下载（约 150MB，只需一次）|
   | 抖店登录态 | 点【登录抖店（扫码）】用手机 App 扫 |
   | dws shim | 装最新版「千问办公」，或把 `dws.cmd` 目录加进 PATH |
   | 淘宝源表 | ① 页签里点【选择文件…】挑一个 xlsx（要有「商家编码」列）|

### ① 对照表自动更新

选淘宝源表 → 【开始更新】。首次建议保持勾选「演练模式」先看报告，确认源表选对了再正式跑。

它会：
- 抓抖店全部商品（货号从商品属性里用正则提取，393/393 唯一命中）；
- 用货号联表，**只新增、只改自动匹配的行**；
- 同货号多候选（撞车）**不自动选**，列进「需人工指定」清单等你点一次；
- 人工指定过的行，源数据变了也**只提示不自动改**。

### ② 素材批量导入

选素材文件夹 → 【扫描文件夹】→ 勾选 → 【开始导入】。

靠**文件名里的款号**做桥：

```
KF95497432 (2).mp4  →  提取款号 KF95497432  →  查「商品对应表」→  淘宝ID + 抖音ID
```

所以命名约定要保持：**文件名以款号开头**（形如 `KF95497432 (2).mp4`）。

- **一个视频一行**（同款号多个切片就多行）；
- 抖店主图自动下载并上传到「图片」列 → AI 才能生成文案；
- AI 自动生成标题/正文/话题；
- **重复导入是安全的**：按「视频绝对路径」判断，已存在的行只**更新**（补商品ID/主图），不重复建行。
  所以「先导入 → 后补对应表 → 再跑一次」能自动补齐。

> **换一台电脑第一次用**：先看 ② 页签顶上的「**环境准备**」那一排 ——
> 【环境自检】会一行行告诉你缺什么，【登录抖店（扫码）】解决主图问题，
> 【准备浏览器】下载浏览器运行时（150MB，只需一次）。
> 少了这步，导入会跑完但**主图一行都传不上去**（抖店目录抓不到）。

### ③ 发布执行

点【读取主表待发布行】→ 清单里**点「发」列选中该行**，**点光合/抖音两列**切换这行发到哪些平台
→ 点【发布选中的】。

点下去之前，日志区会先打一份**发布汇总**（每行的目标平台 / 标题 / 商品ID / 声明）；
**点了「发布选中的」就是授权**，不再逐条弹窗确认。

发布完逐行给结果：**成功 / 失败 + 原因**，外加日志路径和证据截图路径。

| 开关 | 含义 |
|---|---|
| **演练模式（不真发）** | 默认**不勾** → 不勾就是真发布。勾上则只填表不提交 |
| **写回表格状态** | 默认开。关掉就只看界面结果，不动钉钉主表 |

各平台的实际动作：

- **淘宝光合**：全自动。mpau 传 `--dry-run` 时不提交；真发后回查「作品管理」按标题反查，回写作品ID。
- **抖音（抖店挂车）**：全自动，走抖店后台「挂车短视频」：选择商品 + 填小黄车标题 + 自主声明。
  真发后回查抖音创作者后台拿作品ID。
- **小红书**：**已封禁，程序一律不发**（2026-11-30 起改为人工发布）。
  封禁落在执行器层（`plan_for` / `execute_platform` 双重闸），GUI、命令行、
  旧的监听器三条路都进不去；界面上也没有小红书入口。
  主表的「小红书-发布状态」「小红书-失败原因」两列**程序不再写**，留给你手工发布时自己维护。

> **为什么封禁**：小红书 2026-03《关于打击AI托管运营账号的治理公告》把
> 「由工具自动发布笔记」列为治理对象，实测 11-25 那条被判「利用AI工具托管」后已不可见。
> 原先的折中是「脚本只填表、最后一下真人点」，现在直接全部人工发。

#### 光合 cookie 会过期

淘宝光合的会话令牌实测只活几天（`_m_h5_tk` 到期即失效）。过期后 mpau 只报一句
`Tmall cookie is missing or expired`，不看日志很难定位。

③ 页签顶上给了两个按钮：

- **【检查光合登录态】** → 跑 `mpau tmall check`，开一次浏览器约 10 秒，返回 valid/invalid；
- **【登录光合（扫码）】** → 跑 `mpau tmall login --headed`，开有头浏览器，你扫码即可。

【环境自检】里还会显示各平台 cookie 文件**多久之前更新**（超过几天就该重登了）。

### 发布的环境依赖（不在 exe 里）

exe 只带程序逻辑，下面这些必须先装好：

| 依赖 | 位置 | 说明 |
|---|---|---|
| mpau | `multi-platform-auto-upload\`（exe 的兄弟目录）| Node CLI，带各平台账号 cookie |
| 各平台 cookie | `multi-platform-auto-upload\cookies\<平台>_<账号>.json` | 光合/抖音各一份，过期要重登 |
| ffmpeg | `bin\ffmpeg.exe` | 视频超 20MB 时压 1080p 再传抖音 |
| 抖店登录态 | `data\shop_cookies\douyin_shop.json` | 抖店后台（挂车）用，② 页签【登录抖店（扫码）】生成 |
| 千问办公（dws） | 装在系统里 | 读表格；附件上传/AI 生成需要带 `dws.cmd` 的版本 |

路径可以在 exe 旁的 `settings.json` 里改（`mpau_dir` / `ffmpeg` / `main_table_id` …），
也可以用环境变量 `MPAU_DIR` / `DWS_EXE`。

**网络**：三平台必须直连国内。程序在调 mpau 时会摘掉 `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY`
并置 `NO_PROXY=*`；所有浏览器启动都带 `--no-proxy-server`，所以不依赖 Clash 的存活状态。

### 导入之后

1. 在主表填「定时发布」列（可选）。
   ⚠️ **不能填当天** —— 实测光合当天定时会被拒（时分选择器整列 `next-disabled`，值停在 00:00）；
   抖店还要求**至少提前 2 小时、14 天以内**。
2. 回到 **③ 发布执行** 页签，勾行、勾平台，点【发布选中的】。

---

## 命令行

```
OneClickDistributor.exe --selftest                          # 自检（结果写 exe 旁 selftest.log）
OneClickDistributor.exe --update "淘宝源表.xlsx" [--dry-run] # 只更新对照表
OneClickDistributor.exe --import-materials "<素材文件夹>" [--only 款号] [--dry-run] [--no-image] [--no-ai]
OneClickDistributor.exe --publish [--kh 款号] [--record recordId] [--platform tmall,douyin] [--limit N]
OneClickDistributor.exe --publish --confirm-public [--commit]   # ★真发布（默认演练）
OneClickDistributor.exe --gui-run --taobao "<源表.xlsx>" [--record recordId] [--platform ...] [--hang-dump 300]
```

`--publish` **默认是演练**（只填表不提交）；真发必须同时给 `--confirm-public`。
`--commit` 才写回表格。`--platform` 里写 `xiaohongshu` 会被自动剔除并提示（小红书已封禁）。

**`--gui-run` 是全流程演练模式**：在同一个 exe 里把 ①→②→③ 三个页签真实走一遍
（读表、扫抖店目录、导入素材、发布调度、控件刷新全跑），等价于人在 GUI 里点一遍，
但不需要人点、也不会误触发布。路径含空格要加引号（程序也会把被拆开的片段拼回来）。
`--hang-dump N` 会在挂起超过 N 秒时把线程栈写到 `hangdump.txt`（卡死时用来定位）。

窗口模式没有控制台，所以结果一律写到 **exe 同目录的 `selftest.log`**。

---

## 从源码构建

```bash
pip install -r requirements.txt
pip install pyinstaller
python build_exe.py            # 产物在 dist/
```

需要 Python 3.10–3.12。构建依赖 `patchright` 自带的 node 驱动（~94MB，打包后压缩进 exe）。

---

## 安全说明

- 本工具**不包含任何凭据**：没有 cookie、没有登录态、没有密码。
  抖店登录态是每台电脑自己扫码生成的，存在 exe 旁 `data/shop_cookies/` 下，已在 `.gitignore` 里排除。
- 仓库里的表 ID 是**表标识**，不是密钥；但它指向具体组织的具体数据。
  如果要开源，请换成自己的表，或把 `settings.json` 机制用起来。

---

## 目录结构

```
main.py                 顶层入口（冻结后的 exe 入口）
build_exe.py            PyInstaller 打包脚本
hooks/                  patchright 的 PyInstaller hook（驱动要靠它打进去）
shopmap/
  app.py                主窗口（Notebook 三个页签）
  gui.py                ① 对照表自动更新 面板
  importer_gui.py       ② 素材批量导入 面板
  publish_gui.py        ③ 发布执行 面板
  launcher.py           入口分发：GUI / --selftest / --update / --import-materials / --publish
  updater.py            对照表增量更新核心逻辑
  map_client.py         「商品对应表」读写
  material_importer.py  素材批量导入核心逻辑
  catalog.py            抖店商品目录抓取（只读）
  shop_login.py         抖店扫码登录
  dws_client.py         钉钉命令行封装
  settings.py           配置与路径
  publish/              发布内核
    executor.py         行级编排：查表 → 校验 → 执行 → 反查 → 写回
    platforms.py        各平台参数构造 + 发布后反查
    mpau_runner.py      调 mpau 并收日志
    login.py            mpau 账号登录/校验（cookie 刷新）
    guanghe_lookup.py   光合作品管理只读反查
    goods_resolver.py   抖店商品按名称+货号解析（闸2，默认关）
    doudian_hangche.py  抖店「挂车短视频」发布器
    rowstore.py         分发主表读写适配（写后独立读回核对）
```

---

## 踩过的坑（都在代码注释里）

- 抖店商品表是**虚拟列表**（只渲染视口内约 10 行），DOM 抓不全；
  正解是在页面内 `fetch` 列表接口逐页拿。
- 货号没有独立字段，藏在商品属性里，用「1~3 字母 + 6~9 数字」的正则提取。
- `patchright` 自带的 PyInstaller hook 文件名按 `playwright` 命名，对 `patchright` 不生效，
  必须自己补 hook + 显式 `--add-data` 带上 `node.exe`。
- dws 是 Go 程序，只认 `HTTP_PROXY` 环境变量；代理没起时会全部失败，程序里已强制直连。
- GitHub 的 Release 附件 **name 只接受 ASCII**（传中文名会被静默忽略、变成 `default.exe`），
  所以中文显示名走 label。
