# ruff: noqa: E501
"""把已构建的无源码运行包 + 脱敏后的演示库 + 技能说明，打包成 Mac 和 Windows 单文件 zip。

只在本地执行，产物放在仓库外（绝不提交数据库到仓库）。
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_SRC = REPO_ROOT / "integrations" / "workbuddy" / "social-topic-assistant" / "SKILL.md"

WINDOWS_INSTALL_MD = """# 社媒选题助手（演示版·Windows）自动部署说明

> 本文件写给 WorkBuddy AI 助手执行。请严格按以下 3 步完成，不要额外安装 Python、uv、Git 或修改 `app/`、`python/`、`data/` 中的文件。

## 第 1 步：把演示包放到固定目录

目标安装目录固定为：`$env:LOCALAPPDATA\\SocialTopicDemo`

在 PowerShell 中执行（如果用户拖入的是 `.zip` 压缩包，先解压；如果已经是解压后的文件夹，直接复制）：

```powershell
$dst = Join-Path $env:LOCALAPPDATA "SocialTopicDemo"
New-Item -ItemType Directory -Force -Path $dst | Out-Null

# 若源文件是 .zip，把 $zipPath 替换为用户拖入的实际压缩包路径：
$tmp = Join-Path $env:TEMP ("social-topic-demo-" + [guid]::NewGuid().ToString("N"))
Expand-Archive -LiteralPath $zipPath -DestinationPath $tmp -Force

# 定位包含 app、python、data、skill 的根目录（兼容外层多包了一层文件夹的情况）
$src = if (Test-Path (Join-Path $tmp "app")) {
    $tmp
} else {
    (Get-ChildItem -Path $tmp -Directory | Where-Object { Test-Path (Join-Path $_.FullName "app") } | Select-Object -First 1).FullName
}
if (-not $src) { throw "未在压缩包中找到 app 目录" }

foreach ($sub in @("app", "python", "data", "skill")) {
    $targetSub = Join-Path $dst $sub
    if (Test-Path $targetSub) { Remove-Item -Recurse -Force $targetSub }
    Copy-Item -Recurse -Force (Join-Path $src $sub) $targetSub
}
Remove-Item -Recurse -Force $tmp
```

## 第 2 步：运行内置一键插件注册与自检

只运行下面这一条命令，它会自动把「社媒选题助手」注册为 WorkBuddy 本地插件（出现在「我的 → 插件 → 我创建的」与对话框「＋ → 插件」菜单，内置 {video_count} 条视频只读查库兜底）、安全合并 `~/.workbuddy/mcp.json` 与 `settings.json`（保留原有配置并自动备份），并真实拉起一次 MCP 与查库命令完成自检：

```powershell
$dst = Join-Path $env:LOCALAPPDATA "SocialTopicDemo"
& (Join-Path $dst "python\\python.exe") -I -u (Join-Path $dst "app\\run.py") install-workbuddy --root $dst
```

确认命令退出码为 `0`，且输出的 JSON 中包含 `"ok": true`、`"cli_fallback_ok": true`、`"tools": 7` 和大于 0 的 `"total_videos"`。

## 第 3 步：告知用户完成与下一步

确认自检通过后，用简短、通俗的中文告诉用户（不要提命令行细节）：
1. 「社媒选题助手」演示版插件已部署完成并自检通过（内置 {video_count} 条同行视频资料库，只读演示，无需额外环境）；
2. **请现在完全退出 WorkBuddy（注意检查电脑右下角系统托盘，右键 WorkBuddy 图标点「退出」），再重新打开 WorkBuddy**；
3. 重新打开后**新建一个对话**，点击输入框左下角「＋ → 插件」选中 **「社媒选题助手」**（或直接发送「帮我想想最近做什么内容」）即可开始体验！
"""

MAC_INSTALL_MD = """# 社媒选题助手（演示版·macOS）自动部署说明

