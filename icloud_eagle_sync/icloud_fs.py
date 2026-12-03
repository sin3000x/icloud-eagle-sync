"""iCloud Drive filesystem scanner, cloud placeholder handling, and macOS Trash helper."""

import os
import plistlib
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

from .config import IGNORED_DIR_NAMES, IGNORED_NAMES
from .hashing import StateDB, compute_file_hash

# macOS APFS SF_DATALESS flag (0x40000000) indicates a cloud-only dataless file
SF_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)


@dataclass
class ICloudAsset:
    path: Path              # Actual path on disk (or placeholder path if .icloud)
    real_path: Path         # Logical path of the real media file
    rel_path: str           # Relative path from icloud_dir (logical, without .icloud wrapper)
    stem: str               # Filename without extension
    ext: str                # Lowercase extension without dot
    size: int               # Logical file size in bytes
    mtime_ns: int           # Modification time in nanoseconds
    is_cloud_only: bool     # True if dataless or .icloud placeholder
    content_hash: Optional[str] = None
    matched_by_size: bool = False


def _parse_legacy_icloud_placeholder(placeholder: Path) -> Optional[Tuple[str, int]]:
    """
    Parse a legacy `.filename.ext.icloud` binary plist placeholder.
    Returns (logical_filename, logical_size) or None if unparseable.
    """
    name = placeholder.name
    if not (name.startswith(".") and name.endswith(".icloud")):
        return None
    logical_name = name[1 : -len(".icloud")]
    logical_size = -1
    try:
        with placeholder.open("rb") as f:
            data = plistlib.load(f)
            if isinstance(data, dict):
                logical_name = data.get("NSURLNameKey", logical_name)
                logical_size = int(data.get("NSURLFileSizeKey", -1))
    except Exception:
        pass
    return logical_name, logical_size


def is_file_cloud_only(path: Path, st: os.stat_result) -> bool:
    """Detect whether a file is an APFS dataless cloud-only file."""
    flags = getattr(st, "st_flags", 0)
    if flags & SF_DATALESS:
        return True
    # Heuristic fallback on APFS: non-empty file occupying 0 disk blocks
    if st.st_size > 0 and getattr(st, "st_blocks", 1) == 0:
        return True
    return False


