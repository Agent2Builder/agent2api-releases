import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from website_release_common import (
    MAX_INSTALLER_BYTES, expected_file_count, expected_names, file_sha256, gh_api, redact,
    release_path, repository, summary, validate_tag,
)


SOURCE_REPO = "aimod-cc/Agent2API"
RELEASE_ARTIFACT_NAMES = {
    "windows-nsis",
    "macos-universal",
    "linux-desktop",
    "linux-server-amd64",
    "linux-server-arm64",
    "windows-server-amd64",
    "android-apk",
    "ios-ipa",
}


def parse_overlay_run_ids(raw):
    if not raw or not raw.strip():
        return []
    ids = [part.strip() for part in re.split(r"[\s,]+", raw.strip()) if part.strip()]
    for run_id in ids:
        if not run_id.isdigit() or not 0 < int(run_id) < 10 ** 20:
            raise RuntimeError(f"补跑构建编号无效：{run_id}")
    return ids


def validate_single_run(repo, run_id, require_success=True):
    if not run_id.isdigit() or not 0 < int(run_id) < 10 ** 20:
        raise RuntimeError(f"请提供有效的 Release 构建编号：{run_id}")
    run = gh_api(f"repos/{repo}/actions/runs/{run_id}")
    if (run.get("repository", {}).get("full_name") != repo
        or run.get("head_branch") != "main"
        or run.get("path") != ".github/workflows/release.yml"
        or run.get("status") != "completed"
        or run.get("event") not in ("repository_dispatch", "workflow_dispatch")):
        raise RuntimeError(f"构建 {run_id} 不是本仓库 main 分支上已完成的 Release 工作流")
    if require_success and run.get("conclusion") != "success":
        raise RuntimeError(f"构建 {run_id} 未成功完成（结果：{run.get('conclusion')}），拒绝发布")
    return run


def validate_run(run_id, overlay_raw=""):
    repo = repository()
    overlays = parse_overlay_run_ids(overlay_raw)
    if overlays:
        base_run = validate_single_run(repo, run_id, require_success=False)
        summary(f"基础构建已核对（允许补跑叠加）：{run_id}（状态：{base_run.get('conclusion')}）")
        for overlay_id in overlays:
            if overlay_id == run_id:
                raise RuntimeError("补跑构建编号不能与原始构建编号相同")
            validate_single_run(repo, overlay_id, require_success=True)
            summary(f"单平台补跑构建已核对通过：{overlay_id}")
    else:
        validate_single_run(repo, run_id, require_success=True)
        summary(f"原始构建已核对：{run_id}")


def apply_overlays(directory, overlay_raw):
    repo = repository()
    overlays = parse_overlay_run_ids(overlay_raw)
    if not overlays:
        return
    directory.mkdir(parents=True, exist_ok=True)
    for overlay_id in overlays:
        validate_single_run(repo, overlay_id, require_success=True)
        data = gh_api(f"repos/{repo}/actions/runs/{overlay_id}/artifacts?per_page=100")
        matched = [
            item["name"]
            for item in data.get("artifacts", [])
            if not item.get("expired") and item.get("name") in RELEASE_ARTIFACT_NAMES
        ]
        if not matched:
            raise RuntimeError(f"补跑构建 {overlay_id} 未产出任何可发布的平台附件（可选：{', '.join(sorted(RELEASE_ARTIFACT_NAMES))}）")
        for name in matched:
            target = directory / name
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
            command = [
                "gh", "run", "download", overlay_id,
                "--repo", repo,
                "--name", name,
                "--dir", str(target),
            ]
            result = subprocess.run(command, capture_output=True, timeout=600)
            if result.returncode:
                raise RuntimeError(
                    f"下载补跑产物 {overlay_id}/{name} 失败："
                    + redact(result.stderr.decode("utf-8", errors="replace"))
                )
            summary(f"已叠加单平台补跑产物：{overlay_id} → {name}")


def artifacts(directory, tag):
    files = []
    for name in expected_names(tag):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"缺少原始构建文件：{name}")
        size = path.stat().st_size
        if not 0 < size <= MAX_INSTALLER_BYTES:
            raise RuntimeError(f"文件大小超出官网限制：{name}")
        files.append({"path": path, "name": name, "size": size, "digest": f"sha256:{file_sha256(path)}"})
    return files


def source_notes(notes):
    return notes.rstrip("\r\n")


def matches(asset, file):
    return asset.get("size") == file["size"] and asset.get("digest") == file["digest"]


