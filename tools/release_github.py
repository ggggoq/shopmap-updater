# -*- coding: utf-8 -*-
"""通过 GitHub REST API 单提交推送变动源码并发布正式 Release（含 OneClickDistributor.exe）。

用法：
    python tools/release_github.py --dry-run
    GH_TOKEN=xxx python tools/release_github.py --exe ..\一键分发工具.exe --title "..." --notes "..."

安全：令牌仅从环境变量 GH_TOKEN 读取，绝不写入文件或打印到输出。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shopmap import __version__  # noqa: E402

API = "https://api.github.com"
OWNER = "ggggoq"
REPO = "shopmap-updater"
BRANCH = "main"
ASSET_NAME = "OneClickDistributor.exe"
MANIFEST_NAME = "latest.json"

EXCLUDE_DIRS = {".git", "data", "logs", "dist", "build", "__pycache__", ".pytest_cache", ".venv"}
EXCLUDE_FILES = {"upload_github.py", "settings.json", "hangdump.txt", "selftest.log"}
EXCLUDE_SUFFIXES = {".exe", ".spec", ".pyc", ".pyo", ".zip", ".log", ".sqlite3", ".tmp"}


def build_release_manifest(
    tag: str,
    title: str,
    body: str,
    asset_name: str,
    size: int,
    sha256: str,
) -> dict:
    """构造随 Release 一并上传的公开更新清单（下载直链不计入 GitHub API 60/h 限额）。"""
    digest = sha256.strip().lower().removeprefix("sha256:")
    return {
        "tag_name": tag,
        "version": tag.removeprefix("v"),
        "name": title,
        "draft": False,
        "prerelease": False,
        "body": body,
        "assets": [
            {
                "name": asset_name,
                "state": "uploaded",
                "size": int(size),
                "digest": f"sha256:{digest}",
                "browser_download_url": f"https://github.com/{OWNER}/{REPO}/releases/download/{tag}/{asset_name}",
            }
        ],
    }


def _req(method: str, url: str, token: str = "", payload=None, *, timeout: int = 120, retries: int = 4):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "shopmap-release-bot",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last = (0, "")
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if not raw:
                    return resp.status, {}
                try:
                    return resp.status, json.loads(raw.decode("utf-8"))
                except Exception:
                    return resp.status, raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = body
            if e.code == 429 or e.code >= 500:
                last = (e.code, parsed)
                if attempt < retries:
                    time.sleep(2 * attempt)
                    continue
            return e.code, parsed
        except (urllib.error.URLError, OSError, ConnectionError) as e:
            last = (0, str(e))
            if attempt < retries:
                time.sleep(3 * attempt)
                continue
            return last
    return last


def _git_blob_sha(blob: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(blob)).encode("ascii") + b"\0" + blob).hexdigest()


def _normalize_text_lf(path: Path, raw: bytes) -> bytes:
    """文本源码统一按 UTF-8(无BOM) + LF 计算，避免 CRLF 制造无意义整文件 diff。"""
    if path.suffix.lower() in {".py", ".md", ".txt", ".json", ".cs", ".gitignore", ".yml", ".yaml", ".toml", ".cmd", ".ps1"} or path.name == ".gitignore":
        try:
            text = raw.decode("utf-8-sig").replace("\r\n", "\n")
            return text.encode("utf-8")
        except UnicodeDecodeError:
            return raw
    return raw


def _collect_local_files() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(ROOT).parts
        if any(part in EXCLUDE_DIRS for part in rel_parts):
            continue
        if p.name in EXCLUDE_FILES or p.suffix.lower() in EXCLUDE_SUFFIXES:
            continue
        rel = p.relative_to(ROOT).as_posix()
        out[rel] = _normalize_text_lf(p, p.read_bytes())
    return out


def _upload_asset_curl(
    upload_url: str,
    token: str,
    file_path: Path,
    *,
    timeout: int = 1800,
    retries: int = 5,
    content_type: str = "application/octet-stream",
):
    last = (0, "")
    for attempt in range(1, retries + 1):
        cmd = [
            "curl.exe", "-s", "--max-time", str(timeout),
            "-o", "-", "-w", "\n__HTTP__%{http_code}",
            "-X", "POST",
            "-H", f"Authorization: Bearer {token}",
            "-H", "Accept: application/vnd.github+json",
            "-H", "X-GitHub-Api-Version: 2022-11-28",
            "-H", "Expect:",
            "-H", "User-Agent: shopmap-release-bot",
            "-H", f"Content-Type: {content_type}",
            "--data-binary", f"@{file_path}",
            upload_url,
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout + 120)
            out = r.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            last = (0, "curl 上传超时")
            if attempt < retries:
                time.sleep(3 * attempt)
                continue
            return last
        code = 0
        body = out
        if "__HTTP__" in out:
            body, _, tail = out.rpartition("__HTTP__")
            code = int(tail.strip() or 0)
        if code in (200, 201):
            try:
                return code, json.loads(body.strip() or "{}")
            except Exception:
                return code, body.strip()
        last = (code, body.strip()[:400])
        if code == 422:
            return last
        if attempt < retries:
            time.sleep(3 * attempt)
            continue
        return last
    return last


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只检查改动文件清单，不推送")
    ap.add_argument("--only-paths-file", default="", help="只提交该 JSON 列表中的相对路径")
    ap.add_argument("--exe", default=str((ROOT.parent / "一键分发工具.exe").resolve()))
    ap.add_argument("--commit-msg", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--notes", default="")
    args = ap.parse_args()

    token = os.environ.get("GH_TOKEN", "").strip()
    if not args.dry_run and not token:
        print("ERROR: 缺少环境变量 GH_TOKEN", file=sys.stderr)
        return 2

    tag = f"v{__version__}"
    commit_msg = args.commit_msg or f"{tag}: 后台驻留安全退出、视频抽帧防空图与导出当前日志"
    rel_title = args.title or f"{tag} · 后台驻留与安全退出、视频提图修复与日志导出"

    # 1) 读取远端 main HEAD 与树
    st, ref_data = _req("GET", f"{API}/repos/{OWNER}/{REPO}/git/ref/heads/{BRANCH}", token)
    if st != 200:
        print(f"ERROR: 读取分支失败 {st}: {ref_data}", file=sys.stderr)
        return 3
    head_sha = ref_data["object"]["sha"]
    st, commit_data = _req("GET", f"{API}/repos/{OWNER}/{REPO}/git/commits/{head_sha}", token)
    if st != 200:
        print(f"ERROR: 读取提交失败 {st}: {commit_data}", file=sys.stderr)
        return 3
    base_tree_sha = commit_data["tree"]["sha"]
    st, tree_data = _req("GET", f"{API}/repos/{OWNER}/{REPO}/git/trees/{base_tree_sha}?recursive=1", token)
    if st != 200:
        print(f"ERROR: 读取远端文件树失败 {st}: {tree_data}", file=sys.stderr)
        return 3
    remote_blobs = {
        item["path"]: item["sha"]
        for item in (tree_data.get("tree") or [])
        if item.get("type") == "blob"
    }

    local_files = _collect_local_files()
    if args.only_paths_file:
        allow = set(json.loads(Path(args.only_paths_file).read_text(encoding="utf-8")))
        local_files = {k: v for k, v in local_files.items() if k in allow}
    changed = [
        (rel, blob)
        for rel, blob in local_files.items()
        if remote_blobs.get(rel) != _git_blob_sha(blob)
    ]

    # 安全闸：扫描令牌明文
    if token:
        sigs = [s.encode("utf-8") for s in (token, token[:10], token[-8:]) if len(s) >= 8]
        for rel, blob in changed:
            if any(sig in blob for sig in sigs):
                print(f"ERROR: 安全闸拦截，文件包含令牌内容: {rel}", file=sys.stderr)
                return 8

    print(f"Remote HEAD: {head_sha[:12]} | Version: {tag} | Changed/Added files: {len(changed)}")
    for rel, blob in changed:
        kind = "MOD" if rel in remote_blobs else "ADD"
        print(f"  [{kind}] {rel} ({len(blob)} bytes)")

    if args.dry_run:
        return 0

    # 2) 单提交推送全部变动文件
    target_commit_sha = head_sha
    if changed:
        tree_items = []
        for rel, blob in changed:
            st, bres = _req("POST", f"{API}/repos/{OWNER}/{REPO}/git/blobs", token, {
                "content": base64.b64encode(blob).decode("ascii"),
                "encoding": "base64",
            })
            if st not in (200, 201):
                print(f"ERROR: 创建 blob 失败 {rel}: {st} {bres}", file=sys.stderr)
                return 4
            tree_items.append({
                "path": rel,
                "mode": "100644",
                "type": "blob",
                "sha": bres["sha"],
            })
        st, new_tree = _req("POST", f"{API}/repos/{OWNER}/{REPO}/git/trees", token, {
            "base_tree": base_tree_sha,
            "tree": tree_items,
        })
        if st not in (200, 201):
            print(f"ERROR: 创建 tree 失败: {st} {new_tree}", file=sys.stderr)
            return 4
        st, new_commit = _req("POST", f"{API}/repos/{OWNER}/{REPO}/git/commits", token, {
            "message": commit_msg,
            "tree": new_tree["sha"],
            "parents": [head_sha],
        })
        if st not in (200, 201):
            print(f"ERROR: 创建 commit 失败: {st} {new_commit}", file=sys.stderr)
            return 4
        target_commit_sha = new_commit["sha"]
        st, ures = _req("PATCH", f"{API}/repos/{OWNER}/{REPO}/git/refs/heads/{BRANCH}", token, {
            "sha": target_commit_sha,
            "force": False,
        })
        if st not in (200, 201):
            print(f"ERROR: 更新 main 分支失败: {st} {ures}", file=sys.stderr)
            return 4
        print(f"Committed & pushed: {target_commit_sha} ({len(changed)} files)")
    else:
        print("No source changes to commit; using current HEAD.")

    # 3) 校验 exe 并创建/更新 Release
    exe = Path(args.exe)
    if not exe.is_file():
        print(f"ERROR: 找不到 exe: {exe}", file=sys.stderr)
        return 5
    exe_sha256 = hashlib.sha256(exe.read_bytes()).hexdigest()
    body = args.notes.strip() or (
        "- 新增关闭弹窗：可选择「关闭页面（后台继续）」或「完全退出（安全收尾并停止后台/暂停光合复查）」；支持系统托盘与再次双击恢复原窗口。\n"
        "- 默认关闭演练模式（第 2 步更新对照表、第 7 步发布执行）。\n"
        "- 修复缺图导致钉钉 AI 报错：支持从视频抽帧提取封面图，主图未确认上传时不提交 AI；第 5 步无图时不再卡在「加载中」。\n"
        "- 左侧菜单栏底部新增【导出当前日志】按钮，默认导出当批脱敏运行日志供排查问题。\n\n"
        f"`{ASSET_NAME}` SHA-256：`{exe_sha256}`。"
    )

    st, rel = _req("GET", f"{API}/repos/{OWNER}/{REPO}/releases/tags/{tag}", token)
    if st == 200 and isinstance(rel, dict) and rel.get("id"):
        rel_id = rel["id"]
        st, rel = _req("PATCH", f"{API}/repos/{OWNER}/{REPO}/releases/{rel_id}", token, {
            "name": rel_title,
            "body": body,
            "draft": False,
            "prerelease": False,
        })
        if st not in (200, 201):
            print(f"ERROR: 更新已有 Release 失败: {st} {rel}", file=sys.stderr)
            return 6
        print(f"Updated existing Release: {tag} (id={rel_id})")
    else:
        st, rel = _req("POST", f"{API}/repos/{OWNER}/{REPO}/releases", token, {
            "tag_name": tag,
            "target_commitish": target_commit_sha,
            "name": rel_title,
            "body": body,
            "draft": False,
            "prerelease": False,
        })
        if st not in (200, 201):
            print(f"ERROR: 创建 Release 失败: {st} {rel}", file=sys.stderr)
            return 6
        rel_id = rel["id"]
        print(f"Created Release: {tag} (id={rel_id})")

    # 若已有同名附件（主程序或清单）则先删再传，保证内容与 SHA-256 严格一致
    for asset in (rel.get("assets") or []):
        if asset.get("name") in (ASSET_NAME, MANIFEST_NAME) and asset.get("id"):
            st_d, _ = _req("DELETE", f"{API}/repos/{OWNER}/{REPO}/releases/assets/{asset['id']}", token)
            print(f"Removed old asset {asset['name']} (id={asset['id']}): HTTP {st_d}")

    upload_url = f"https://uploads.github.com/repos/{OWNER}/{REPO}/releases/{rel_id}/assets?name={ASSET_NAME}"
    exe_size = exe.stat().st_size
    print(f"Uploading {ASSET_NAME} ({exe_size} bytes, sha256={exe_sha256})...")
    st_u, ares = _upload_asset_curl(upload_url, token, exe)
    if st_u not in (200, 201):
        print(f"ERROR: 上传附件失败 HTTP {st_u}: {ares}", file=sys.stderr)
        return 7
    remote_digest = (ares.get("digest") or "") if isinstance(ares, dict) else ""
    remote_state = (ares.get("state") or "") if isinstance(ares, dict) else ""
    print(f"Uploaded asset: name={ASSET_NAME} state={remote_state} digest={remote_digest}")
    if remote_digest and remote_digest.lower() != f"sha256:{exe_sha256}":
        print(f"ERROR: 远端 SHA-256 不一致: expected sha256:{exe_sha256}, got {remote_digest}", file=sys.stderr)
        return 9

    # 上传无 API 限额的公开更新清单 latest.json，供客户端免 api.github.com 60/h 限额检查更新
    import tempfile
    manifest_obj = build_release_manifest(tag, rel_title, body, ASSET_NAME, exe_size, exe_sha256)
    with tempfile.TemporaryDirectory(prefix="shopmap-manifest-") as tmp_dir:
        manifest_path = Path(tmp_dir) / MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest_upload_url = (
            f"https://uploads.github.com/repos/{OWNER}/{REPO}/releases/{rel_id}/assets?name={MANIFEST_NAME}"
        )
        st_m, mres = _upload_asset_curl(
            manifest_upload_url,
            token,
            manifest_path,
            timeout=120,
            retries=4,
            content_type="application/json",
        )
    if st_m not in (200, 201):
        print(f"ERROR: 上传更新清单 {MANIFEST_NAME} 失败 HTTP {st_m}: {mres}", file=sys.stderr)
        return 7
    m_state = (mres.get("state") or "") if isinstance(mres, dict) else ""
    print(f"Uploaded manifest: name={MANIFEST_NAME} state={m_state}")

    # 4) 核验 releases/latest
    st_l, latest = _req("GET", f"{API}/repos/{OWNER}/{REPO}/releases/latest", token)
    if st_l != 200 or latest.get("tag_name") != tag:
        print(f"ERROR: releases/latest 核验失败: HTTP {st_l}, tag={latest.get('tag_name') if isinstance(latest, dict) else latest}", file=sys.stderr)
        return 10
    print(f"VERIFIED releases/latest == {latest['tag_name']} | URL: {latest.get('html_url')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
