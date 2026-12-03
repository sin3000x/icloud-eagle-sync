"""Client for Eagle local HTTP API (localhost:41595) and optional Rename Helper plugin."""

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


class EagleAPIError(RuntimeError):
    """Raised when Eagle API call fails or Eagle is not running."""


class EagleAPIClient:
    def __init__(
        self,
        base_url: str = "http://localhost:41595",
        rename_helper_url: str = "http://127.0.0.1:41596",
        timeout: int = 30,
    ):
        self.base_url = base_url.rstrip("/")
        self.rename_helper_url = rename_helper_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        url: str,
        method: str = "GET",
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.URLError as e:
            raise EagleAPIError(f"无法连接 {url}: {e}") from e
        except Exception as e:
            raise EagleAPIError(f"请求 {url} 失败: {e}") from e

    def check_running(self) -> Dict[str, Any]:
        """Verify Eagle desktop app is running."""
        res = self._request(f"{self.base_url}/api/application/info", method="GET")
        if res.get("status") != "success":
            raise EagleAPIError(f"Eagle API 返回异常: {res}")
        return res.get("data", {})

    def get_active_library_path(self) -> Optional[Path]:
        """Return the path of the library currently open in Eagle."""
        res = self._request(f"{self.base_url}/api/library/info", method="GET")
        if res.get("status") != "success":
            raise EagleAPIError(f"无法获取 Eagle 当前库信息: {res}")
        data = res.get("data", {})
        lib = data.get("library", {})
        path_str = lib.get("path")
        return Path(path_str).expanduser().resolve() if path_str else None

    def verify_active_library(self, expected_library: Path) -> None:
        """
        Safety check: ensure the target .library is the one currently open in Eagle.
        Prevents accidentally importing/deleting items in the wrong library.
        """
        expected = expected_library.expanduser().resolve()
        active = self.get_active_library_path()
        if active is None:
            raise EagleAPIError("Eagle 当前未打开任何资源库。")
        if active != expected:
            raise EagleAPIError(
                f"安全拦截：Eagle 当前打开的资源库与目标不一致！\n"
                f"  当前打开: {active}\n"
                f"  目标目录: {expected}\n"
                f"请先在 Eagle 中切换到目标资源库后再执行同步。"
            )

    def add_from_path(self, file_path: Path, name: str) -> Optional[str]:
        """Import a local file into Eagle via `/api/item/addFromPath`."""
        payload = {
            "path": str(file_path.expanduser().resolve()),
            "name": name,
        }
        res = self._request(
            f"{self.base_url}/api/item/addFromPath",
            method="POST",
            payload=payload,
        )
        if res.get("status") != "success":
            raise EagleAPIError(f"导入失败 ({file_path.name}): {res}")
        return res.get("data")

    def move_to_trash(self, item_ids: List[str]) -> None:
        """Move items to Eagle Trash via `/api/item/moveToTrash`."""
        if not item_ids:
            return
        res = self._request(
            f"{self.base_url}/api/item/moveToTrash",
            method="POST",
            payload={"itemIds": item_ids},
        )
        if res.get("status") != "success":
            raise EagleAPIError(f"移入 Eagle 回收站失败: {res}")

    def is_rename_helper_running(self) -> bool:
        """Check whether the companion Eagle Rename Helper plugin is listening."""
        try:
            res = self._request(f"{self.rename_helper_url}/health", method="GET")
            return bool(res.get("ok"))
        except EagleAPIError:
            return False

    def rename_item_via_helper(self, item_id: str, new_name: str) -> None:
        """Rename an Eagle item safely via the companion Eagle Plugin (`item.save()`)."""
        res = self._request(
            f"{self.rename_helper_url}/rename",
            method="POST",
            payload={"id": item_id, "name": new_name},
        )
        if not res.get("ok"):
            raise EagleAPIError(f"重命名失败 (id={item_id}): {res}")