def upload(tag, path, repo, replace=False):
    command = ["gh", "release", "upload", tag, str(path), "--repo", repo]
    if replace:
        command.append("--clobber")
    result = subprocess.run(command, capture_output=True, timeout=600)
    if result.returncode:
        raise RuntimeError(f"{path.name} 上传到 GitHub 失败：" + redact(result.stderr.decode("utf-8", errors="replace")))
    summary(f"GitHub 文件已上传：{repo} / {path.name}")


def publish(args, mirror=False):
    repository()
    repo = SOURCE_REPO if mirror else repository()
    tag = validate_tag(args.tag)
    files = artifacts(args.directory, tag)
    notes = (args.directory / "notes.md").read_text(encoding="utf-8")
    if not notes.strip() or len(notes) > 60000:
        raise RuntimeError("源码 tag 的发布正文为空或超过限制")
    expected_count = expected_file_count(tag)
    prerelease = "-" in tag.split("+", 1)[0]
    release = gh_api(release_path(repo, tag), allow_missing=True)
    if release and not release.get("draft"):
        if release.get("prerelease") is not prerelease or source_notes(release.get("body") or "") != source_notes(notes):
            raise RuntimeError(f"{repo} 已公开版本的通道或正文不一致，未改写原发布")
        assets = release.get("assets", [])
        if len(assets) != expected_count:
            raise RuntimeError(f"{repo} 已公开的版本附件不完整，未自动覆盖")
        for file in files:
            asset = next((asset for asset in assets if asset.get("name") == file["name"]), None)
            if not asset or not matches(asset, file):
                raise RuntimeError(f"{repo} 已公开的 {file['name']} 与原始构建不一致，未覆盖")
        summary(f"GitHub 已公开版本与本轮构建一致，跳过重复上传：{repo} / {tag}")
        return
    if release is None:
        release = gh_api(f"repos/{repo}/releases", method="POST", payload={
            "tag_name": tag, "name": tag, "body": notes, "draft": True, "prerelease": prerelease,
        })
    for file in files:
        asset = next((asset for asset in release.get("assets", []) if asset.get("name") == file["name"]), None)
        if asset and matches(asset, file):
            summary(f"草稿文件已校验一致，跳过上传：{file['name']}")
        else:
            upload(tag, file["path"], repo, replace=asset is not None)
    for attempt in range(5):
        current = gh_api(f"repos/{repo}/releases/{release['id']}")
        if current.get("draft") is not True:
            raise RuntimeError("上传期间 GitHub 版本已被公开，停止继续修改")
        assets = current.get("assets", [])
        if (len(assets) == expected_count
            and all(any(asset.get("name") == file["name"] and matches(asset, file) for asset in assets) for file in files)):
            break
        if attempt == 4:
            raise RuntimeError("GitHub 草稿附件尚未齐全或完整文件校验不匹配，未公开发布")
        time.sleep(3)
    current = gh_api(f"repos/{repo}/releases/{release['id']}")
    if not current.get("draft"):
        raise RuntimeError("上传期间 GitHub 版本已被公开，停止继续修改")
    gh_api(f"repos/{repo}/releases/{release['id']}", method="PATCH", payload={
        "name": tag, "body": notes, "draft": False, "prerelease": prerelease,
    })
    published = gh_api(release_path(repo, tag))
    if (published.get("draft") is not False or published.get("prerelease") is not prerelease
        or source_notes(published.get("body") or "") != source_notes(notes)):
        raise RuntimeError("GitHub 公开版本的状态或正文与源码不一致")
    summary(f"GitHub 版本已公开：{repo} / {tag}，{expected_count} 份文件完整性校验通过。")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    validate_cmd = commands.add_parser("validate-run")
    validate_cmd.add_argument("--run-id", required=True)
    validate_cmd.add_argument("--overlay-run-ids", default="")
    overlay_cmd = commands.add_parser("apply-overlays")
    overlay_cmd.add_argument("--directory", type=Path, required=True)
    overlay_cmd.add_argument("--overlay-run-ids", required=True)
    for name in ("publish", "mirror"):
        command = commands.add_parser(name)
        command.add_argument("--tag", required=True)
        command.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "validate-run":
        validate_run(args.run_id, args.overlay_run_ids)
    elif args.command == "apply-overlays":
        apply_overlays(args.directory, args.overlay_run_ids)
    else:
        publish(args, mirror=args.command == "mirror")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("::error::" + redact(str(error)), file=sys.stderr)
        sys.exit(1)
