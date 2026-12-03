"""Dry-run reporter and safe execution engine for SyncPlan."""

import json
import shutil
from pathlib import Path
from typing import Dict, List

from .config import SyncConfig
from .eagle_api import EagleAPIClient, EagleAPIError
from .hashing import StateDB, compute_file_hash
from .icloud_fs import (
    download_icloud_file,
    evict_icloud_file,
    move_to_macos_trash,
)
from .naming import unique_target_path
from .planner import ConflictAction, RenameAction, SyncPlan


def print_plan_summary(plan: SyncPlan, config: SyncConfig, limit: int = 20) -> None:
    """Print a clear, human-readable summary of all planned actions."""
    mode = "执行模式 (--apply)" if config.apply else "预览模式 (Dry-Run，不会修改任何文件)"
    print("\n" + "=" * 68)
    print(f"同步计划摘要  |  {mode}")
    print("=" * 68)
    print(f"  已一致（无需改动）       : {len(plan.already_synced)}")
    print(f"  iCloud -> Eagle 新增导入 : {len(plan.add_to_eagle)}")
    print(f"  Eagle  -> iCloud 导回    : {len(plan.add_to_icloud)}")
    print(f"  同步重命名 -> Eagle      : {len(plan.rename_eagle)}")
    print(f"  同步重命名 -> iCloud     : {len(plan.rename_icloud)}")
    print(f"  移入 Eagle 回收站        : {len(plan.trash_eagle)}")
    print(f"  移入 macOS 废纸篓        : {len(plan.trash_icloud)}")
    print(f"  待确认的重命名冲突       : {len(plan.conflicts)}")
    print(f"  未下载的云端新占位符     : {len(plan.needs_download)}")
    print("=" * 68)

    def _show_section(title: str, lines: List[str]) -> None:
        if not lines:
            return
        print(f"\n[{title}] ({len(lines)})")
        for line in lines[:limit]:
            print(f"  {line}")
        if len(lines) > limit:
            print(f"  ... 以及其余 {len(lines) - limit} 项")

    _show_section(
        "iCloud -> Eagle 新增导入",
        [f"+ {a.rel_path}  (名称: {a.stem})" for a in plan.add_to_eagle],
    )
    _show_section(
        f"Eagle -> iCloud/{config.from_eagle_dirname} 导回",
        [f"+ {a.name}.{a.ext}  (Eagle ID: {a.item_id})" for a in plan.add_to_icloud],
    )
    _show_section(
        "同步重命名 -> Eagle",
        [
            f"~ Eagle [{r.eagle_asset.name}] -> [{r.new_name}]  ({r.reason})"
            for r in plan.rename_eagle
        ],
    )
    _show_section(
        "同步重命名 -> iCloud",
        [
            f"~ iCloud [{r.icloud_asset.rel_path}] -> [{r.new_name}.{r.icloud_asset.ext}]  ({r.reason})"
            for r in plan.rename_icloud
        ],
    )
    _show_section(
        "移入 Eagle 回收站（因 iCloud 已删除）",
        [f"- Eagle [{a.name}.{a.ext}]  (ID: {a.item_id})" for a in plan.trash_eagle],
    )
    _show_section(
        "移入 macOS 废纸篓（因 Eagle 已删除）",
        [f"- iCloud [{a.rel_path}]" for a in plan.trash_icloud],
    )
    _show_section(
        "待确认的重命名冲突（两边名称都具可读性或同时修改）",
        [
            f"? iCloud=[{c.icloud_asset.stem}]  vs  Eagle=[{c.eagle_asset.name}]  ({c.icloud_asset.rel_path})"
            for c in plan.conflicts
        ],
    )
    _show_section(
        "未下载的 iCloud 云端占位符（--apply 时将逐个按需下载并识别）",
        [f"☁ {a.rel_path}  ({a.size} bytes)" for a in plan.needs_download],
    )
    if plan.duplicate_warnings:
        _show_section("重复内容提示（仅提示，不自动删除）", plan.duplicate_warnings)
    print()


def _resolve_conflicts_interactively(plan: SyncPlan, config: SyncConfig) -> None:
    if not plan.conflicts or config.conflict_policy == "skip":
        return

    print(f"\n发现 {len(plan.conflicts)} 个重命名冲突，请选择保留哪一侧的名称：")
    remaining: List[ConflictAction] = []
    for idx, c in enumerate(plan.conflicts, 1):
        print(f"\n({idx}/{len(plan.conflicts)}) 文件: {c.icloud_asset.rel_path}")
        print(f"  [1] iCloud 名称: {c.icloud_asset.stem}")
        print(f"  [2] Eagle  名称: {c.eagle_asset.name}")
        print("  [s] 跳过")
        try:
            choice = input("请选择 [1/2/s] (默认 s): ").strip().lower()
        except EOFError:
            choice = "s"

        if choice == "1":
            plan.rename_eagle.append(
                RenameAction(c.content_hash, "to_eagle", c.icloud_asset, c.eagle_asset, c.icloud_asset.stem, "手动选择 iCloud")
            )
        elif choice == "2":
            plan.rename_icloud.append(
                RenameAction(c.content_hash, "to_icloud", c.icloud_asset, c.eagle_asset, c.eagle_asset.name, "手动选择 Eagle")
            )
        else:
            remaining.append(c)
    plan.conflicts = remaining


