"""Eagle .library filesystem scanner (read-only; never mutates .library directly)."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import FrozenSet, List, Optional

from .hashing import StateDB, compute_file_hash


@dataclass
class EagleAsset:
    item_id: str
    info_dir: Path
    media_path: Path
    name: str               # Eagle display name (stem without extension)
    ext: str                # Lowercase extension without dot
    size: int               # File size in bytes
    mtime_ns: int           # File mtime on disk (for hash cache)
    last_modified_ms: int   # Eagle metadata lastModified / modificationTime
    content_hash: str


def _find_media_file(info_dir: Path, ext: str, expected_name: str) -> Optional[Path]:
    """
    Locate the real original media file inside `<ID>.info/`.
    Ignores `metadata.json` and `*_thumbnail.*`.
    """
    ext_lower = ext.lstrip(".").lower()

    # Fast path: exact expected filename
    exact = info_dir / f"{expected_name}.{ext_lower}"
    if exact.is_file():
        return exact

    # Fallback: scan directory entries for the non-thumbnail media file
    candidates: List[Path] = []
    for entry in info_dir.iterdir():
        if not entry.is_file():
            continue
        fname = entry.name
        if fname == "metadata.json" or fname.startswith("."):
            continue
        if "_thumbnail." in fname:
            continue
        if entry.suffix.lstrip(".").lower() == ext_lower:
            candidates.append(entry)

    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        # Pick the largest file (original media vs any auxiliary file)
        candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
        return candidates[0]
    return None


def scan_eagle_library(
    eagle_library: Path,
    extensions: FrozenSet[str],
    state_db: StateDB,
    verbose: bool = True,
) -> List[EagleAsset]:
    """
    Read-only scan of `<eagle_library>/images/*.info/`.
    Skips items in Eagle's Trash (`isDeleted: true`).
    Uses SQLite hash cache so unchanged files on the external drive are scanned in seconds.
    """
    lib_root = eagle_library.expanduser().resolve()
    images_dir = lib_root / "images"
    if not images_dir.is_dir():
        raise FileNotFoundError(
            f"Eagle 库目录无效（未找到 images/ 子目录）: {lib_root}"
        )

    assets: List[EagleAsset] = []
    hashed_count = 0
    cache_hits = 0
    skipped_deleted = 0

    for entry in images_dir.iterdir():
        if not entry.is_dir() or not entry.name.endswith(".info"):
            continue
        meta_path = entry / "metadata.json"
        if not meta_path.is_file():
            continue

        try:
            with meta_path.open("r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            continue

        # Skip items currently in Eagle Trash
        if meta.get("isDeleted", False):
            skipped_deleted += 1
            continue

        item_id = str(meta.get("id") or entry.name[:-len(".info")])
        name = str(meta.get("name") or "")
        ext = str(meta.get("ext") or "").lstrip(".").lower()
        if not ext or ext not in extensions:
            continue

        media_path = _find_media_file(entry, ext, name)
        if media_path is None:
            continue

        try:
            st = media_path.stat()
        except OSError:
            continue

        size = st.st_size
        mtime_ns = st.st_mtime_ns
        last_modified_ms = int(
            meta.get("lastModified") or meta.get("modificationTime") or 0
        )

        # Cache key is item_id (stable even if item is renamed inside Eagle!)
        cached = state_db.get_cached_hash("eagle", item_id, size, mtime_ns)
        if cached:
            content_hash = cached
            cache_hits += 1
        else:
            content_hash = compute_file_hash(media_path)
            state_db.set_cached_hash("eagle", item_id, size, mtime_ns, content_hash)
            hashed_count += 1
            if verbose and hashed_count % 50 == 0:
                print(f"  [Eagle] 已计算 {hashed_count} 个新/变动文件的哈希...")

        assets.append(
            EagleAsset(
                item_id=item_id,
                info_dir=entry,
                media_path=media_path,
                name=name,
                ext=ext,
                size=size,
                mtime_ns=mtime_ns,
                last_modified_ms=last_modified_ms,
                content_hash=content_hash,
            )
        )

    state_db.commit()
    if verbose:
        print(
            f"[Eagle] 扫描完成: 共 {len(assets)} 个有效素材 "
            f"(缓存命中 {cache_hits}, 新算哈希 {hashed_count}, 已忽略回收站 {skipped_deleted})"
        )
    return assets
