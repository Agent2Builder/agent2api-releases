#!/usr/bin/env python3
"""清理 GitHub Actions 仓库中的过期/被替代缓存，防止触达 10 GB 上限后误驱逐热缓存。

清理策略（保守且对并发安全）：
  1. `v0-rust-*`：按 `(ref, 平台/架构槽位)` 分组，每组仅保留最新 1 份，清理更早的过期版本。
  2. `gradle-home-v2|*`：按 `(ref, 槽位)` 分组，每组仅保留最新 1 份。
  3. `node-cache-*`：按 `(ref, OS)` 分组，每组按最近访问时间保留最新 2 份
     （桌面端与手机端各对应一组 lock 文件，避免互相误删）。
  4. `index-buildkit-*`：按 `(ref, scope)` 分组，每组仅保留最新 1 份。
  5. `buildkit-blob-*`：若最近访问时间早于最新保留的 `index-buildkit-*` 创建时间超过 2 小时，
     且自身最后访问距今超过 2 小时，视为已被替换的孤立层并清理。
  6. 兜底阈值（默认 7.5 GB）：执行完以上精确去重后若仍超阈值，按最近访问时间从旧到新清理
     非受保护条目，尽量为下一次构建预留充足空间。

用法：
  python3 .github/scripts/prune-caches.py --repo Agent2Builder/agent2api-releases --dry-run
  python3 .github/scripts/prune-caches.py --repo Agent2Builder/agent2api-releases
  python3 .github/scripts/prune-caches.py --self-test
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
import subprocess
import sys
from typing import Any

RUST_KEY_RE = re.compile(r"^(v0-rust-.+)-[0-9a-f]{8}-[0-9a-f]{8}$")
GRADLE_HOME_RE = re.compile(r"^(gradle-home-v2\|.+)-[0-9a-f]{40}$")
NODE_KEY_RE = re.compile(r"^(node-cache-[^-]+-[^-]+-npm)-[0-9a-f]{64}$")
BUILDKIT_INDEX_RE = re.compile(r"^(index-buildkit-[^#]+)#\d+$")


def parse_iso(ts: str) -> datetime:
    if not ts:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fmt_mb(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def fmt_gb(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def plan_deletions(
    caches: list[dict[str, Any]],
    *,
    now: datetime,
    keep_rust: int = 1,
    keep_node: int = 2,
    keep_gradle_home: int = 1,
    keep_buildkit_index: int = 1,
    buildkit_grace_hours: int = 2,
    max_total_bytes: int = int(7.5 * 1024 * 1024 * 1024),
) -> tuple[list[tuple[dict[str, Any], str]], set[int]]:
    """返回 (待删条目及原因列表, 受保护不可误删的 cache id 集合)。"""
    to_delete: dict[int, tuple[dict[str, Any], str]] = {}
    protected: set[int] = set()

    rust_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    gradle_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    node_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    bk_index_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    bk_blobs: list[dict[str, Any]] = []

    for c in caches:
        key = str(c.get("key") or "")
        ref = str(c.get("ref") or "")
        if m := RUST_KEY_RE.match(key):
            rust_groups[(ref, m.group(1))].append(c)
        elif m := GRADLE_HOME_RE.match(key):
            gradle_groups[(ref, m.group(1))].append(c)
        elif m := NODE_KEY_RE.match(key):
            node_groups[(ref, m.group(1))].append(c)
        elif m := BUILDKIT_INDEX_RE.match(key):
            bk_index_groups[(ref, m.group(1))].append(c)
        elif key.startswith("buildkit-blob-"):
            bk_blobs.append(c)

    def keep_latest(
        groups: dict[tuple[str, str], list[dict[str, Any]]],
        keep_n: int,
        sort_field: str,
        reason: str,
        protect_kept: bool = False,
    ) -> list[dict[str, Any]]:
        kept_all: list[dict[str, Any]] = []
        for items in groups.values():
            ordered = sorted(
                items,
                key=lambda x: (
                    parse_iso(str(x.get(sort_field) or "")),
                    parse_iso(str(x.get("created_at") or "")),
                    int(x.get("id") or 0),
                ),
                reverse=True,
            )
            for item in ordered[:keep_n]:
                kept_all.append(item)
                if protect_kept:
                    protected.add(int(item["id"]))
            for item in ordered[keep_n:]:
                to_delete[int(item["id"])] = (item, reason)
        return kept_all

    keep_latest(rust_groups, keep_rust, "created_at", "superseded-rust", protect_kept=True)
    keep_latest(gradle_groups, keep_gradle_home, "created_at", "superseded-gradle-home", protect_kept=True)
    keep_latest(node_groups, keep_node, "last_accessed_at", "superseded-node", protect_kept=True)
    kept_indexes = keep_latest(
        bk_index_groups, keep_buildkit_index, "created_at", "superseded-buildkit-index", protect_kept=True
    )

    grace = timedelta(hours=buildkit_grace_hours)
    if kept_indexes:
        # 只要某 blob 在所有保留 index 中最早一个建立前 2 小时以后都没再被访问，
        # 且距离当前时间也超过 2 小时（避开正在运行中的构建），即可判定为孤立历史层。
        ref_cutoff = min(parse_iso(str(idx.get("created_at") or "")) for idx in kept_indexes) - grace
        now_cutoff = now - grace
        for blob in bk_blobs:
            last_acc = parse_iso(str(blob.get("last_accessed_at") or blob.get("created_at") or ""))
            if last_acc < ref_cutoff and last_acc < now_cutoff:
                to_delete[int(blob["id"])] = (blob, "orphaned-buildkit-blob")
    else:
        # 仓库中已没有任何 BuildKit index 时，清理超过宽限期的孤立 blob。
        now_cutoff = now - grace
        for blob in bk_blobs:
            last_acc = parse_iso(str(blob.get("last_accessed_at") or blob.get("created_at") or ""))
            if last_acc < now_cutoff:
                to_delete[int(blob["id"])] = (blob, "orphaned-buildkit-blob")

    # 兜底阈值检查：确保清理后总占用低于 max_total_bytes
    remaining = [c for c in caches if int(c["id"]) not in to_delete]
    remaining_bytes = sum(int(c.get("size_in_bytes") or 0) for c in remaining)
    if remaining_bytes > max_total_bytes:
        # 优先清理未受保护且距今超过宽限期的条目（buildkit blob 优先于其他）
        now_cutoff = now - grace
        candidates = [
            c
            for c in remaining
            if int(c["id"]) not in protected
            and parse_iso(str(c.get("last_accessed_at") or c.get("created_at") or "")) < now_cutoff
        ]
        candidates.sort(
            key=lambda x: (
                0 if str(x.get("key") or "").startswith("buildkit-blob-") else 1,
                parse_iso(str(x.get("last_accessed_at") or x.get("created_at") or "")),
            )
        )
        for c in candidates:
            if remaining_bytes <= max_total_bytes:
                break
            to_delete[int(c["id"])] = (c, "over-quota-lru")
            remaining_bytes -= int(c.get("size_in_bytes") or 0)

    ordered_deletions = sorted(
        to_delete.values(),
        key=lambda pair: (pair[1], -int(pair[0].get("size_in_bytes") or 0), int(pair[0]["id"])),
    )
    return ordered_deletions, protected


def gh_api(endpoint: str, method: str = "GET") -> Any:
    cmd = ["gh", "api", "-X", method, endpoint]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {method} {endpoint} 失败: {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def fetch_all_caches(repo: str) -> list[dict[str, Any]]:
    caches: list[dict[str, Any]] = []
    page = 1
    while True:
        data = gh_api(f"repos/{repo}/actions/caches?per_page=100&page={page}")
        items = data.get("actions_caches") or []
        if not items:
            break
        caches.extend(items)
        if len(items) < 100:
            break
        page += 1
    return caches


def run_self_test() -> None:
    now = datetime(2026, 12, 27, 5, 0, tzinfo=timezone.utc)
    sample = [
        # Rust: 同槽位两份，应保留 12-26 删除 12-23
        {
            "id": 1,
            "ref": "refs/heads/main",
            "key": "v0-rust-windows-Windows_NT-x64-fc181d30-95eb5dae",
            "size_in_bytes": 750 * 1024 * 1024,
            "created_at": "2026-12-26T11:35:00Z",
            "last_accessed_at": "2026-12-26T12:02:00Z",
        },
        {
            "id": 2,
            "ref": "refs/heads/main",
            "key": "v0-rust-windows-Windows_NT-x64-adf1e63a-0226962b",
            "size_in_bytes": 775 * 1024 * 1024,
            "created_at": "2026-12-23T06:28:00Z",
            "last_accessed_at": "2026-12-24T04:04:00Z",
        },
        # Node: 同 OS 三份，应保留最近访问的 2 份（桌面端 + 手机端），删除最旧 1 份
        {
            "id": 3,
            "ref": "refs/heads/main",
            "key": "node-cache-macOS-x64-npm-" + "a" * 64,
            "size_in_bytes": 8 * 1024 * 1024,
            "created_at": "2026-12-11T18:27:00Z",
            "last_accessed_at": "2026-12-26T12:36:00Z",
        },
        {
            "id": 4,
            "ref": "refs/heads/main",
            "key": "node-cache-macOS-x64-npm-" + "b" * 64,
            "size_in_bytes": 46 * 1024 * 1024,
            "created_at": "2026-12-26T11:11:00Z",
            "last_accessed_at": "2026-12-26T12:02:00Z",
        },
        {
            "id": 5,
            "ref": "refs/heads/main",
            "key": "node-cache-macOS-x64-npm-" + "c" * 64,
            "size_in_bytes": 46 * 1024 * 1024,
            "created_at": "2026-12-23T06:11:00Z",
            "last_accessed_at": "2026-12-24T04:04:00Z",
        },
        # BuildKit index: 保留 #24，删除 #23
        {
            "id": 6,
            "ref": "refs/heads/main",
            "key": "index-buildkit-1-f921bd05#24",
            "size_in_bytes": 1024,
            "created_at": "2026-12-26T11:46:00Z",
            "last_accessed_at": "2026-12-26T11:46:00Z",
        },
        {
            "id": 7,
            "ref": "refs/heads/main",
            "key": "index-buildkit-1-f921bd05#23",
            "size_in_bytes": 1024,
            "created_at": "2026-12-24T04:16:00Z",
            "last_accessed_at": "2026-12-26T11:46:00Z",
        },
        # BuildKit blob: 活跃层（12-19 创建但 12-26 被访问）必须保留；孤立层（12-24 最后访问）应删除
        {
            "id": 8,
            "ref": "refs/heads/main",
            "key": "buildkit-blob-1-sha256:active",
            "size_in_bytes": 200 * 1024 * 1024,
            "created_at": "2026-12-19T18:55:00Z",
            "last_accessed_at": "2026-12-26T11:45:00Z",
        },
        {
            "id": 9,
            "ref": "refs/heads/main",
            "key": "buildkit-blob-1-sha256:orphan",
            "size_in_bytes": 450 * 1024 * 1024,
            "created_at": "2026-12-23T06:28:00Z",
            "last_accessed_at": "2026-12-24T04:16:00Z",
        },
    ]

    deletions, _ = plan_deletions(sample, now=now)
    deleted_ids = {item["id"] for item, _ in deletions}
    assert deleted_ids == {2, 5, 7, 9}, f"预期删除 {{2, 5, 7, 9}}，实际 {deleted_ids}"
    print("✅ prune-caches 自检用例全部通过")


def main() -> int:
    parser = argparse.ArgumentParser(description="清理 GitHub Actions 过期缓存")
    parser.add_argument("--repo", help="目标仓库（owner/repo）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览计划，不执行删除")
    parser.add_argument("--max-gb", type=float, default=7.5, help="总缓存软上限（GB，默认 7.5）")
    parser.add_argument("--self-test", action="store_true", help="运行内置逻辑自检")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return 0

    if not args.repo:
        parser.error("必须指定 --repo <owner/repo>")

    caches = fetch_all_caches(args.repo)
    before_bytes = sum(int(c.get("size_in_bytes") or 0) for c in caches)
    print(f"当前缓存：{len(caches)} 条，共 {fmt_gb(before_bytes)}")

    deletions, _ = plan_deletions(
        caches,
        now=datetime.now(timezone.utc),
        max_total_bytes=int(args.max_gb * 1024 * 1024 * 1024),
    )

    if not deletions:
        print("无需清理，当前缓存全部为有效热缓存。")
        return 0

    reclaim_bytes = sum(int(c.get("size_in_bytes") or 0) for c, _ in deletions)
    print(f"计划清理：{len(deletions)} 条，预计释放 {fmt_gb(reclaim_bytes)}：")
    for item, reason in deletions:
        print(f"  - [{reason}] id={item['id']} {fmt_mb(int(item.get('size_in_bytes') or 0))} {item.get('key')}")

    if args.dry_run:
        print("（dry-run 模式，未实际删除）")
        return 0

    deleted = 0
    failed = 0
    for item, _ in deletions:
        try:
            gh_api(f"repos/{args.repo}/actions/caches/{item['id']}", method="DELETE")
            deleted += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"::warning::删除缓存 {item['id']} 失败：{exc}", file=sys.stderr)

    after_caches = fetch_all_caches(args.repo)
    after_bytes = sum(int(c.get("size_in_bytes") or 0) for c in after_caches)
    after_count = len(after_caches)
    print(
        f"清理完成：成功删除 {deleted} 条（失败 {failed} 条），"
        f"当前剩余 {after_count} 条，共 {fmt_gb(after_bytes)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
