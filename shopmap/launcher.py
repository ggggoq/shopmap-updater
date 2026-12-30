"""程序入口（也是 exe 的入口）。

冻结成 exe 后：
- 数据/日志写在 exe 旁边（便携），目录不可写时退回 %LOCALAPPDATA%
- 缺浏览器运行时时，界面里的【准备浏览器】按钮会下载（也可以在这里预检并提示）
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import os
import sys
import subprocess
import traceback
from pathlib import Path

from . import __version__

BOOTSTRAP_MAX_BYTES = 512 * 1024
CRASH_LOG_KEEP = 20
HEADLESS_CLI_FLAGS = (
    "--headless",
    "--gui-run",
    "--selftest",
    "--recheck-tmall",
    "--install-tmall-recheck",
    "--apply-update",
    "--schedule-batch",
    "--update",
    "--import-materials",
    "--publish",
)


def _local_logs_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or str(Path.home()))
    return base / "ShopMap" / "logs"


def _truncate_utf8_tail(raw: bytes) -> bytes:
    """按 UTF-8 安全边界截断保留后半部，绝不把多字节中文拦腰截成非法 UTF-8 字节。"""
    half = raw[len(raw) // 2:]
    nl = half.find(b"\n")
    if nl >= 0:
        kept = half[nl + 1:]
    else:
        # 跳过开头可能落在多字节 UTF-8 续字节（10xxxxxx）上的残余字节
        idx = 0
        n = len(half)
        while idx < n and (half[idx] & 0xC0) == 0x80:
            idx += 1
        kept = half[idx:]
    return kept.decode("utf-8", errors="ignore").encode("utf-8")


def bootstrap_log(stage: str, *, mode: str = "gui", detail: str = "") -> Path | None:
    """记录极轻量启动里程碑到 %LOCALAPPDATA%\\ShopMap\\logs\\bootstrap.log（超 512KB 按 UTF-8 安全边界截断）。"""
    try:
        log_root = _local_logs_dir()
        log_root.mkdir(parents=True, exist_ok=True)
        path = log_root / "bootstrap.log"
        if path.is_file():
            try:
                if path.stat().st_size > BOOTSTRAP_MAX_BYTES:
                    raw = path.read_bytes()
                    path.write_bytes(_truncate_utf8_tail(raw))
            except OSError:
                pass
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        suffix = f" {detail}" if detail else ""
        line = f"{ts} pid={os.getpid()} v={__version__} mode={mode} stage={stage}{suffix}\n"
        with path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(line)
        return path
    except Exception:
        return None


def _is_headless_env(argv: list[str] | None = None) -> bool:
    if os.environ.get("SHOPMAP_HEADLESS") == "1":
        return True
    args = sys.argv if argv is None else argv
    if any(flag in args for flag in HEADLESS_CLI_FLAGS):
        return True
    try:
        from . import ui_mode
        if ui_mode.is_headless():
            return True
    except Exception:
        pass
    return False


def _show_win32_messagebox(
    title: str,
    text: str,
    flags: int = 0x10,
    *,
    argv: list[str] | None = None,
) -> bool:
    if os.name != "nt" or _is_headless_env(argv):
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT)
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(None, text, title, flags)
        return True
    except Exception:
        return False


def _prune_crash_logs(directory: Path, keep: int = CRASH_LOG_KEEP) -> None:
    try:
        files = sorted(
            directory.glob("crash_*.log"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for old in files[max(1, int(keep)):]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        pass


def _write_crash_file(title: str, text: str) -> Path | None:
    """先落盘带时间戳崩溃文件（优先工作区 logs/，同时兜底 %LOCALAPPDATA%\\ShopMap\\logs\\；各保留最近 20 份）。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"crash_{stamp}_{os.getpid()}"
    payload = (
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"版本：{__version__}\n"
        f"PID：{os.getpid()}\n"
        f"标题：{title}\n"
        f"{'-' * 60}\n"
        f"{text}\n"
    )
    dirs: list[Path] = []
    try:
        from .settings import log_dir
        dirs.append(log_dir())
    except Exception:
        pass
    dirs.append(_local_logs_dir())

    seen: set[str] = set()
    first_saved: Path | None = None
    for d in dirs:
        try:
            d.mkdir(parents=True, exist_ok=True)
            key = str(d.resolve()).lower()
        except Exception:
            continue
        if key in seen:
            continue
        seen.add(key)
        target = d / f"{base_name}.log"
        seq = 1
        while target.exists() and seq < 100:
            target = d / f"{base_name}_{seq}.log"
            seq += 1
        try:
            target.write_text(payload, encoding="utf-8", errors="replace")
            if first_saved is None:
                first_saved = target
            _prune_crash_logs(d, CRASH_LOG_KEEP)
        except Exception:
            continue
    return first_saved


