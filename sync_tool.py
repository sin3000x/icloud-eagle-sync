#!/usr/bin/env python3
"""
icloud-eagle-sync: Content-hash based bidirectional sync between
an iCloud Drive folder and an external-drive Eagle (.library).

Default mode is --dry-run (safe preview, zero modifications).
Pass --apply to execute the sync.
"""

import argparse
import sys
from pathlib import Path

from icloud_eagle_sync.config import SyncConfig
from icloud_eagle_sync.eagle_api import EagleAPIClient, EagleAPIError
from icloud_eagle_sync.eagle_fs import scan_eagle_library
from icloud_eagle_sync.executor import execute_plan, print_plan_summary
from icloud_eagle_sync.hashing import StateDB
from icloud_eagle_sync.icloud_fs import scan_icloud_dir
from icloud_eagle_sync.planner import build_sync_plan, build_unique_size_map


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sync_tool.py",
        description="按文件内容哈希双向同步 iCloud 文件夹与移动硬盘 Eagle 库（支持双向重命名与安全删除）",
    )
    parser.add_argument(
        "--icloud",
        required=True,
        type=Path,
        help="iCloud Drive 目标文件夹路径",
    )
    parser.add_argument(
        "--eagle",
        required=True,
        type=Path,
        help="移动硬盘上的 Eagle .library 文件夹路径",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help="SQLite 状态与哈希缓存数据库路径（默认存放在 .library 同级目录）",
    )
    parser.add_argument(
        "--from-eagle-dir",
        default="_From_Eagle",
        help="Eagle 独有素材导回 iCloud 时存放的子文件夹名（默认: _From_Eagle）",
    )
    parser.add_argument(
        "--conflict-policy",
        choices=["readable", "icloud", "eagle", "newer", "ask", "skip"],
        default="readable",
        help=(
            "首次同步或双边同时改名时的冲突策略（默认 readable）: "
            "readable=自动优先保留可读文件名(乱码自动被覆盖，两边都可读时提示), "
            "icloud=以iCloud为准, eagle=以Eagle为准, newer=以较新修改为准, "
            "ask=逐个交互询问, skip=全部跳过"
        ),
    )
    parser.add_argument(
        "--strict-cloud",
        action="store_true",
        help="关闭云端占位符按精确字节大小快速匹配，强制在 --apply 时逐个下载校验哈希",
    )
    parser.add_argument(
        "--evict-after-download",
        action="store_true",
        help="对按需下载的云端占位符，处理完毕后自动调用 brctl evict 释放本地磁盘空间",
    )
    parser.add_argument(
        "--no-delete",
        action="store_true",
        help="安全开关：本次同步跳过所有删除操作（只增、只改名）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="真正执行同步操作（不加此参数时默认为 --dry-run 仅预览）",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    icloud_dir = args.icloud.expanduser().resolve()
    eagle_lib = args.eagle.expanduser().resolve()

    if not icloud_dir.is_dir():
        print(f"错误: iCloud 目录不存在: {icloud_dir}", file=sys.stderr)
        return 1
    if not eagle_lib.is_dir():
        print(f"错误: Eagle 库目录不存在: {eagle_lib}", file=sys.stderr)
        return 1

    config = SyncConfig(
        icloud_dir=icloud_dir,
        eagle_library=eagle_lib,
        state_db=args.state_db,
        from_eagle_dirname=args.from_eagle_dir,
        conflict_policy=args.conflict_policy,
        fast_size_match=not args.strict_cloud,
        evict_after_download=args.evict_after_download,
        no_delete=args.no_delete,
        apply=args.apply,
    )

    state_db = StateDB(config.resolved_state_db())
    try:
        print(f"状态数据库: {config.resolved_state_db()}")
        print(f"开始扫描 Eagle 库: {eagle_lib}")
        eagle_assets = scan_eagle_library(eagle_lib, config.extensions, state_db)

        unique_size_map = (
            build_unique_size_map(eagle_assets) if config.fast_size_match else None
        )

        print(f"开始扫描 iCloud 目录: {icloud_dir}")
        icloud_assets = scan_icloud_dir(
            icloud_dir,
            config.extensions,
            state_db,
            eagle_unique_size_map=unique_size_map,
            fast_size_match=config.fast_size_match,
        )

        synced_records = state_db.load_synced_items()
        plan = build_sync_plan(icloud_assets, eagle_assets, synced_records, config)
        print_plan_summary(plan, config)

        if not config.apply:
            print("当前为 Dry-Run 预览模式，未做任何修改。确认无误后请加上 --apply 执行。")
            return 0

        eagle_api = EagleAPIClient(
            base_url=config.eagle_api_url,
            rename_helper_url=config.rename_helper_url,
        )
        existing_eagle_hashes = {a.content_hash: a.item_id for a in eagle_assets}
        stats = execute_plan(plan, config, state_db, eagle_api, existing_eagle_hashes)

        print("\n" + "=" * 68)
        print("同步执行完成:")
        print(f"  新增导入 Eagle    : {stats['added_to_eagle']}")
        print(f"  导回 iCloud       : {stats['added_to_icloud']}")
        print(f"  重命名 Eagle      : {stats['renamed_eagle']}")
        if stats["pending_eagle_renames"]:
            print(f"  待插件重命名 Eagle : {stats['pending_eagle_renames']}")
        print(f"  重命名 iCloud     : {stats['renamed_icloud']}")
        print(f"  移入 Eagle 回收站 : {stats['trashed_eagle']}")
        print(f"  移入 macOS 废纸篓 : {stats['trashed_icloud']}")
        print(f"  错误数            : {stats['errors']}")
        print("=" * 68)
        return 0 if stats["errors"] == 0 else 2

    except EagleAPIError as e:
        print(f"\n[Eagle API 错误]\n{e}", file=sys.stderr)
        return 1
    finally:
        state_db.close()


if __name__ == "__main__":
    sys.exit(main())
