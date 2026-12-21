#!/usr/bin/env python3
"""幂等合入 / 校验 / 还原 MAA-Meow CLI 极薄扩展包。

设计原则：
- 新增代码全部放在独立包 com.aliothmoon.maameow.cli，不污染上游其他目录；
- 上游原有文件仅依据 overlay/manifest.json 精确注入 1 行引导锚点；
- 支持重复执行（幂等）、--check（只检查不修改）与 --revert（干净回滚）。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OVERLAY_DIR = ROOT / "overlay"
MANIFEST_PATH = OVERLAY_DIR / "manifest.json"


def load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def copy_overlay_dirs(upstream: Path, manifest: dict, dry_run: bool = False) -> list[str]:
    copied: list[str] = []
    for rel in manifest.get("copy_dirs", []):
        src_dir = OVERLAY_DIR / rel
        dst_dir = upstream / rel
        if not src_dir.is_dir():
            raise FileNotFoundError(f"overlay 源目录不存在: {src_dir}")
        for src_file in sorted(src_dir.rglob("*")):
            if not src_file.is_file():
                continue
            rel_file = src_file.relative_to(OVERLAY_DIR)
            dst_file = upstream / rel_file
            copied.append(str(rel_file).replace("\\", "/"))
            if not dry_run:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
    return copied


def apply_injections(upstream: Path, manifest: dict, dry_run: bool = False) -> list[dict]:
    results: list[dict] = []
    for inj in manifest.get("injections", []):
        target = upstream / inj["file"]
        if not target.is_file():
            raise FileNotFoundError(f"上游目标文件不存在: {target}")
        text = target.read_text(encoding="utf-8")
        marker = inj["marker"]
        snippet = inj["snippet"]
        anchor = inj["anchor"]
        position = inj.get("position", "after")

        if marker in text:
            results.append({"id": inj["id"], "file": inj["file"], "status": "already_applied"})
            continue

        count = text.count(anchor)
        if count == 0:
            raise RuntimeError(
                f"锚点未找到（上游可能已重构）: id={inj['id']} file={inj['file']} anchor={anchor!r}"
            )
        if count > 1:
            raise RuntimeError(
                f"锚点匹配多处（{count} 处），请收窄锚点: id={inj['id']} file={inj['file']}"
            )

        newline = "\r\n" if "\r\n" in text else "\n"
        if position == "after":
            replacement = f"{anchor}{newline}{snippet}"
        elif position == "before":
            replacement = f"{snippet}{newline}{anchor}"
        else:
            raise ValueError(f"不支持的 position: {position}")

        updated = text.replace(anchor, replacement, 1)
        if not dry_run:
            target.write_text(updated, encoding="utf-8")
        results.append({"id": inj["id"], "file": inj["file"], "status": "injected"})
    return results


def revert_overlay(upstream: Path, manifest: dict, dry_run: bool = False) -> dict:
    removed_dirs: list[str] = []
    reverted_injections: list[dict] = []

    for rel in manifest.get("copy_dirs", []):
        dst_dir = upstream / rel
        if dst_dir.exists():
            removed_dirs.append(rel)
            if not dry_run:
                shutil.rmtree(dst_dir)

    for inj in manifest.get("injections", []):
        target = upstream / inj["file"]
        if not target.is_file():
            continue
        text = target.read_text(encoding="utf-8")
        marker = inj["marker"]
        if marker not in text:
            reverted_injections.append({"id": inj["id"], "file": inj["file"], "status": "not_present"})
            continue
        lines = text.splitlines(keepends=True)
        new_lines = [ln for ln in lines if marker not in ln]
        if not dry_run:
            target.write_text("".join(new_lines), encoding="utf-8")
        reverted_injections.append({"id": inj["id"], "file": inj["file"], "status": "reverted"})

    return {"removed_dirs": removed_dirs, "injections": reverted_injections}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将 MAA-Meow CLI 极薄扩展包合入上游源码树")
    parser.add_argument("--upstream", required=True, help="上游 Aliothmoon/MAA-Meow 本地源码目录")
    parser.add_argument("--check", action="store_true", help="干跑校验锚点，不写入任何文件")
    parser.add_argument("--revert", action="store_true", help="撤销已合入的扩展包与锚点注入")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON 格式输出")
    args = parser.parse_args(argv)

    upstream = Path(args.upstream).resolve()
    if not upstream.is_dir():
        print(f"❌ 上游目录不存在: {upstream}", file=sys.stderr)
        return 2

    manifest = load_manifest()
    try:
        if args.revert:
            summary = revert_overlay(upstream, manifest, dry_run=args.check)
            summary["ok"] = True
            summary["mode"] = "revert"
            summary["dry_run"] = args.check
        else:
            copied = copy_overlay_dirs(upstream, manifest, dry_run=args.check)
            injections = apply_injections(upstream, manifest, dry_run=args.check)
            summary = {
                "ok": True,
                "mode": "apply",
                "dry_run": args.check,
                "upstream": str(upstream),
                "copied_files": copied,
                "injections": injections,
            }
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        if args.as_json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            print(f"❌ {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        if args.revert:
            print(f"✅ 已还原扩展包（dry_run={args.check}）：删除目录 {len(summary['removed_dirs'])} 个")
            for item in summary["injections"]:
                print(f"  - {item['file']}: {item['status']}")
        else:
            print(f"✅ 扩展包合入完成（dry_run={args.check}）：复制文件 {len(summary['copied_files'])} 个")
            for item in summary["injections"]:
                print(f"  - 注入 {item['file']} [{item['id']}]: {item['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
