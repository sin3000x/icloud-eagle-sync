"""Configuration and constants for icloud-eagle-sync."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import FrozenSet, Optional

DEFAULT_IMAGE_EXTENSIONS: FrozenSet[str] = frozenset({
    "jpg", "jpeg", "png", "gif", "webp", "heic", "heif",
    "tif", "tiff", "bmp", "avif", "svg", "psd", "ai",
    "raw", "cr2", "cr3", "nef", "arw", "dng", "orf", "rw2",
})

DEFAULT_VIDEO_EXTENSIONS: FrozenSet[str] = frozenset({
    "mp4", "mov", "m4v", "mkv", "avi", "wmv", "flv",
    "webm", "ts", "mts", "m2ts", "3gp", "mpg", "mpeg",
})

DEFAULT_MEDIA_EXTENSIONS: FrozenSet[str] = DEFAULT_IMAGE_EXTENSIONS | DEFAULT_VIDEO_EXTENSIONS

IGNORED_NAMES: FrozenSet[str] = frozenset({
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
    ".localized",
})

IGNORED_DIR_NAMES: FrozenSet[str] = frozenset({
    ".git",
    ".Trash",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    "__pycache__",
})


@dataclass
class SyncConfig:
    icloud_dir: Path
    eagle_library: Path
    state_db: Optional[Path] = None
    from_eagle_dirname: str = "_From_Eagle"
    eagle_api_url: str = "http://localhost:41595"
    rename_helper_url: str = "http://127.0.0.1:41596"
    extensions: FrozenSet[str] = field(default_factory=lambda: DEFAULT_MEDIA_EXTENSIONS)
    # Conflict policy when both sides renamed or first sync has different names:
    # "readable" | "icloud" | "eagle" | "newer" | "ask" | "skip"
    conflict_policy: str = "readable"
    # Cloud placeholder handling:
    # fast_size_match=True allows matching cloud-only files by exact unique byte size
    # without downloading them during baseline/sync.
    fast_size_match: bool = True
    # If True, after downloading a cloud-only file to import/hash, evict it back to cloud.
    evict_after_download: bool = False
    # If True, never perform deletions on either side.
    no_delete: bool = False
    # If True, actually apply changes; otherwise dry-run only.
    apply: bool = False

    def resolved_state_db(self) -> Path:
        if self.state_db is not None:
            return self.state_db.expanduser().resolve()
        # Store state DB right next to the .library folder on the external drive
        # so the external drive carries its own sync history.
        lib = self.eagle_library.expanduser().resolve()
        return lib.parent / f"{lib.name}.sync_state.db"

    def pending_renames_path(self) -> Path:
        lib = self.eagle_library.expanduser().resolve()
        return lib.parent / f"{lib.name}.pending_renames.json"
