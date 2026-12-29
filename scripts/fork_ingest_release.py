#!/usr/bin/env python3
"""Ingest an upstream decky-colores release, replay fork feature commits,
redirect self_updater.py to the fork, verify backend + frontend tests,
and build Colores.zip.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ASSET_CANDIDATES = ("Colores.zip",)
PLUGIN_DIR_NAME = "Colores"
OUTPUT_ZIP_NAME = "Colores.zip"
PAYLOAD_ENTRIES = (
    "dist",
    "main.py",
    "plugin.json",
    "package.json",
    "README.md",
    "LICENSE",
    "py_modules",
    "assets",
)
PYTEST_SUITES = (
    "tests/test_asus_ally_hid.py",
    "tests/test_device.py",
    "tests/test_device_profiles.py",
    "tests/test_hid_adapters.py",
    "tests/test_main_routing.py",
)


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=check)


def api_json(url: str, token: str | None) -> tuple[int, dict]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "colores-fork-ingest",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"message": body}


def find_zip_asset(release: dict) -> dict | None:
    for asset in release.get("assets") or []:
        if asset.get("name") in ASSET_CANDIDATES:
            return asset
    return None


def copy_payload(repo_dir: Path, staged_plugin: Path) -> None:
    staged_plugin.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*.map")
    for entry in PAYLOAD_ENTRIES:
        src = repo_dir / entry
        if not src.exists():
            raise RuntimeError(f"Expected payload entry missing: {entry}")
        dst = staged_plugin / entry
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=False, ignore=ignore)
        else:
            shutil.copy2(src, dst)


def create_zip_preserving_modes(staging_parent: Path, folder_name: str, out_zip: Path) -> None:
    root = staging_parent / folder_name
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(root.rglob("*")):
            arcname = path.relative_to(staging_parent).as_posix()
            st = path.stat()
            if path.is_dir():
                info = zipfile.ZipInfo(arcname + "/")
                info.external_attr = (st.st_mode & 0xFFFF) << 16
                zf.writestr(info, b"")
            else:
                info = zipfile.ZipInfo.from_file(path, arcname)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (st.st_mode & 0xFFFF) << 16
                with open(path, "rb") as fh:
                    zf.writestr(info, fh.read())


def write_github_output(values: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream-repo", default="Hooandee/decky-colores")
    parser.add_argument("--fork-repo", required=True)
    parser.add_argument("--feature-branch", default="feat/x20-pr234")
    parser.add_argument("--upstream-tag", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    fork_owner = args.fork_repo.split("/", 1)[0]
    upstream_owner = args.upstream_repo.split("/", 1)[0]
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Resolve upstream release.
    if args.upstream_tag:
        rel_url = f"https://api.github.com/repos/{args.upstream_repo}/releases/tags/{args.upstream_tag}"
    else:
        rel_url = f"https://api.github.com/repos/{args.upstream_repo}/releases/latest"
    status, upstream_rel = api_json(rel_url, token)
    if status != 200:
        raise RuntimeError(f"Failed to query {rel_url}: HTTP {status} {upstream_rel}")
    if upstream_rel.get("draft") or upstream_rel.get("prerelease"):
        print("Upstream release is draft/prerelease; skipping.")
        write_github_output({"should_publish": "false"})
        return 0
    tag = str(upstream_rel["tag_name"])
    if find_zip_asset(upstream_rel) is None:
        print(f"Upstream release {tag} has no {OUTPUT_ZIP_NAME} asset yet; skipping.")
        write_github_output({"should_publish": "false"})
        return 0

    # 2. Check whether fork already published this tag.
    fork_rel_url = f"https://api.github.com/repos/{args.fork_repo}/releases/tags/{tag}"
    fork_status, fork_rel = api_json(fork_rel_url, token)
    if (
        not args.force
        and fork_status == 200
        and not fork_rel.get("draft")
        and find_zip_asset(fork_rel) is not None
    ):
        print(f"Fork already published {tag} with {OUTPUT_ZIP_NAME}; nothing to do.")
        write_github_output({"should_publish": "false", "tag_name": tag})
        return 0

    with tempfile.TemporaryDirectory(prefix="colores-ingest-") as tmp:
        tmp_path = Path(tmp)
        repo_dir = tmp_path / "repo"

        # 3. Clone upstream tag + fork feature branch.
        upstream_git = f"https://github.com/{args.upstream_repo}.git"
        fork_git = (
            f"https://x-access-token:{token}@github.com/{args.fork_repo}.git"
            if token
            else f"https://github.com/{args.fork_repo}.git"
        )
        run(["git", "init", str(repo_dir)])
        run(["git", "config", "user.name", "github-actions[bot]"], cwd=repo_dir)
        run(
            ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
            cwd=repo_dir,
        )
        run(["git", "remote", "add", "upstream", upstream_git], cwd=repo_dir)
        run(["git", "remote", "add", "fork", fork_git], cwd=repo_dir)
        run(["git", "fetch", "upstream", f"refs/tags/{tag}:refs/tags/{tag}"], cwd=repo_dir)
        run(["git", "fetch", "fork", f"refs/heads/{args.feature_branch}:refs/heads/fork-feature"], cwd=repo_dir)

        # 4. Replay feature branch commits onto the upstream tag unless already merged upstream.
        cherry = run(["git", "cherry", tag, "fork-feature"], cwd=repo_dir)
        pending_commits = [line for line in cherry.stdout.splitlines() if line.startswith("+ ")]
        feature_applied = False
        if pending_commits:
            merge_base = run(["git", "merge-base", tag, "fork-feature"], cwd=repo_dir).stdout.strip()
            if not merge_base:
                raise RuntimeError(f"No common ancestor between {tag} and {args.feature_branch}")
            run(["git", "checkout", "-B", "release-build", "fork-feature"], cwd=repo_dir)
            rebase = run(["git", "rebase", "--onto", tag, merge_base, "release-build"], cwd=repo_dir, check=False)
            if rebase.returncode != 0:
                conflicts = run(
                    ["git", "diff", "--name-only", "--diff-filter=U"], cwd=repo_dir, check=False
                ).stdout.strip()
                raise RuntimeError(
                    f"Rebase of {args.feature_branch} onto {tag} failed!\n"
                    f"Conflicting files:\n{conflicts}\n{rebase.stdout}\n{rebase.stderr}"
                )
            feature_applied = True
            print(f"Rebased {len(pending_commits)} commit(s) from {args.feature_branch} onto {tag}.")
        else:
            run(["git", "checkout", "-B", "release-build", tag], cwd=repo_dir)
            print(f"All commits from {args.feature_branch} are already present in {tag}.")

        # 5. Redirect self_updater.py to the fork owner.
        updater_path = repo_dir / "py_modules" / "self_updater.py"
        updater_src = updater_path.read_text(encoding="utf-8")
        needle = f'_GITHUB_OWNER = "{upstream_owner}"'
        replacement = f'_GITHUB_OWNER = "{fork_owner}"'
        if updater_src.count(needle) != 1:
            raise RuntimeError(
                f"Expected exactly one occurrence of {needle!r} in py_modules/self_updater.py"
            )
        updater_path.write_text(updater_src.replace(needle, replacement, 1), encoding="utf-8")
        run(["git", "add", "py_modules/self_updater.py"], cwd=repo_dir)
        run(
            ["git", "commit", "-m", f"chore(fork): redirect self-updater to {fork_owner} for {tag}"],
            cwd=repo_dir,
        )

        # 6. Verify backend tests + frontend typecheck, tests, and build.
        existing_suites = [s for s in PYTEST_SUITES if (repo_dir / s).is_file()]
        if existing_suites:
            pt = run([sys.executable, "-m", "pytest", "-q", *existing_suites], cwd=repo_dir, check=False)
            print(pt.stdout)
            if pt.returncode != 0:
                raise RuntimeError(f"pytest failed:\n{pt.stdout}\n{pt.stderr}")

        for step in (
            ["pnpm", "install", "--no-frozen-lockfile"],
            ["pnpm", "typecheck"],
            ["pnpm", "test:i18n"],
            ["pnpm", "test:fe"],
            ["pnpm", "build"],
        ):
            res = run(step, cwd=repo_dir, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"{' '.join(step)} failed:\n{res.stdout}\n{res.stderr}")

        # 7. Stage and package Colores.zip.
        staging = tmp_path / "staging"
        staged_plugin = staging / PLUGIN_DIR_NAME
        copy_payload(repo_dir, staged_plugin)

        staged_updater = (staged_plugin / "py_modules" / "self_updater.py").read_text(encoding="utf-8")
        if replacement not in staged_updater:
            raise RuntimeError("Staged self_updater.py is missing fork owner redirect!")

        out_zip = out_dir / OUTPUT_ZIP_NAME
        create_zip_preserving_modes(staging, PLUGIN_DIR_NAME, out_zip)

        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            assert f"{PLUGIN_DIR_NAME}/main.py" in names
            assert f"{PLUGIN_DIR_NAME}/dist/index.js" in names
            assert f"{PLUGIN_DIR_NAME}/py_modules/self_updater.py" in names

        # 8. Push release tag pointing to the exact rebased + redirected commit.
        commit_sha = run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        if token:
            run(["git", "tag", "-f", tag, "HEAD"], cwd=repo_dir)
            run(["git", "push", "fork", f"refs/tags/{tag}", "--force"], cwd=repo_dir)

        upstream_body = str(upstream_rel.get("body") or "").strip()
        fork_note = (
            f"\n\n---\n_Fork build of `{args.upstream_repo}@{tag}`"
            + (f" with `{args.feature_branch}` applied" if feature_applied else " (feature already upstream)")
            + f" and in-app updates pointed to `{args.fork_repo}`._\n"
        )
        notes_path = out_dir / "release-notes.md"
        notes_path.write_text((upstream_body + fork_note).lstrip(), encoding="utf-8")

        release_title = str(upstream_rel.get("name") or tag)
        write_github_output(
            {
                "should_publish": "true",
                "tag_name": tag,
                "release_title": release_title,
                "zip_path": str(out_zip),
                "notes_path": str(notes_path),
                "commit_sha": commit_sha,
                "feature_applied": "true" if feature_applied else "false",
            }
        )
        print(f"Prepared {out_zip} for {args.fork_repo}@{tag} (commit {commit_sha[:8]}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