def _fatal(title: str, text: str, *, argv: list[str] | None = None) -> None:
    saved = _write_crash_file(title, text)
    display = f"{text}\n\n崩溃日志已保存：{saved}" if saved is not None else text
    shown = _show_win32_messagebox(title, display, 0x10, argv=argv)
    if not shown:
        try:
            if sys.stderr is not None:
                sys.stderr.write(f"[{title}] {display}\n")
                sys.stderr.flush()
        except Exception:
            pass


def _selftest() -> int:
    """自检模式：验证冻结后的程序能不能真的干活。

    exe 是 windowed（无控制台），所以结果写进 exe 旁的 selftest.log，退出码表示成败。
    用法：商品对照表自动更新.exe --selftest
    """
    lines: list[str] = []

    def say(m: str) -> None:
        lines.append(m)
        try:
            from .settings import app_dir
            (app_dir() / "selftest.log").write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass

    try:
        from .settings import app_dir, chromium_path, dws_binary, log_dir, work_dir
        say(f"frozen = {getattr(sys, 'frozen', False)}")
        say(f"app_dir = {app_dir()}")
        say(f"work_dir = {work_dir()}")
        say(f"dws = {dws_binary()}")
        from . import dws_client as dws
        st = dws.auth_status()
        say(f"dws auth: authenticated={st.get('authenticated')} corp={st.get('corp_name')} user={st.get('user_name')}")
        from . import map_client as pmc
        say(f"商品对应表: {pmc.stats()}")
        from .settings import MAIN_TABLE_ID
        from . import dws_client as dws
        rows = dws.read_table_rows(MAIN_TABLE_ID)
        say(f"分发主表: 可读，记录数 = {len(rows)}")
        try:
            from . import material_importer as mi
            # auto_fetch=False：自检要快，不要在这里开浏览器抓目录
            pics = mi.catalog_pics(auto_fetch=False)
            say(f"抖店主图缓存: {len(pics)} 个款号")
            ok, msg = mi.shim_status()
            say(f"dws shim（附件上传/AI 生成）: {'可用 ' + msg if ok else '缺失 ' + msg}")
            # 预览窗缩略图（Pillow）：拿一个真实款号做一次，验证冻结版能出图
            from . import thumbs
            kh = sorted(pics)[0] if pics else ""
            t = thumbs.thumb(kh) if kh else None
            say(f"缩略图（预览窗用）: {'OK ' + str(t) if t else '失败（款号=' + (kh or '无') + '）'}")
        except Exception as exc:
            say(f"导入器检查失败: {exc}")
        say(f"chromium = {chromium_path()}")
        try:
            from .settings import douyin_shop_cookie, ffmpeg_exe, mpau_cookie
            from .publish.login import runtime_status
            from .publish.platforms import PLATFORM_ORDER
            ok, detail = runtime_status()
            say(f"mpau: ok={ok} {detail}")
            say(f"ffmpeg: {ffmpeg_exe()} exists={ffmpeg_exe().is_file()}")
            say(f"抖店登录态: {douyin_shop_cookie().is_file()}")
            for _p in PLATFORM_ORDER:
                _c = mpau_cookie(_p, "main")
                say(f"  {_p} cookie: {_c.is_file()}")
        except Exception as exc:
            say(f"发布环境检查失败: {exc}")
        if not chromium_path():
            say("❌ 没有浏览器运行时")
            rc = 3
        else:
            import asyncio
            from patchright.async_api import async_playwright

            async def probe():
                async with async_playwright() as p:
                    b = await p.chromium.launch(executable_path=chromium_path(), headless=True,
                                                args=["--no-proxy-server"])
                    pg = await (await b.new_context()).new_page()
                    await pg.goto("https://fxg.jinritemai.com/", wait_until="domcontentloaded", timeout=60000)
                    say(f"浏览器可用，页面标题 = {(await pg.title())[:60]}")
                    await b.close()

            asyncio.run(probe())
            say("✅ 浏览器驱动正常（node.exe 已打包）")
            rc = 0
    except Exception as exc:  # noqa: BLE001
        import traceback
        say(f"❌ {type(exc).__name__}: {exc}")
        say(traceback.format_exc()[-1500:])
        rc = 1
    finally:
        try:
            from .settings import app_dir, log_dir
            (app_dir() / "selftest.log").write_text("\n".join(lines), encoding="utf-8")
            (log_dir() / "selftest.log").write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass
    return rc