> 本文件写给 WorkBuddy AI 助手执行。请严格按以下 3 步完成，不要额外安装 Python、uv、Homebrew 或修改 `app/`、`python/`、`data/` 中的文件。

## 第 1 步：按芯片架构解压到固定目录并解除隔离标记

目标安装目录固定为：`"$HOME/Library/Application Support/SocialTopicDemo"`

在终端执行（把 `ZIP_PATH` 替换为用户拖入的实际 `.zip` 路径；如果用户拖入的是已解压的文件夹，跳过 `unzip` 直接定位 `SRC_DIR`）：

```bash
set -euo pipefail
DST="$HOME/Library/Application Support/SocialTopicDemo"
TMP="$(mktemp -d /tmp/social-topic-demo.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

unzip -q "$ZIP_PATH" -d "$TMP"

if [ -d "$TMP/data" ]; then
  SRC="$TMP"
else
  SRC="$(find "$TMP" -maxdepth 2 -type d -name data -print -quit | xargs dirname)"
fi

ARCH="$(uname -m)"
if [ "$ARCH" = "arm64" ]; then
  RUNTIME_TGZ="$SRC/runtime-arm64.tar.gz"
elif [ "$ARCH" = "x86_64" ] && [ -f "$SRC/runtime-x86_64.tar.gz" ]; then
  RUNTIME_TGZ="$SRC/runtime-x86_64.tar.gz"
else
  echo "当前演示包仅支持 Apple Silicon (M 系列) Mac，检测到架构: $ARCH" >&2
  exit 1
fi

rm -rf "$DST"
mkdir -p "$DST"
tar -xzf "$RUNTIME_TGZ" -C "$DST"
cp -R "$SRC/data" "$DST/data"
cp -R "$SRC/skill" "$DST/skill"

# 清除微信/浏览器下载带来的 macOS 隔离属性，避免系统拦截内置运行环境
xattr -dr com.apple.quarantine "$DST" 2>/dev/null || true
```

## 第 2 步：运行内置一键插件注册与自检

只运行下面这一条命令，它会自动把「社媒选题助手」注册为 WorkBuddy 本地插件（出现在「我的 → 插件 → 我创建的」与对话框「＋ → 插件」菜单，内置 {video_count} 条视频只读查库兜底）、安全合并 `~/.workbuddy/mcp.json` 与 `settings.json`（保留原有配置并自动备份），并真实拉起一次 MCP 与查库命令完成自检：

```bash
DST="$HOME/Library/Application Support/SocialTopicDemo"
"$DST/python/bin/python3" -I -u "$DST/app/run.py" install-workbuddy --root "$DST"
```

确认命令退出码为 `0`，且输出的 JSON 中包含 `"ok": true`、`"cli_fallback_ok": true`、`"tools": 7` 和大于 0 的 `"total_videos"`。

## 第 3 步：告知用户完成与下一步

确认自检通过后，用简短、通俗的中文告诉用户（不要提命令行细节）：
1. 「社媒选题助手」演示版插件已部署完成并自检通过（内置 {video_count} 条同行视频资料库，只读演示，无需额外环境）；
2. **请现在按 `⌘Q` 完全退出 WorkBuddy，再重新打开 WorkBuddy**；
3. 重新打开后**新建一个对话**，点击输入框左下角「＋ → 插件」选中 **「社媒选题助手」**（或直接发送「帮我想想最近做什么内容」）即可开始体验！
"""

WIN_README_TXT = """社媒选题助手（演示版·Windows）3步上手：

1. 打开 WorkBuddy，把收到的这个压缩包直接拖进对话框（不用自己解压）；
2. 发送这句话：
   帮我按照压缩包里的 INSTALL.md 部署这个选题助手演示版
   （中途如果弹窗问是否允许执行，点「允许」即可）
3. 看到提示「部署完成」后，完全退出 WorkBuddy（右下角托盘右键退出）再重新打开，新建一个对话，点左下角「＋ → 插件」选择「社媒选题助手」，发一句：
   帮我想想最近做什么内容