def execute_plan(
    plan: SyncPlan,
    config: SyncConfig,
    state_db: StateDB,
    eagle_api: EagleAPIClient,
    existing_eagle_hashes: Dict[str, str],
) -> Dict[str, int]:
    """
    Execute the planned sync actions safely.
    Returns execution statistics.
    """
    stats = {
        "added_to_eagle": 0,
        "added_to_icloud": 0,
        "renamed_eagle": 0,
        "pending_eagle_renames": 0,
        "renamed_icloud": 0,
        "trashed_eagle": 0,
        "trashed_icloud": 0,
        "errors": 0,
    }

    # Safety check: verify Eagle is running & open on the exact target library
    need_eagle_api = bool(
        plan.add_to_eagle or plan.trash_eagle or plan.needs_download or plan.rename_eagle
    )
    if need_eagle_api:
        eagle_api.check_running()
        eagle_api.verify_active_library(config.eagle_library)

    # Interactive conflict prompt when policy is "ask" or "readable" with ambiguous items
    if plan.conflicts and config.conflict_policy in ("ask", "readable"):
        _resolve_conflicts_interactively(plan, config)

    # 1. Record already-synced items into StateDB baseline
    for content_hash, ic, eg in plan.already_synced:
        state_db.upsert_synced_item(
            content_hash=content_hash,
            last_name=ic.stem,
            last_ext=ic.ext,
            last_icloud_relpath=ic.rel_path,
            last_eagle_id=eg.item_id,
        )
    state_db.commit()

    # 2. Handle cloud-only placeholders that weren't matched by cache/size:
    #    Stream one-by-one: download -> hash -> import if new -> optional evict
    for ic in plan.needs_download:
        print(f"[按需下载] {ic.rel_path} ...")
        if not download_icloud_file(ic.real_path):
            print(f"  ✗ 下载超时或失败，已跳过: {ic.rel_path}")
            stats["errors"] += 1
            continue
        try:
            st = ic.real_path.stat()
            h = compute_file_hash(ic.real_path)
            state_db.set_cached_hash("icloud", ic.rel_path, st.st_size, st.st_mtime_ns, h)
            if h not in existing_eagle_hashes:
                new_id = eagle_api.add_from_path(ic.real_path, ic.stem)
                state_db.upsert_synced_item(h, ic.stem, ic.ext, ic.rel_path, new_id)
                existing_eagle_hashes[h] = new_id or ""
                stats["added_to_eagle"] += 1
                print(f"  ✓ 已导入 Eagle: {ic.stem}")
            else:
                print(f"  = Eagle 中已存在相同内容，已建立哈希绑定: {ic.rel_path}")
            state_db.commit()
        except Exception as e:
            print(f"  ✗ 处理失败 {ic.rel_path}: {e}")
            stats["errors"] += 1
        finally:
            if config.evict_after_download:
                evict_icloud_file(ic.real_path)

    # 3. Add iCloud-only files to Eagle
    for ic in plan.add_to_eagle:
        downloaded_now = False
        try:
            if ic.is_cloud_only:
                print(f"[按需下载] {ic.rel_path} ...")
                if not download_icloud_file(ic.real_path):
                    raise RuntimeError("iCloud 下载失败")
                downloaded_now = True

            new_id = eagle_api.add_from_path(ic.real_path, ic.stem)
            if ic.content_hash:
                state_db.upsert_synced_item(ic.content_hash, ic.stem, ic.ext, ic.rel_path, new_id)
                state_db.commit()
            stats["added_to_eagle"] += 1
            print(f"[导入 Eagle] ✓ {ic.rel_path}")
        except Exception as e:
            print(f"[导入 Eagle] ✗ {ic.rel_path}: {e}")
            stats["errors"] += 1
        finally:
            if downloaded_now and config.evict_after_download:
                evict_icloud_file(ic.real_path)

    # 4. Copy Eagle-only files into iCloud/<from_eagle_dirname>/
    if plan.add_to_icloud:
        target_dir = config.icloud_dir.expanduser().resolve() / config.from_eagle_dirname
        target_dir.mkdir(parents=True, exist_ok=True)
        for eg in plan.add_to_icloud:
            try:
                dst = unique_target_path(target_dir, eg.name, eg.ext)
                shutil.copy2(str(eg.media_path), str(dst))
                st = dst.stat()
                rel = str(dst.relative_to(config.icloud_dir.expanduser().resolve()))
                state_db.set_cached_hash("icloud", rel, st.st_size, st.st_mtime_ns, eg.content_hash)
                state_db.upsert_synced_item(eg.content_hash, dst.stem, eg.ext, rel, eg.item_id)
                state_db.commit()
                stats["added_to_icloud"] += 1
                print(f"[导回 iCloud] ✓ {rel}")
            except Exception as e:
                print(f"[导回 iCloud] ✗ {eg.name}.{eg.ext}: {e}")
                stats["errors"] += 1

    # 5. Rename files in iCloud (in-place, preserving folder hierarchy)
    icloud_root = config.icloud_dir.expanduser().resolve()
    for r in plan.rename_icloud:
        try:
            src = r.icloud_asset.real_path
            if r.icloud_asset.is_cloud_only and not src.exists():
                print(f"[重命名 iCloud] 跳过未下载的旧式占位符: {r.icloud_asset.rel_path}")
                stats["errors"] += 1
                continue
            dst = unique_target_path(src.parent, r.new_name, r.icloud_asset.ext, ignore_path=src)
            if src != dst:
                src.rename(dst)
            st = dst.stat()
            new_rel = str(dst.relative_to(icloud_root))
            state_db.set_cached_hash("icloud", new_rel, st.st_size, st.st_mtime_ns, r.content_hash)
            state_db.upsert_synced_item(
                r.content_hash, dst.stem, r.icloud_asset.ext, new_rel, r.eagle_asset.item_id
            )
            state_db.commit()
            stats["renamed_icloud"] += 1
            print(f"[重命名 iCloud] ✓ {r.icloud_asset.rel_path} -> {dst.name}")
        except Exception as e:
            print(f"[重命名 iCloud] ✗ {r.icloud_asset.rel_path}: {e}")
            stats["errors"] += 1

    # 6. Rename items in Eagle (via companion Eagle Rename Helper plugin, or save pending JSON)
    if plan.rename_eagle:
        helper_alive = eagle_api.is_rename_helper_running()
        pending_list = []

        for r in plan.rename_eagle:
            if helper_alive:
                try:
                    eagle_api.rename_item_via_helper(r.eagle_asset.item_id, r.new_name)
                    state_db.upsert_synced_item(
                        r.content_hash,
                        r.new_name,
                        r.icloud_asset.ext,
                        r.icloud_asset.rel_path,
                        r.eagle_asset.item_id,
                    )
                    state_db.commit()
                    stats["renamed_eagle"] += 1
                    print(f"[重命名 Eagle] ✓ {r.eagle_asset.name} -> {r.new_name}")
                except EagleAPIError as e:
                    print(f"[重命名 Eagle] ✗ {r.eagle_asset.name}: {e}")
                    pending_list.append(
                        {
                            "id": r.eagle_asset.item_id,
                            "oldName": r.eagle_asset.name,
                            "newName": r.new_name,
                        }
                    )
                    stats["errors"] += 1
            else:
                pending_list.append(
                    {
                        "id": r.eagle_asset.item_id,
                        "oldName": r.eagle_asset.name,
                        "newName": r.new_name,
                    }
                )

        if pending_list:
            pending_file = config.pending_renames_path()
            with pending_file.open("w", encoding="utf-8") as f:
                json.dump(pending_list, f, ensure_ascii=False, indent=2)
            stats["pending_eagle_renames"] = len(pending_list)
            print(
                f"\n[提示] Eagle HTTP API 本身不支持直接改名，未检测到 Eagle Rename Helper 插件在线。\n"
                f"  已将 {len(pending_list)} 条安全重命名任务写入: {pending_file}\n"
                f"  请在 Eagle 中打开「Eagle Rename Helper」插件并点击「一键应用」，\n"
                f"  应用完成后再次运行本工具即可刷新状态快照。"
            )

    # 7. Move deleted items to Trash (reversible on both sides!)
    if plan.trash_eagle:
        ids = [a.item_id for a in plan.trash_eagle]
        try:
            eagle_api.move_to_trash(ids)
            for a in plan.trash_eagle:
                state_db.delete_synced_item(a.content_hash)
                stats["trashed_eagle"] += 1
                print(f"[移入 Eagle 回收站] ✓ {a.name}.{a.ext} ({a.item_id})")
            state_db.commit()
        except Exception as e:
            print(f"[移入 Eagle 回收站] ✗ 失败: {e}")
            stats["errors"] += 1

    for ic in plan.trash_icloud:
        try:
            if ic.path.exists():
                move_to_macos_trash(ic.path)
            if ic.content_hash:
                state_db.delete_synced_item(ic.content_hash)
                state_db.commit()
            stats["trashed_icloud"] += 1
            print(f"[移入 macOS 废纸篓] ✓ {ic.rel_path}")
        except Exception as e:
            print(f"[移入 macOS 废纸篓] ✗ {ic.rel_path}: {e}")
            stats["errors"] += 1

    return stats