def _cli_update(argv: list[str]) -> int:
    """命令行更新模式（给没有 GUI 的场景用，也方便自动化）。

    商品对照表自动更新.exe --update "<淘宝源表.xlsx>" [--dry-run]

    路径含空格时（Windows 常见）要加引号；为防被拆开，
    这里把 --update 后面、下一个 -- 开关之前的参数全部拼回一个路径。
    """
    from .settings import app_dir
    try:
        i = argv.index("--update")
    except ValueError:
        i = -1
    parts: list[str] = []
    if i >= 0:
        for a in argv[i + 1:]:
            if a.startswith("--"):
                break
            parts.append(a)
    dry = "--dry-run" in argv
    out: list[str] = []

    def log(m: str) -> None:
        out.append(m)
        try:
            from .settings import app_dir
            (app_dir() / "selftest.log").write_text("\n".join(out), encoding="utf-8")
        except Exception:
            pass

    if not parts:
        log("用法：商品对照表自动更新.exe --update \"<淘宝源表.xlsx>\" [--dry-run]")
        return 2
    xlsx = Path(" ".join(parts))
    try:
        from .updater import update
        rep = update(xlsx, progress=lambda p, m: log(f"[{p}%] {m}"), log=log, dry_run=dry)
        log(f"新增 {len(rep['adds'])} / 更新 {len(rep['updates'])} / "
            f"需人工指定 {len(rep['pending_manual'])} / 人工指定行有变动 {len(rep['manual_changed'])}")
        return 0
    except Exception as exc:  # noqa: BLE001
        import traceback
        log(f"❌ {type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1500:])
        return 1


def _cli_import(argv: list[str]) -> int:
    """命令行素材导入。

    一键分发工具.exe --import-materials "<素材文件夹>" [--dry-run] [--no-image] [--no-ai]
    """
    from .settings import app_dir

    out: list[str] = []

    def log(m: str) -> None:
        out.append(m)

    folder = ""
    for i, a in enumerate(argv):
        if a == "--import-materials" and i + 1 < len(argv):
            folder = argv[i + 1]
            break
    dry = "--dry-run" in argv
    with_image = "--no-image" not in argv
    with_ai = "--no-ai" not in argv
    only = ""
    for i, a in enumerate(argv):
        if a == "--only" and i + 1 < len(argv):
            only = argv[i + 1]
            break
    if not folder:
        log("用法：一键分发工具.exe --import-materials \"<素材文件夹>\" [--dry-run]")
        try:
            (app_dir() / "selftest.log").write_text("\n".join(out), encoding="utf-8")
        except Exception:
            pass
        return 2
    try:
        from . import material_importer as mi
        items = mi.scan_folder(Path(folder))
        if only:
            keep = {s.strip().upper() for s in only.split(",") if s.strip()}
            items = [i for i in items if i.kuanhao in keep]
        goods = mi.resolve_goods(items)
        mi.annotate(items, goods)
        log(f"扫描到 {len(items)} 个视频，{len({i.kuanhao for i in items})} 个款号")
        for it in items:
            e = it.goods
            log(f"  {'OK' if it.hit else '!'} {it.name}  款号={it.kuanhao}  "
                f"淘宝={e.get('光合商品ID') or '-'}  抖音={e.get('抖音商品ID') or '-'}  "
                f"{it.note[:60]}")
        res = mi.import_items(items, dry_run=True)
        log(f"计划：新建 {res['planned']} 行，更新 {res['updated']} 行")
        if dry:
            log("（--dry-run，未写表）")
            _write_cli_log(out)
            return 0
        res = mi.import_items(items, dry_run=False)
        log(f"已新建 {res['created']} 行，更新 {len(res['updates'])} 行")
        if with_image:
            shim_ok, shim_msg = mi.shim_status()
            if not shim_ok:
                log(f"⚠ 跳过主图上传：{shim_msg}")
            pics = mi.catalog_pics(log=log)
            if not pics:
                log("⚠ 没有拿到抖店目录（主图一个都没有）。请先登录抖店并刷新目录。")
            elif shim_ok:
                need = {rid: it.kuanhao for rid, it in res["updates"]}
                for rid, it in zip(res.get("new_aligned", []), res["plan"]):
                    if rid:
                        need[rid] = it.kuanhao
                cache = {}
                ok = 0
                for rid, kh in need.items():
                    if kh not in cache:
                        cache[kh] = mi.download_pic(kh, pics.get(kh, ""))
                    p = cache[kh]
                    if p is None:
                        log(f"  ! 款号 {kh} 在抖店目录里没有主图（跳过）")
                    elif mi.attach_pic(rid, p):
                        ok += 1
                    else:
                        log(f"  ! 上传失败 recordId={rid} 款号={kh}")
                log(f"主图已上传 {ok}/{len(need)} 行")
        if with_ai:
            shim_ok, shim_msg = mi.shim_status()
            if not shim_ok:
                log(f"⚠ 跳过 AI 生成：{shim_msg}")
            else:
                ids = list(res["new_ids"]) + [rid for rid, _ in res["updates"]]
                log("跑 AI 生成…" + ("OK" if mi.run_ai(ids) else "失败"))
        _write_cli_log(out)
        return 0
    except Exception as exc:  # noqa: BLE001
        import traceback
        log(f"❌ {type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1500:])
        _write_cli_log(out)
        return 1


def _arg_join(argv: list[str], name: str) -> str:
    """取 --name 的值。

    Windows 上带空格的路径传进来会被拆成好几个 argv 片段
    （实测 exe 里 --taobao "F:\\桌面 历史资料\\...\\源表.xlsx" 被截成 "F:\\桌面"），
    所以把后面直到下一个 -- 开关的片段全部拼回来。
    """
    try:
        i = argv.index(name)
    except ValueError:
        return ""
    parts: list[str] = []
    for a in argv[i + 1:]:
        if a.startswith("--"):
            break
        parts.append(a)
    return " ".join(parts).strip()


def _cli_publish(argv: list[str]) -> int:
    """命令行发布。

    默认是**演练**（只填表不提交）；真发必须同时给 --confirm-public：
        一键分发工具.exe --publish                        # 演练，全部平台
        一键分发工具.exe --publish --kh KF95497432        # 演练，指定款号
        一键分发工具.exe --publish --platform tmall,douyin
        一键分发工具.exe --publish --confirm-public --commit   # ★真发并写回表格★
    """
    from .settings import app_dir

    out: list[str] = []

    def log(m: str) -> None:
        out.append(str(m))
        try:
            (app_dir() / "selftest.log").write_text("\n".join(out), encoding="utf-8")
        except Exception:
            pass

    def flag(name: str) -> bool:
        return name in argv

    def value(name: str) -> str:
        for i, a in enumerate(argv):
            if a == name and i + 1 < len(argv):
                return argv[i + 1]
        return ""

    confirm = flag("--confirm-public")
    commit = flag("--commit")
    kh_filter = _arg_join(argv, "--kh").strip().upper()
    rec_filter = _arg_join(argv, "--record").strip()
    limit = int(_arg_join(argv, "--limit") or 0)
    plat_arg = _arg_join(argv, "--platform").strip()
    plats = [p.strip() for p in plat_arg.replace("，", ",").split(",") if p.strip()] or None

    try:
        from .publish import executor as ex
        from .publish.platforms import PLATFORM_ORDER
        from .settings import DISABLED_PLATFORMS, DISABLED_REASON
        rows = ex.dws.read_rows()
        log(f"读到 {len(rows)} 行")
        mode = "publish" if confirm else "dry-run"
        log(f"模式：{'★真发布★' if confirm else '演练（不真发）'}；写回表格：{'开' if commit else '关'}")
        # 被封禁的平台（小红书已改手动发布）直接从命令行也剔掉
        blocked = [p for p in (plats or []) if p in DISABLED_PLATFORMS]
        if blocked:
            log("⚠ " + "；".join(DISABLED_REASON.get(p, f"{p} 已封禁") for p in blocked)
                + " —— 已从本次发布中剔除")
        plats = [p for p in (plats or []) if p not in DISABLED_PLATFORMS] or None

        picked = 0
        rc = 0
        for r in rows:
            if not ex.dws.row_value(r, "视频路径").strip():
                continue
            if rec_filter and r.get("recordId", "") != rec_filter:
                continue
            kh = ex.kuanhao_of(r)
            if kh_filter and kh.upper() != kh_filter:
                continue
            if limit and picked >= limit:
                break
            want = plats or [k for k in PLATFORM_ORDER
                             if ex.plan_for(r, k, ignore_status=True).get("action") == "run"]
            want = [k for k in want if k not in DISABLED_PLATFORMS]
            if not want:
                continue
            picked += 1
            log(f"— 款号 {kh or '-'} 标题《{ex.dws.row_value(r, '标题')[:30]}》 平台={'/'.join(want)}")
            outs = ex.execute_row(r, mode=mode, commit=commit, confirm_public=confirm,
                                  platforms=want, ignore_status=True)
            for k, res in outs.items():
                if res.get("action") == "skip":
                    log(f"    · {k} 跳过：{res.get('reason')}")
                elif res.get("ok"):
                    log(f"    ✓ {k} {'演练完成（未提交）' if res.get('dry_run') else '成功'} "
                        f"{res.get('work_id') or ''} {res.get('log') or ''}")
                else:
                    rc = 1
                    log(f"    ✗ {k} 失败：{res.get('error') or res.get('reason') or ''} "
                        f"{res.get('log') or ''}")
        log(f"\n共处理 {picked} 行" + ("（演练：没有真正发布任何内容）" if not confirm else "（真发布已执行）"))
        _write_cli_log(out)
        return rc
    except Exception as exc:  # noqa: BLE001
        import traceback
        log(f"❌ {type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1500:])
        _write_cli_log(out)
        return 1


def _gui_run(argv: list[str]) -> int:
    """在冻结后的 exe 里把三个页签**完整跑一遍**（等价于人在 GUI 里点一遍）。

    --selftest 只验依赖连通性，走不到页签代码（读表、扫描、导入、发布调度、控件刷新）。
    这个模式专门跑那些路径，用来抓自检抓不到的错。

        一键分发工具.exe --gui-run --taobao "<源表.xlsx>" --kh KF95497432 \
                          --record <recordId> --platform tmall,douyin

    默认全部按**演练模式**跑（不真发布）。结果写到 exe 旁的 selftest.log。
    """
    import threading
    import time

    from .settings import app_dir

    out: list[str] = []
    state = {"t": time.time()}

    def log(m: str = "") -> None:
        out.append(str(m))
        state["t"] = time.time()
        try:
            (app_dir() / "selftest.log").write_text("\n".join(out), encoding="utf-8")
        except Exception:
            pass

    def arg(name: str, default: str = "") -> str:
        for i, a in enumerate(argv):
            if a == name and i + 1 < len(argv):
                return argv[i + 1]
        return default

    def has(name: str) -> bool:
        return name in argv

    taobao = _arg_join(argv, "--taobao")
    folder = _arg_join(argv, "--folder")
    kh = _arg_join(argv, "--kh").strip().upper()
    rid = _arg_join(argv, "--record").strip()
    plat_arg = _arg_join(argv, "--platform") or "tmall,douyin"
    plats = [p.strip() for p in plat_arg.replace("，", ",").split(",") if p.strip()]
    import_limit = int(arg("--import-limit") or 1)
    pub_limit = int(arg("--publish-limit") or 1)
    try:
        from .settings import DISABLED_PLATFORMS
        plats = [p for p in plats if p not in DISABLED_PLATFORMS]
    except Exception:
        pass

    # 挂起看门狗：面板卡死时（多半是弹了模态框）把线程栈dump到文件。
    # 没有它，headless 跑一遍卡住就是纯等，超时也看不出卡在哪。
    hang_dump = int(arg("--hang-dump") or 0)
    if hang_dump > 0:
        import faulthandler

        def watchdog() -> None:
            while True:
                time.sleep(5)
                idle = time.time() - state["t"]
                if idle > hang_dump:
                    try:
                        p = app_dir() / "hangdump.txt"
                        with p.open("a", encoding="utf-8") as fh:
                            fh.write(f"\n===== 挂起 {int(idle)}s =====\n")
                            faulthandler.dump_traceback(file=fh)
                        log(f"❌ 看门狗：挂起超过 {hang_dump}s，线程栈已写入 {p}")
                    except Exception:
                        pass
                    import os
                    os._exit(3)

        threading.Thread(target=watchdog, daemon=True).start()

    try:
        from .app import App
    except Exception as exc:  # noqa: BLE001
        log(f"❌ GUI 初始化失败：{exc}")
        _write_cli_log(out)
        return 1

    # 无头模式：出错不弹模态框（模态框会卡死整个事件循环）
    from . import ui_mode
    ui_mode.set_headless(True)

    app = App()
    app.withdraw()
    crashed = 0
    dumps: dict[int, int] = {}

    def drain(panel, tag: str) -> None:
        """把面板日志的新增部分实时写进 selftest.log（不然步骤没结束就看不到）。

        按**已输出的行数**记账，不按字符偏移 —— 字符偏移在控件追加/回退时容易差一格。
        """
        try:
            txt = panel.log.get("1.0", "end")
        except Exception:
            return
        # 只数**非空行**。Text 控件插入 "文字\n" 后，内容里还会多出一个隐式换行，
        # 按行号记账会被空串顶偏（实测漏掉一半日志）。空行本来也不需要输出。
        lines = [ln for ln in txt.split("\n") if ln.strip()]
        key = id(panel)
        seen = dumps.get(key, 0)
        if len(lines) < seen:         # 日志被清空了，从头再来
            seen = 0
        for line in lines[seen:]:
            log(f"[{tag}] {line}")
        dumps[key] = len(lines)

    def pump(panel, timeout: float = 3600.0, step: str = "", tag: str = ""):
        """跑 Tk 事件循环，直到该面板的 running 归零。"""
        t0 = time.time()
        while time.time() - t0 < timeout:
            state["t"] = time.time()   # 看门狗的"有进展"信号
            try:
                app.update()
                if tag:
                    drain(panel, tag)
            except Exception as exc:  # noqa: BLE001
                log(f"❌ 事件循环异常：{exc}")
                crashed += 1
                break
            if not getattr(panel, "running", False):
                time.sleep(0.4)
                try:
                    app.update()
                except Exception:
                    pass
                return
            time.sleep(0.05)
        log(f"❌ 超时：{step} 等待超过 {timeout}s")

    def text_of(panel) -> str:
        try:
            return panel.log.get("1.0", "end").strip()
        except Exception:
            return "(取不到日志)"

    # ---------------- ① 对照表自动更新 ----------------
    log("################ ① 对照表自动更新（演练模式）################")
    try:
        t1 = app.tab_map
        if taobao:
            t1.taobao_var.set(taobao)
        t1.dry_var.set(True)
        log("→ ① 环境自检")
        t1._env_check()
        pump(t1, 30, "①环境自检", "①")
        if taobao:
            log("→ ① 开始更新（演练，不写表）")
            t1._start()
            pump(t1, 2400, "①对照表更新", "①")
        else:
            log("（未给 --taobao，跳过实际更新；只做了环境自检）")
        log("--- ① 日志 ---")
        log(text_of(t1))
    except Exception as exc:  # noqa: BLE001
        crashed += 1
        import traceback
        log(f"❌ ① 异常：{type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1200:])

    # ---------------- ② 素材批量导入 ----------------
    log("")
    log("################ ② 素材批量导入 ################")
    try:
        t2 = app.tab_import
        if folder:
            t2.folder_var.set(folder)
        t2.img_var.set(True)
        t2.ai_var.set(True)
        log(f"→ ② 扫描文件夹：{t2.folder_var.get()}")
        t2._scan()
        pump(t2, 30, "②扫描", "②")
        log(f"→ ② 扫描到 {len(t2.items)} 个视频")
        # 只勾前 N 个（默认 1 个），避免一次灌几十行
        keep = 0
        for iid in t2.tree.get_children():
            vals = t2.tree.item(iid, "values")
            k = str(vals[2]).upper() if len(vals) > 2 else ""
            if (not kh or k == kh) and keep < import_limit:
                t2.checked[iid] = True
                keep += 1
            else:
                t2.checked[iid] = False
        log(f"→ ② 勾选 {keep} 个视频（款号筛选={kh or '不限'}），开始导入")
        t2._start()
        pump(t2, 2400, "②素材导入", "②")
        log("--- ② 日志 ---")
        log(text_of(t2))
    except Exception as exc:  # noqa: BLE001
        crashed += 1
        import traceback
        log(f"❌ ② 异常：{type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1200:])

    # ---------------- ③ 发布执行 ----------------
    log("")
    log("################ ③ 发布执行（演练模式）################")
    try:
        t3 = app.tab_publish
        t3.dry_var.set(True)
        t3.writeback_var.set(has("--commit"))
        log("→ ③ 读取主表待发布行")
        t3._load_rows()
        pump(t3, 60, "③读表", "③")
        picked = 0
        for r in t3.rows:
            r_id = r.get("recordId", "")
            k = str(t3._row_kh.get(r_id, "")).upper()
            if rid:
                hit = (r_id == rid)
            elif kh:
                hit = (k == kh)
            else:
                hit = (picked == 0)
            if hit and picked >= pub_limit:
                hit = False
            t3.checked[r_id] = bool(hit)
            if hit:
                picked += 1
                for pkey in plats:
                    t3.plat_on[r_id][pkey] = True
            t3._refresh_row(r_id)
        log(f"→ ③ 勾选 {picked} 行，目标平台={'/'.join(plats)}，开始发布（演练）")
        t3._start()
        pump(t3, 3600, "③发布", "③")
        log("--- ③ 结果表 ---")
        for iid in t3.rtree.get_children():
            log("  " + " | ".join(str(x) for x in t3.rtree.item(iid, "values")))
        log("--- ③ 日志 ---")
        log(text_of(t3))
    except Exception as exc:  # noqa: BLE001
        crashed += 1
        import traceback
        log(f"❌ ③ 异常：{type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1200:])

    # ---------------- 汇总 ----------------
    log("")
    log("################ 汇总 ################")
    blob = "\n".join(out)
    import re
    bad = [ln for ln in out
           if re.search(r"❌|Traceback|TimeoutExpired", ln)]
    log(f"Python 异常数 = {crashed}")
    log(f"日志里的错误标记行 = {len(bad)}")
    for ln in bad[:40]:
        log("  " + ln[:300])
    try:
        app.destroy()
    except Exception:
        pass
    _write_cli_log(out)
    return 1 if crashed else 0


def _write_cli_log(lines: list[str]) -> None:
    from .settings import app_dir
    try:
        (app_dir() / "selftest.log").write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass


def _cli_schedule(argv: list[str]) -> int:
    """批量定时排期（命令行，等价于 ② 页签的【生成排期并预览】）。

        --schedule-batch                                   # 预览，不写表（默认 25 条）
        --schedule-batch --per-day 10                      # 测试用 10 条
        --schedule-batch --per-day 10 --commit             # 写入「定时发布」列
        --schedule-batch --folder "<文件夹>" --date 2026-12-05
    """
    from .publish import batch as pb
    from .publish import schedule as ps
    from .settings import app_dir

    out: list[str] = []

    def log(msg: str = "") -> None:
        print(msg)
        out.append(str(msg))
        try:
            (app_dir() / "selftest.log").write_text("\n".join(out), encoding="utf-8")
        except Exception:
            pass

    per_day_raw = _arg_join(argv, "--per-day").strip()
    per_day = int(per_day_raw) if per_day_raw.isdigit() else ps.PER_DAY
    folder = _arg_join(argv, "--folder").strip()
    if not folder:
        try:
            from .importer_gui import DEFAULT_FOLDER
            folder = DEFAULT_FOLDER
        except Exception:
            folder = ""
    base = _arg_join(argv, "--date").strip()
    commit = "--commit" in argv

    log(f"文件夹 = {folder}")
    log(f"每日条数 = {per_day}（上限 {ps.MAX_PER_DAY}）；{ps.range_text(per_day)}")
    try:
        chk = pb.check_folder(folder, per_day)
    except Exception as exc:  # noqa: BLE001
        log(f"❌ {exc}")
        return 2
    log(f"文件夹内视频 = {chk['count']} 条")
    log(f"校验：{chk['message']}")
    if not chk["enough"]:
        log("→ 拒绝排期（数量不足）")
        return 3
    if chk["kind"] == "over":
        log(f"→ 自动取前 {per_day} 条（命令行无交互，按确认处理）")
    try:
        res = pb.build(folder, per_day, base)
    except Exception as exc:  # noqa: BLE001
        log(f"❌ {exc}")
        return 4

    log(f"\n=== 排期预览（首日 {res['base_date']}）===  {ps.summary(res['plan'])}")
    for p in res["plan"]:
        log(f"  排序{p['排序']:>3}  {p['标签'][:34]:34s}  {p['text']}")
    if res.get("skipped"):
        log(f"\n（另有 {len(res['skipped'])} 行在本文件夹里但发不了光合，已跳过）")
        for s, why in res["skipped"][:5]:
            log(f"  排序{s}: {why}")

    if not commit:
        log("\n（演练：未写入表格。加 --commit 才写入「定时发布」列）")
        return 0
    try:
        r = pb.apply(res["plan"], commit=True)
    except Exception as exc:  # noqa: BLE001
        log(f"❌ 写入失败：{exc}")
        return 5
    log(f"\n✅ 已写入 {r.get('written', 0)} 行的「定时发布」列（逐行读回核对通过）")
    return 0


def _is_app_busy_for_recheck(app) -> bool:
    """只要任一前台步骤/后台工作线程/自动监控活跃，后台光合复查就让路，避免与扫描/导入/更新抢 dws 锁。"""
    workers = getattr(app, "workers", None)
    if workers is not None and any(name != "光合自动复查" for name in workers.active()):
        return True
    is_monitor_busy = getattr(app, "is_monitor_busy", None)
    if callable(is_monitor_busy):
        try:
            if is_monitor_busy():
                return True
        except Exception:
            pass
    return bool(
        getattr(getattr(app, "env_step", None), "_busy", False)
        or getattr(getattr(app, "tab_map", None), "running", False)
        or getattr(getattr(app, "tab_import", None), "running", False)
        or getattr(getattr(app, "tab_import", None), "_scanning", False)
        or getattr(getattr(app, "sched_step", None), "_busy", False)
        or getattr(getattr(app, "review_step", None), "_loading", False)
        or getattr(getattr(app, "review_step", None), "saving", False)
        or getattr(getattr(app, "tab_publish", None), "running", False)
        or getattr(getattr(app, "tab_publish", None), "_loading", False)
    )


def _detect_mode(argv: list[str]) -> str:
    if len(argv) >= 3 and argv[1] == "--apply-update":
        return "apply-update"
    for flag in (
        "--recheck-tmall", "--install-tmall-recheck", "--selftest",
        "--schedule-batch", "--update", "--import-materials", "--publish", "--gui-run",
    ):
        if flag in argv:
            return flag.lstrip("-")
    return "gui"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv) if argv is None else list(argv)
    mode = _detect_mode(args)
    bootstrap_log("entry", mode=mode)
    try:
        if len(args) >= 3 and args[1] == "--apply-update":
            from .software_update import apply_update_cli
            return apply_update_cli(args[2])
        if "--recheck-tmall" in args:
            from .publish.recheck import recheck_pending
            return recheck_pending()
        if "--install-tmall-recheck" in args:
            from .publish.recheck import ensure_task
            ensure_task(resume=True)
            return 0
        if "--selftest" in args:
            return _selftest()
        if "--schedule-batch" in args:
            return _cli_schedule(args)
        if "--update" in args:
            return _cli_update(args)
        if "--import-materials" in args:
            return _cli_import(args)
        if "--publish" in args:
            if "--commit" in args and "--confirm-public" in args:
                from .publish.recheck import ensure_task
                ensure_task()
            return _cli_publish(args)
        if "--gui-run" in args:
            return _gui_run(args)
        from .settings import work_dir
        work_dir().mkdir(parents=True, exist_ok=True)
        from .process_state import GuiInstance
        instance = GuiInstance()
        app = None
        acquired = False
        try:
            acquired = bool(instance.acquire_or_restore())
            if not acquired:
                if instance.restore_status == "permission_denied":
                    err_detail = getattr(instance, "last_error", "") or "本地状态目录无读写权限"
                    bootstrap_log("lock_permission_denied", mode="gui", detail=err_detail[:120])
                    _show_win32_messagebox(
                        "一键分发工具无法访问本机状态目录",
                        f"无法获取本机单实例锁文件（权限不足或被安全软件拦截）：\n{err_detail}\n\n"
                        "请检查 %LOCALAPPDATA%\\ShopMap 目录权限或安全软件拦截记录后重试。",
                        0x10,
                        argv=args,
                    )
                    return 1
                if instance.restore_status == "timeout":
                    owner = instance.owner_info or {}
                    old_pid = owner.get("pid")
                    pid_text = f"（PID: {old_pid}）" if old_pid else "（PID 未知）"
                    bootstrap_log("lock_busy_timeout", mode="gui", detail=f"owner_pid={old_pid or 'unknown'}")
                    _show_win32_messagebox(
                        "一键分发工具已在后台运行",
                        f"检测到已有「一键分发工具」实例正在后台运行{pid_text}，但未能在 1.8 秒内响应窗口唤醒。\n\n"
                        "请先点击屏幕右下角系统托盘图标恢复原窗口；\n"
                        "若托盘无响应，请在任务管理器结束旧进程后再重新打开。",
                        0x30,
                        argv=args,
                    )
                    return 0
                bootstrap_log("lock_busy_restore_ok", mode="gui", detail=f"status={instance.restore_status}")
                return 0
            bootstrap_log(
                "lock_reacquired" if instance.restore_status == "reacquired" else "lock_acquired",
                mode="gui",
            )
            from . import ui_mode
            from .app import App
            from .lifecycle import CloseController, resolve_top_hwnd
            from .publish.recheck import RecheckScheduler, ensure_task, pause_recheck
            app = App()
            hwnd = resolve_top_hwnd(app)
            if hwnd:
                instance.update_hwnd(hwnd)
            bootstrap_log("app_ready", mode="gui", detail=f"hwnd={hwnd}")
            try:
                ensure_task(resume=True, state=instance.state)
            except (OSError, RuntimeError) as exc:
                app._ui(lambda message=str(exc): ui_mode.warn(app, "光合自动复查未启用", message))
            scheduler = RecheckScheduler(
                state=instance.state,
                workers=app.workers,
                is_busy=lambda: _is_app_busy_for_recheck(app),
            )
            app.recheck_scheduler = scheduler
            def do_pause_recheck():
                scheduler.dispose()
                pause_recheck(instance.state)
            app.close_controller = CloseController(
                app, instance, pause=do_pause_recheck,
                idle=instance.state.recheck_idle,
                recheck_scheduler=scheduler)
            bootstrap_log(
                "tray_ready",
                mode="gui",
                detail=f"tray={'ok' if app.close_controller.tray is not None else 'fallback'}",
            )
            bootstrap_log("mainloop_enter", mode="gui")
            app.mainloop()
        finally:
            try:
                if app is not None:
                    if getattr(app, "close_controller", None) is not None:
                        app.close_controller.dispose()
                    elif getattr(app, "recheck_scheduler", None) is not None:
                        app.recheck_scheduler.dispose()
            finally:
                instance.close()
            if acquired:
                bootstrap_log("clean_exit", mode="gui")
        return 0
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (SystemExit, KeyboardInterrupt)):
            raise
        bootstrap_log("fatal_error", mode=mode, detail=f"{type(exc).__name__}: {str(exc)[:120]}")
        tb = traceback.format_exc()
        hint = ""
        try:
            from . import diag
            hint = f"\n\n{diag.report_hint('程序启动或运行', exc)}"
        except Exception:
            pass
        _fatal("启动失败", f"{type(exc).__name__}: {exc}\n\n{tb[-1200:]}{hint}", argv=args)
        return 1


if __name__ == "__main__":
    sys.exit(main())