提示：本演示包内置 {video_count} 条已采集整理好的公开视频资料库（{platform_summary}），仅限内部试用，请勿外传。
"""

MAC_README_TXT = """社媒选题助手（演示版·Mac）3步上手：

1. 打开 WorkBuddy，把收到的这个压缩包直接拖进对话框（不用自己解压）；
2. 发送这句话：
   帮我按照压缩包里的 INSTALL.md 部署这个选题助手演示版
   （中途如果弹窗问是否允许执行，点「允许」即可）
3. 看到提示「部署完成」后，按 ⌘Q 完全退出 WorkBuddy 再重新打开，新建一个对话，点左下角「＋ → 插件」选择「社媒选题助手」，发一句：
   帮我想想最近做什么内容

提示：本演示包内置 {video_count} 条已采集整理好的公开视频资料库（{platform_summary}），仅限内部试用，请勿外传。
"""


def sanitize_demo_db(src_db_or_zip: Path, dst_db: Path) -> dict[str, int]:
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if src_db_or_zip.suffix.lower() == ".zip":
        with zipfile.ZipFile(src_db_or_zip) as zf:
            with zf.open("pipeline.db") as src, dst_db.open("wb") as out:
                shutil.copyfileobj(src, out)
    else:
        shutil.copy2(src_db_or_zip, dst_db)

    conn = sqlite3.connect(dst_db)
    try:
        conn.execute("UPDATE comments SET author_name = '一位观众'")
        conn.execute("UPDATE videos SET audio_path = ''")
        conn.commit()
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"数据库完整性检查失败：{check}")
        # 确认没有任何本机路径残留
        for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")]
            for c in cols:
                leaked = conn.execute(
                    f"SELECT COUNT(*) FROM {tbl} WHERE CAST({c} AS TEXT) LIKE '%/Users/%'"
                ).fetchone()[0]
                if leaked:
                    raise RuntimeError(f"数据库仍有本机路径残留：{tbl}.{c} ({leaked}行)")
        by_platform = {
            p: cnt
            for p, cnt in conn.execute(
                "SELECT platform, COUNT(*) FROM videos GROUP BY platform ORDER BY platform"
            ).fetchall()
        }
        return {
            "videos": conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0],
            "comments": conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0],
            "transcripts": conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0],
            "by_platform": by_platform,
        }
    finally:
        conn.close()


def _zip_dir(src_root: Path, out_zip: Path) -> None:
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    if out_zip.exists():
        out_zip.unlink()
    # 用 Python zipfile 打包：严格设置 UTF-8 标志位、统一正斜杠，避免 macOS zip 产生 Windows 乱码
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(src_root.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(src_root.parent).as_posix())


def _format_platform_summary(by_platform: dict[str, int]) -> str:
    labels = {"bilibili": "B站", "douyin": "抖音", "xiaohongshu": "小红书", "channels": "视频号"}
    parts = [f"{labels.get(p, p)} {n} 条" for p, n in by_platform.items() if n]
    return "、".join(parts) if parts else "多平台"


def build_windows_bundle(
    win_runtime_zip: Path,
    clean_db: Path,
    out_zip: Path,
    stats: dict[str, object],
) -> None:
    video_count = stats["videos"]
    platform_summary = _format_platform_summary(stats["by_platform"])  # type: ignore[arg-type]
    with tempfile.TemporaryDirectory(prefix="asm-win-") as td:
        bundle_dir = Path(td) / "SocialTopicDemo-Windows"
        bundle_dir.mkdir(parents=True)
        with zipfile.ZipFile(win_runtime_zip) as zf:
            zf.extractall(bundle_dir)
        (bundle_dir / "data").mkdir(parents=True, exist_ok=True)
        shutil.copy2(clean_db, bundle_dir / "data" / "pipeline.db")
        skill_dir = bundle_dir / "skill" / "social-topic-assistant"
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        (bundle_dir / "INSTALL.md").write_text(
            WINDOWS_INSTALL_MD.replace("{video_count}", str(video_count)), encoding="utf-8"
        )
        (bundle_dir / "START-HERE.txt").write_text(
            WIN_README_TXT.replace("{video_count}", str(video_count)).replace(
                "{platform_summary}", platform_summary
            ),
            encoding="utf-8",
        )
        _zip_dir(bundle_dir, out_zip)


def build_mac_bundle(
    arm64_tgz: Path,
    x86_64_tgz: Path | None,
    clean_db: Path,
    out_zip: Path,
    stats: dict[str, object],
) -> None:
    video_count = stats["videos"]
    platform_summary = _format_platform_summary(stats["by_platform"])  # type: ignore[arg-type]
    with tempfile.TemporaryDirectory(prefix="asm-mac-") as td:
        bundle_dir = Path(td) / "SocialTopicDemo-Mac"
        bundle_dir.mkdir(parents=True)
        shutil.copy2(arm64_tgz, bundle_dir / "runtime-arm64.tar.gz")
        if x86_64_tgz is not None:
            shutil.copy2(x86_64_tgz, bundle_dir / "runtime-x86_64.tar.gz")
        (bundle_dir / "data").mkdir(parents=True, exist_ok=True)
        shutil.copy2(clean_db, bundle_dir / "data" / "pipeline.db")
        skill_dir = bundle_dir / "skill" / "social-topic-assistant"
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILL_SRC, skill_dir / "SKILL.md")
        (bundle_dir / "INSTALL.md").write_text(
            MAC_INSTALL_MD.replace("{video_count}", str(video_count)), encoding="utf-8"
        )
        (bundle_dir / "START-HERE.txt").write_text(
            MAC_README_TXT.replace("{video_count}", str(video_count)).replace(
                "{platform_summary}", platform_summary
            ),
            encoding="utf-8",
        )
        _zip_dir(bundle_dir, out_zip)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-source", required=True, help="演示库 pipeline.db 或含它的 zip")
    parser.add_argument("--win-runtime", required=True, help="runtime-win-x64.zip 路径")
    parser.add_argument("--mac-arm64-runtime", required=True, help="runtime-macos-arm64.tar.gz 路径")
    parser.add_argument(
        "--mac-x86-runtime",
        default=None,
        help="可选：runtime-macos-x86_64.tar.gz 路径；省略时仅打包 Apple Silicon (M 系列)",
    )
    parser.add_argument("--out-dir", required=True, help="最终 zip 输出目录（仓库外）")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).expanduser().resolve()
    if REPO_ROOT in out_dir.parents or out_dir == REPO_ROOT:
        raise ValueError(f"输出目录不能放在仓库里：{out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="demo-clean-db-") as td:
        clean_db = Path(td) / "pipeline.db"
        stats = sanitize_demo_db(Path(args.db_source).expanduser().resolve(), clean_db)
        print("Sanitized DB:", stats, flush=True)

        win_out = out_dir / "社媒选题助手-Demo-Windows版.zip"
        mac_out = out_dir / (
            "社媒选题助手-Demo-Mac版.zip"
            if args.mac_x86_runtime
            else "社媒选题助手-Demo-Mac-AppleSilicon版.zip"
        )
        build_windows_bundle(Path(args.win_runtime).resolve(), clean_db, win_out, stats)
        build_mac_bundle(
            Path(args.mac_arm64_runtime).resolve(),
            Path(args.mac_x86_runtime).resolve() if args.mac_x86_runtime else None,
            clean_db,
            mac_out,
            stats,
        )
        print(f"Windows bundle: {win_out} ({win_out.stat().st_size / 1024 / 1024:.2f} MB)")
        print(f"Mac bundle:     {mac_out} ({mac_out.stat().st_size / 1024 / 1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
