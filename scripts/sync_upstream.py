#!/usr/bin/env python3
"""一键跟进上游 Aliothmoon/MAA-Meow 新版本：拉取/切换 -> 兼容性预检 -> 幂等合入 -> 输出最小改动报告。

示例：
  python scripts/sync_upstream.py --ref v0.30.2 --workdir .tmp-upstream
  python scripts/sync_upstream.py --upstream-dir /path/to/MAA-Meow --apply
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from apply_overlay import apply_injections, copy_overlay_dirs, load_manifest  # noqa: E402
from check_compat import run_compat_check  # noqa: E402


def run_git(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git"] + args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def prepare_upstream_checkout(repo_url: str, ref: str, workdir: Path) -> str:
    if not (workdir / ".git").exists():
        workdir.parent.mkdir(parents=True, exist_ok=True)
        rc, _, err = run_git(["clone", "--depth", "1", "--branch", ref, repo_url, str(workdir)])
        if rc != 0:
            # ref 可能是 commit hash，回退到先浅克隆再 fetch
            rc2, _, err2 = run_git(["clone", "--depth", "1", repo_url, str(workdir)])
            if rc2 != 0:
                raise RuntimeError(f"git clone 失败: {err or err2}")
            rc3, _, err3 = run_git(["fetch", "--depth", "1", "origin", ref], cwd=workdir)
            if rc3 != 0:
                raise RuntimeError(f"git fetch {ref} 失败: {err3}")
            rc4, _, err4 = run_git(["checkout", "FETCH_HEAD"], cwd=workdir)
            if rc4 != 0:
                raise RuntimeError(f"git checkout {ref} 失败: {err4}")
    else:
        run_git(["reset", "--hard", "HEAD"], cwd=workdir)
        run_git(["clean", "-fd"], cwd=workdir)
        rc, _, err = run_git(["fetch", "--depth", "1", "origin", ref], cwd=workdir)
        if rc != 0:
            raise RuntimeError(f"git fetch {ref} 失败: {err}")
        rc2, _, err2 = run_git(["checkout", "FETCH_HEAD"], cwd=workdir)
        if rc2 != 0:
            raise RuntimeError(f"git checkout {ref} 失败: {err2}")

    _, commit, _ = run_git(["rev-parse", "--short", "HEAD"], cwd=workdir)
    return commit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="一键同步上游 MAA-Meow、做兼容预检并合入 CLI 扩展包")
    parser.add_argument("--repo", default="https://github.com/Aliothmoon/MAA-Meow.git", help="上游仓库 URL")
    parser.add_argument("--ref", default="main", help="要同步的上游 tag/branch/commit（默认 main）")
    parser.add_argument("--workdir", default=str(ROOT / ".tmp-upstream"), help="自动克隆使用的本地工作目录")
    parser.add_argument("--upstream-dir", default="", help="若已有本地上游目录，直接在此目录检查/合入，不执行 git clone")
    parser.add_argument("--check-only", action="store_true", help="仅做兼容性预检与干跑，不改写上游目录")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON 格式输出")
    args = parser.parse_args(argv)

    manifest = load_manifest()
    commit = ""
    if args.upstream_dir:
        upstream = Path(args.upstream_dir).resolve()
        if (upstream / ".git").exists():
            _, commit, _ = run_git(["rev-parse", "--short", "HEAD"], cwd=upstream)
    else:
        upstream = Path(args.workdir).resolve()
        commit = prepare_upstream_checkout(args.repo, args.ref, upstream)

    compat = run_compat_check(upstream)
    apply_result = None
    diff_stat = ""

    if compat["ok"]:
        copied = copy_overlay_dirs(upstream, manifest, dry_run=args.check_only)
        injections = apply_injections(upstream, manifest, dry_run=args.check_only)
        apply_result = {"copied_files": copied, "injections": injections}
        if not args.check_only and (upstream / ".git").exists():
            _, diff_stat, _ = run_git(["diff", "--stat"], cwd=upstream)

    report = {
        "ok": compat["ok"],
        "upstream_dir": str(upstream),
        "ref": args.ref,
        "commit": commit,
        "check_only": args.check_only,
        "compat": compat,
        "apply": apply_result,
        "upstream_modified_diff_stat": diff_stat,
    }

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"上游目录: {upstream} (ref={args.ref}, commit={commit or 'N/A'})")
        print(f"兼容预检: {compat['passed']}/{compat['checked']} 通过")
        print(f"动态任务类型 ({len(compat['discovered_task_types'])}): {', '.join(compat['discovered_task_types'])}")
        if not compat["ok"]:
            for f in compat["failures"]:
                print(f"  ❌ {f['file']}: {f['missing_patterns']}")
            for af in compat["anchor_failures"]:
                print(f"  ❌ 锚点 {af['id']} ({af['file']}): {af['reason']}")
        else:
            print(f"扩展包文件: {len(apply_result['copied_files'])} 个（独立目录，0 冲突）")
            for inj in apply_result["injections"]:
                print(f"注入锚点: {inj['file']} -> {inj['status']}")
            if diff_stat:
                print("--- 上游原有文件改动统计 ---")
                print(diff_stat)
            print("✅ 跟版就绪，可直接执行 ./gradlew assembleRelease 或交给 GitHub Actions 出包。")

    return 0 if compat["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
