"""程序入口（也是 exe 的入口）。

冻结成 exe 后：
- 数据/日志写在 exe 旁边（便携），目录不可写时退回 %LOCALAPPDATA%
- 缺浏览器运行时时，界面里的【准备浏览器】按钮会下载（也可以在这里预检并提示）
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path


def _fatal(title: str, text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        print(f"[{title}] {text}")
    try:
        from .settings import log_dir
        log_dir().joinpath("crash.log").write_text(text, encoding="utf-8")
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
        except Exception as exc:
            say(f"导入器检查失败: {exc}")
        say(f"chromium = {chromium_path()}")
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


def _write_cli_log(lines: list[str]) -> None:
    from .settings import app_dir
    try:
        (app_dir() / "selftest.log").write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass


def main() -> int:
    try:
        if "--selftest" in sys.argv:
            return _selftest()
        if "--update" in sys.argv:
            return _cli_update(sys.argv)
        if "--import-materials" in sys.argv:
            return _cli_import(sys.argv)
        from .settings import app_dir, chromium_path, work_dir
        work_dir().mkdir(parents=True, exist_ok=True)
        from .app import App
        app = App()
        if not chromium_path():
            # 不阻断：界面里点【准备浏览器】即可
            pass
        app.mainloop()
        return 0
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        _fatal("启动失败", f"{type(exc).__name__}: {exc}\n\n{tb[-1200:]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
