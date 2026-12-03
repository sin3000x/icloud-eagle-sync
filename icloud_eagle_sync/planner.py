"""3-way content-hash sync planner."""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .config import SyncConfig
from .eagle_fs import EagleAsset
from .hashing import SyncedRecord
from .icloud_fs import ICloudAsset
from .naming import choose_more_readable, readability_score


@dataclass
class RenameAction:
    content_hash: str
    direction: str          # "to_eagle" | "to_icloud"
    icloud_asset: ICloudAsset
    eagle_asset: EagleAsset
    new_name: str
    reason: str


@dataclass
class ConflictAction:
    content_hash: str
    icloud_asset: ICloudAsset
    eagle_asset: EagleAsset
    last_name: Optional[str]
    suggested: Optional[str]  # "icloud" | "eagle" | None


@dataclass
class SyncPlan:
    add_to_eagle: List[ICloudAsset] = field(default_factory=list)
    add_to_icloud: List[EagleAsset] = field(default_factory=list)
    rename_eagle: List[RenameAction] = field(default_factory=list)
    rename_icloud: List[RenameAction] = field(default_factory=list)
    trash_eagle: List[EagleAsset] = field(default_factory=list)
    trash_icloud: List[ICloudAsset] = field(default_factory=list)
    conflicts: List[ConflictAction] = field(default_factory=list)
    needs_download: List[ICloudAsset] = field(default_factory=list)
    already_synced: List[tuple] = field(default_factory=list)  # (content_hash, ICloudAsset, EagleAsset)
    duplicate_warnings: List[str] = field(default_factory=list)


def build_unique_size_map(eagle_assets: List[EagleAsset]) -> Dict[int, str]:
    """
    Build {byte_size: content_hash} only for sizes that map to a single unique content hash
    in Eagle. Used for zero-download fast matching of cloud-only iCloud placeholders.
    """
    size_to_hashes: Dict[int, set] = defaultdict(set)
    for asset in eagle_assets:
        if asset.size > 0:
            size_to_hashes[asset.size].add(asset.content_hash)
    return {
        sz: next(iter(hashes))
        for sz, hashes in size_to_hashes.items()
        if len(hashes) == 1
    }


def _pick_canonical_icloud(
    items: List[ICloudAsset],
    prev: Optional[SyncedRecord],
) -> ICloudAsset:
    if len(items) == 1:
        return items[0]
    if prev and prev.last_icloud_relpath:
        for it in items:
            if it.rel_path == prev.last_icloud_relpath:
                return it
    return max(items, key=lambda x: (readability_score(x.stem), x.mtime_ns))


def _pick_canonical_eagle(
    items: List[EagleAsset],
    prev: Optional[SyncedRecord],
) -> EagleAsset:
    if len(items) == 1:
        return items[0]
    if prev and prev.last_eagle_id:
        for it in items:
            if it.item_id == prev.last_eagle_id:
                return it
    return max(items, key=lambda x: (readability_score(x.name), x.last_modified_ms))


