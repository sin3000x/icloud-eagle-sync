"""Comprehensive tests for icloud-eagle-sync."""

import json
import plistlib
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from icloud_eagle_sync.config import SyncConfig
from icloud_eagle_sync.eagle_api import EagleAPIClient
from icloud_eagle_sync.eagle_fs import scan_eagle_library
from icloud_eagle_sync.executor import execute_plan
from icloud_eagle_sync.hashing import StateDB
from icloud_eagle_sync.icloud_fs import scan_icloud_dir
from icloud_eagle_sync.naming import choose_more_readable, sanitize_filename_stem
from icloud_eagle_sync.planner import build_sync_plan, build_unique_size_map


class MockEagleAPI(EagleAPIClient):
    """In-memory mock of Eagle HTTP API + Rename Helper that mutates a fake .library."""

    def __init__(self, library_path: Path, helper_running: bool = True):
        super().__init__()
        self.library_path = library_path
        self.helper_running = helper_running
        self.added: List[Dict[str, Any]] = []
        self.renamed: List[Dict[str, Any]] = []
        self.trashed: List[str] = []
        self._id_counter = 100

    def check_running(self) -> Dict[str, Any]:
        return {"version": "4.0.0"}

    def verify_active_library(self, expected_library: Path) -> None:
        assert expected_library.resolve() == self.library_path.resolve()

    def add_from_path(self, file_path: Path, name: str) -> Optional[str]:
        self._id_counter += 1
        item_id = f"MOCKID{self._id_counter}"
        ext = file_path.suffix.lstrip(".").lower()
        info_dir = self.library_path / "images" / f"{item_id}.info"
        info_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(file_path), str(info_dir / f"{name}.{ext}"))
        meta = {
            "id": item_id,
            "name": name,
            "ext": ext,
            "isDeleted": False,
            "lastModified": 1700000000000,
        }
        (info_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        self.added.append({"id": item_id, "name": name, "path": str(file_path)})
        return item_id

    def move_to_trash(self, item_ids: List[str]) -> None:
        for item_id in item_ids:
            meta_path = self.library_path / "images" / f"{item_id}.info" / "metadata.json"
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["isDeleted"] = True
                meta_path.write_text(json.dumps(meta), encoding="utf-8")
            self.trashed.append(item_id)

    def is_rename_helper_running(self) -> bool:
        return self.helper_running

    def rename_item_via_helper(self, item_id: str, new_name: str) -> None:
        info_dir = self.library_path / "images" / f"{item_id}.info"
        meta_path = info_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        old_name = meta["name"]
        ext = meta["ext"]
        old_file = info_dir / f"{old_name}.{ext}"
        new_file = info_dir / f"{new_name}.{ext}"
        if old_file.exists():
            old_file.rename(new_file)
        meta["name"] = new_name
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        self.renamed.append({"id": item_id, "old": old_name, "new": new_name})


def _create_eagle_item(
    lib_dir: Path,
    item_id: str,
    name: str,
    ext: str,
    content: bytes,
    is_deleted: bool = False,
) -> Path:
    info_dir = lib_dir / "images" / f"{item_id}.info"
    info_dir.mkdir(parents=True, exist_ok=True)
    media = info_dir / f"{name}.{ext}"
    media.write_bytes(content)
    # Also create a thumbnail to ensure scanner ignores it
    (info_dir / f"{name}_thumbnail.png").write_bytes(b"THUMB")
    meta = {
        "id": item_id,
        "name": name,
        "ext": ext,
        "size": len(content),
        "isDeleted": is_deleted,
        "lastModified": 1700000000000,
    }
    (info_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    return media


class TestNamingHeuristics(unittest.TestCase):
    def test_readability_prefers_human_name_over_gibberish(self):
        self.assertEqual(choose_more_readable("海边日落慢动作", "a8f3d9c12e4b9011"), "icloud")
        self.assertEqual(choose_more_readable("IMG_8492", "京都红叶延时摄影"), "eagle")
        self.assertEqual(choose_more_readable("L8K9X2M4P1Q3", "Tokyo Sunset Drone"), "eagle")
        self.assertEqual(choose_more_readable("猫猫跳沙发", "mmexport1701234567890"), "icloud")

    def test_both_readable_returns_none_for_manual_decision(self):
        self.assertIsNone(choose_more_readable("京都红叶", "日本旅行红叶视频"))

    def test_sanitize_stem(self):
        self.assertEqual(sanitize_filename_stem("2024/05:海边"), "2024_05_海边")


class TestSyncWorkflow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="icloud_eagle_test_"))
        self.icloud = self.tmp / "iCloud"
        self.eagle = self.tmp / "Backup.library"
        self.icloud.mkdir()
        (self.eagle / "images").mkdir(parents=True)
        self.db_path = self.tmp / "Backup.library.sync_state.db"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_config(self, apply: bool = True, policy: str = "readable") -> SyncConfig:
        return SyncConfig(
            icloud_dir=self.icloud,
            eagle_library=self.eagle,
            state_db=self.db_path,
            conflict_policy=policy,
            apply=apply,
        )

    def test_full_lifecycle_add_rename_move_delete(self):
        # --- Initial state ---
        # 1) Only in iCloud (nested folder)
        (self.icloud / "2024" / "旅行").mkdir(parents=True)
        (self.icloud / "2024" / "旅行" / "雪山航拍.mp4").write_bytes(b"VIDEO_SNOW_MOUNTAIN_001")

        # 2) Only in Eagle
        _create_eagle_item(self.eagle, "EG001", "猫猫打哈欠", "mp4", b"VIDEO_CAT_YAWN_002")

        # 3) Same content on both: iCloud readable, Eagle gibberish
        (self.icloud / "2024" / "海边日落.jpg").write_bytes(b"IMG_SUNSET_003")
        _create_eagle_item(self.eagle, "EG002", "a8f3d9c12e4b9011", "jpg", b"IMG_SUNSET_003")

        # 4) Same content on both: Eagle readable, iCloud gibberish
        (self.icloud / "2024" / "IMG_9981.png").write_bytes(b"IMG_COFFEE_004")
        _create_eagle_item(self.eagle, "EG003", "手冲咖啡特写", "png", b"IMG_COFFEE_004")

        # 5) Eagle deleted item (in Eagle Trash) should be ignored completely
        _create_eagle_item(
            self.eagle, "EG_TRASH", "已删除素材", "jpg", b"TRASHED_CONTENT", is_deleted=True
        )

        # --- Sync #1: Baseline sync ---
        cfg = self._make_config(apply=True)
        db = StateDB(cfg.resolved_state_db())
        api = MockEagleAPI(self.eagle, helper_running=True)

        eg_assets = scan_eagle_library(self.eagle, cfg.extensions, db, verbose=False)
        ic_assets = scan_icloud_dir(self.icloud, cfg.extensions, db, verbose=False)
        plan = build_sync_plan(ic_assets, eg_assets, db.load_synced_items(), cfg)

        self.assertEqual(len(plan.add_to_eagle), 1)
        self.assertEqual(len(plan.add_to_icloud), 1)
        self.assertEqual(len(plan.rename_eagle), 1)
        self.assertEqual(len(plan.rename_icloud), 1)
        self.assertEqual(len(plan.trash_eagle), 0)
        self.assertEqual(len(plan.trash_icloud), 0)

        existing = {a.content_hash: a.item_id for a in eg_assets}
        stats = execute_plan(plan, cfg, db, api, existing)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual(stats["added_to_eagle"], 1)
        self.assertEqual(stats["added_to_icloud"], 1)
        self.assertEqual(stats["renamed_eagle"], 1)
        self.assertEqual(stats["renamed_icloud"], 1)

        # Verify Eagle-only file landed in iCloud/_From_Eagle/
        self.assertTrue((self.icloud / "_From_Eagle" / "猫猫打哈欠.mp4").exists())
        # Verify iCloud gibberish was renamed in-place inside 2024/
        self.assertTrue((self.icloud / "2024" / "手冲咖啡特写.png").exists())
        self.assertFalse((self.icloud / "2024" / "IMG_9981.png").exists())

        # --- Mutations between Sync #1 and Sync #2 ---
        # A) Move iCloud file to another folder (content unchanged!)
        (self.icloud / "精选").mkdir()
        shutil.move(
            str(self.icloud / "2024" / "海边日落.jpg"),
            str(self.icloud / "精选" / "海边日落.jpg"),
        )
        # B) Rename in iCloud
        (self.icloud / "2024" / "旅行" / "雪山航拍.mp4").rename(
            self.icloud / "2024" / "旅行" / "川西雪山4K航拍.mp4"
        )
        # C) Rename in Eagle
        api.rename_item_via_helper("EG001", "橘猫打大哈欠")
        # D) Delete in iCloud (manual deletion -> should trash in Eagle!)
        (self.icloud / "2024" / "手冲咖啡特写.png").unlink()

        # --- Sync #2: Incremental 3-way sync ---
        eg_assets2 = scan_eagle_library(self.eagle, cfg.extensions, db, verbose=False)
        ic_assets2 = scan_icloud_dir(self.icloud, cfg.extensions, db, verbose=False)
        plan2 = build_sync_plan(ic_assets2, eg_assets2, db.load_synced_items(), cfg)

        # Moving 海边日落.jpg across folders must NOT add or delete anything!
        self.assertEqual(len(plan2.add_to_eagle), 0)
        self.assertEqual(len(plan2.add_to_icloud), 0)
        self.assertEqual(len(plan2.already_synced), 1)
        # iCloud rename -> rename_eagle
        self.assertEqual(len(plan2.rename_eagle), 1)
        self.assertEqual(plan2.rename_eagle[0].new_name, "川西雪山4K航拍")
        # Eagle rename -> rename_icloud
        self.assertEqual(len(plan2.rename_icloud), 1)
        self.assertEqual(plan2.rename_icloud[0].new_name, "橘猫打大哈欠")
        # iCloud manual delete -> trash_eagle (EG003)
        self.assertEqual(len(plan2.trash_eagle), 1)
        self.assertEqual(plan2.trash_eagle[0].item_id, "EG003")

        existing2 = {a.content_hash: a.item_id for a in eg_assets2}
        stats2 = execute_plan(plan2, cfg, db, api, existing2)
        self.assertEqual(stats2["errors"], 0)
        self.assertEqual(stats2["trashed_eagle"], 1)
        self.assertTrue((self.icloud / "_From_Eagle" / "橘猫打大哈欠.mp4").exists())
        db.close()

    def test_cloud_placeholder_prevents_false_delete_and_supports_size_match(self):
        content = b"X" * 12345  # Unique byte size
        _create_eagle_item(self.eagle, "EG_CLOUD", "云端大视频", "mp4", content)

        # Create a legacy `.云端大视频.mp4.icloud` placeholder in iCloud
        placeholder = self.icloud / ".云端大视频.mp4.icloud"
        with placeholder.open("wb") as f:
            plistlib.dump(
                {"NSURLNameKey": "云端大视频.mp4", "NSURLFileSizeKey": len(content)}, f
            )

        cfg = self._make_config(apply=False)
        db = StateDB(cfg.resolved_state_db())
        eg_assets = scan_eagle_library(self.eagle, cfg.extensions, db, verbose=False)
        size_map = build_unique_size_map(eg_assets)
        ic_assets = scan_icloud_dir(
            self.icloud,
            cfg.extensions,
            db,
            eagle_unique_size_map=size_map,
            fast_size_match=True,
            verbose=False,
        )

        # Matched by unique byte size without downloading!
        self.assertEqual(len(ic_assets), 1)
        self.assertTrue(ic_assets[0].is_cloud_only)
        self.assertTrue(ic_assets[0].matched_by_size)
        self.assertEqual(ic_assets[0].content_hash, eg_assets[0].content_hash)

        plan = build_sync_plan(ic_assets, eg_assets, db.load_synced_items(), cfg)
        self.assertEqual(len(plan.already_synced), 1)
        self.assertEqual(len(plan.trash_eagle), 0)
        self.assertEqual(len(plan.add_to_icloud), 0)
        db.close()

    def test_pending_renames_json_when_helper_not_running(self):
        (self.icloud / "清晰中文名.jpg").write_bytes(b"IMG_DATA_999")
        _create_eagle_item(self.eagle, "EG999", "f91a2b3c4d5e", "jpg", b"IMG_DATA_999")

        cfg = self._make_config(apply=True)
        db = StateDB(cfg.resolved_state_db())
        api = MockEagleAPI(self.eagle, helper_running=False)

        eg_assets = scan_eagle_library(self.eagle, cfg.extensions, db, verbose=False)
        ic_assets = scan_icloud_dir(self.icloud, cfg.extensions, db, verbose=False)
        plan = build_sync_plan(ic_assets, eg_assets, db.load_synced_items(), cfg)
        stats = execute_plan(plan, cfg, db, api, {a.content_hash: a.item_id for a in eg_assets})

        self.assertEqual(stats["pending_eagle_renames"], 1)
        pending_file = cfg.pending_renames_path()
        self.assertTrue(pending_file.exists())
        data = json.loads(pending_file.read_text(encoding="utf-8"))
        self.assertEqual(data[0]["id"], "EG999")
        self.assertEqual(data[0]["newName"], "清晰中文名")
        db.close()


if __name__ == "__main__":
    unittest.main()