def download_icloud_file(real_path: Path, timeout_sec: int = 1800) -> bool:
    """Trigger on-demand iCloud download via `brctl download` and wait until materialized."""
    try:
        subprocess.run(
            ["brctl", "download", str(real_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return False

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if real_path.exists():
            try:
                st = real_path.stat()
                if not is_file_cloud_only(real_path, st):
                    return True
            except OSError:
                pass
        time.sleep(1.0)
    return False


def evict_icloud_file(real_path: Path) -> bool:
    """Release a locally downloaded iCloud file back to cloud-only via `brctl evict`."""
    try:
        subprocess.run(
            ["brctl", "evict", str(real_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        return True
    except Exception:
        return False


def move_to_macos_trash(path: Path) -> Path:
    """
    Safely move a file to macOS Trash (~/.Trash) without permanently deleting it.
    Uses Finder AppleScript first (so Put Back works), falling back to moving into ~/.Trash.
    """
    resolved = path.resolve()
    try:
        script = f'tell application "Finder" to delete POSIX file "{resolved}"'
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0 and not resolved.exists():
            return Path.home() / ".Trash" / resolved.name
    except Exception:
        pass

    # Fallback: move directly into ~/.Trash with collision-safe name
    trash_dir = Path.home() / ".Trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    target = trash_dir / resolved.name
    if target.exists():
        stem = resolved.stem
        suffix = resolved.suffix
        counter = 2
        while target.exists():
            target = trash_dir / f"{stem} ({counter}){suffix}"
            counter += 1
    shutil.move(str(resolved), str(target))
    return target


def scan_icloud_dir(
    icloud_dir: Path,
    extensions: FrozenSet[str],
    state_db: StateDB,
    eagle_unique_size_map: Optional[Dict[int, str]] = None,
    fast_size_match: bool = True,
    verbose: bool = True,
) -> List[ICloudAsset]:
    """
    Scan the iCloud directory for media files.
    - Local files: use SQLite hash cache or compute SHA-256 directly.
    - Cloud-only files: NEVER auto-download during scan; try hash cache first,
      then optional unique byte-size match against Eagle, otherwise leave content_hash=None.
    """
    root = icloud_dir.expanduser().resolve()
    assets: List[ICloudAsset] = []
    hashed_count = 0
    cache_hits = 0
    cloud_only_count = 0

    for dirpath, dirnames, filenames in os.walk(root):
        # Prune ignored directories in-place
        dirnames[:] = [
            d for d in dirnames
            if d not in IGNORED_DIR_NAMES and not d.startswith(".")
        ]
        cur_dir = Path(dirpath)

        for fname in filenames:
            if fname in IGNORED_NAMES or fname.startswith("._"):
                continue

            full_path = cur_dir / fname
            is_legacy_placeholder = fname.startswith(".") and fname.endswith(".icloud")

            if is_legacy_placeholder:
                parsed = _parse_legacy_icloud_placeholder(full_path)
                if not parsed:
                    continue
                logical_name, logical_size = parsed
                real_path = cur_dir / logical_name
                # If the real file also exists alongside placeholder, skip placeholder
                if real_path.exists():
                    continue
                ext = Path(logical_name).suffix.lstrip(".").lower()
                if ext not in extensions:
                    continue
                stem = Path(logical_name).stem
                try:
                    st = full_path.stat()
                    mtime_ns = st.st_mtime_ns
                except OSError:
                    continue
                rel_path = str(real_path.relative_to(root))
                cloud_only = True
                size = logical_size
            else:
                if fname.startswith("."):
                    continue
                ext = full_path.suffix.lstrip(".").lower()
                if ext not in extensions:
                    continue
                try:
                    st = full_path.stat()
                except OSError:
                    continue
                real_path = full_path
                stem = full_path.stem
                size = st.st_size
                mtime_ns = st.st_mtime_ns
                rel_path = str(full_path.relative_to(root))
                cloud_only = is_file_cloud_only(full_path, st)

            content_hash: Optional[str] = None
            matched_by_size = False

            # 1. Check hash cache first (works for both local and cloud-only!)
            if size >= 0:
                cached = state_db.get_cached_hash("icloud", rel_path, size, mtime_ns)
                if cached:
                    content_hash = cached
                    cache_hits += 1

            # 2. If not cached:
            if content_hash is None:
                if not cloud_only:
                    content_hash = compute_file_hash(real_path)
                    state_db.set_cached_hash("icloud", rel_path, size, mtime_ns, content_hash)
                    hashed_count += 1
                    if verbose and hashed_count % 50 == 0:
                        print(f"  [iCloud] 已计算 {hashed_count} 个新/变动文件的哈希...")
                else:
                    cloud_only_count += 1
                    if (
                        fast_size_match
                        and eagle_unique_size_map is not None
                        and size > 0
                        and size in eagle_unique_size_map
                    ):
                        content_hash = eagle_unique_size_map[size]
                        matched_by_size = True

            assets.append(
                ICloudAsset(
                    path=full_path,
                    real_path=real_path,
                    rel_path=rel_path,
                    stem=stem,
                    ext=ext,
                    size=size,
                    mtime_ns=mtime_ns,
                    is_cloud_only=cloud_only,
                    content_hash=content_hash,
                    matched_by_size=matched_by_size,
                )
            )

    state_db.commit()
    if verbose:
        print(
            f"[iCloud] 扫描完成: 共 {len(assets)} 个素材 "
            f"(缓存命中 {cache_hits}, 新算哈希 {hashed_count}, 云端占位符 {cloud_only_count})"
        )
    return assets