def build_sync_plan(
    icloud_assets: List[ICloudAsset],
    eagle_assets: List[EagleAsset],
    synced_records: Dict[str, SyncedRecord],
    config: SyncConfig,
) -> SyncPlan:
    """Compute a complete, side-effect-free 3-way SyncPlan."""
    plan = SyncPlan()

    icloud_by_hash: Dict[str, List[ICloudAsset]] = defaultdict(list)
    unresolved_relpaths: set = set()
    unresolved_sizes: set = set()

    for asset in icloud_assets:
        if asset.content_hash is None:
            plan.needs_download.append(asset)
            unresolved_relpaths.add(asset.rel_path)
            if asset.size > 0:
                unresolved_sizes.add(asset.size)
        else:
            icloud_by_hash[asset.content_hash].append(asset)

    eagle_by_hash: Dict[str, List[EagleAsset]] = defaultdict(list)
    for asset in eagle_assets:
        eagle_by_hash[asset.content_hash].append(asset)

    # Record duplicate content warnings
    for h, items in icloud_by_hash.items():
        if len(items) > 1:
            paths = ", ".join(it.rel_path for it in items[:3])
            plan.duplicate_warnings.append(
                f"iCloud 中有 {len(items)} 份完全相同内容的文件: {paths}"
            )
    for h, items in eagle_by_hash.items():
        if len(items) > 1:
            names = ", ".join(f"{it.name}({it.item_id})" for it in items[:3])
            plan.duplicate_warnings.append(
                f"Eagle 中有 {len(items)} 份完全相同内容的素材: {names}"
            )

    all_hashes = set(icloud_by_hash.keys()) | set(eagle_by_hash.keys())

    for h in sorted(all_hashes):
        prev = synced_records.get(h)
        in_ic = h in icloud_by_hash
        in_eg = h in eagle_by_hash

        # Case 1: Present on BOTH sides
        if in_ic and in_eg:
            ic = _pick_canonical_icloud(icloud_by_hash[h], prev)
            eg = _pick_canonical_eagle(eagle_by_hash[h], prev)

            if ic.stem == eg.name:
                plan.already_synced.append((h, ic, eg))
                continue

            last_name = prev.last_name if prev else None

            if last_name is not None and ic.stem != last_name and eg.name == last_name:
                # Renamed in iCloud only -> sync to Eagle
                plan.rename_eagle.append(
                    RenameAction(
                        content_hash=h,
                        direction="to_eagle",
                        icloud_asset=ic,
                        eagle_asset=eg,
                        new_name=ic.stem,
                        reason="iCloud 侧已重命名",
                    )
                )
            elif last_name is not None and eg.name != last_name and ic.stem == last_name:
                # Renamed in Eagle only -> sync to iCloud
                plan.rename_icloud.append(
                    RenameAction(
                        content_hash=h,
                        direction="to_icloud",
                        icloud_asset=ic,
                        eagle_asset=eg,
                        new_name=eg.name,
                        reason="Eagle 侧已重命名",
                    )
                )
            else:
                # First sync with differing names, OR both sides renamed differently
                _resolve_name_difference(plan, h, ic, eg, last_name, config.conflict_policy)

        # Case 2: Present in iCloud ONLY
        elif in_ic and not in_eg:
            ic = _pick_canonical_icloud(icloud_by_hash[h], prev)
            if prev is not None and prev.last_eagle_id is not None:
                # Existed in Eagle during last sync, now gone -> deleted in Eagle
                if not config.no_delete:
                    plan.trash_icloud.append(ic)
            else:
                plan.add_to_eagle.append(ic)

        # Case 3: Present in Eagle ONLY
        elif in_eg and not in_ic:
            eg = _pick_canonical_eagle(eagle_by_hash[h], prev)
            if prev is not None and prev.last_icloud_relpath is not None:
                # Guard: do NOT treat as deleted if an unresolved cloud-only placeholder
                # still exists at the same path or with the same exact byte size.
                if (
                    prev.last_icloud_relpath in unresolved_relpaths
                    or eg.size in unresolved_sizes
                ):
                    continue
                if not config.no_delete:
                    plan.trash_eagle.append(eg)
            else:
                plan.add_to_icloud.append(eg)

    return plan


def _resolve_name_difference(
    plan: SyncPlan,
    content_hash: str,
    ic: ICloudAsset,
    eg: EagleAsset,
    last_name: Optional[str],
    policy: str,
) -> None:
    suggested = choose_more_readable(ic.stem, eg.name)

    if policy == "icloud":
        plan.rename_eagle.append(
            RenameAction(content_hash, "to_eagle", ic, eg, ic.stem, "冲突策略: 以 iCloud 为准")
        )
    elif policy == "eagle":
        plan.rename_icloud.append(
            RenameAction(content_hash, "to_icloud", ic, eg, eg.name, "冲突策略: 以 Eagle 为准")
        )
    elif policy == "newer":
        ic_ms = ic.mtime_ns // 1_000_000
        if ic_ms >= eg.last_modified_ms:
            plan.rename_eagle.append(
                RenameAction(content_hash, "to_eagle", ic, eg, ic.stem, "冲突策略: iCloud 更新")
            )
        else:
            plan.rename_icloud.append(
                RenameAction(content_hash, "to_icloud", ic, eg, eg.name, "冲突策略: Eagle 更新")
            )
    elif policy == "readable":
        if suggested == "icloud":
            plan.rename_eagle.append(
                RenameAction(content_hash, "to_eagle", ic, eg, ic.stem, "自动识别: iCloud 名称更具可读性")
            )
        elif suggested == "eagle":
            plan.rename_icloud.append(
                RenameAction(content_hash, "to_icloud", ic, eg, eg.name, "自动识别: Eagle 名称更具可读性")
            )
        else:
            plan.conflicts.append(ConflictAction(content_hash, ic, eg, last_name, suggested))
    else:
        # "ask" or "skip"
        plan.conflicts.append(ConflictAction(content_hash, ic, eg, last_name, suggested))
