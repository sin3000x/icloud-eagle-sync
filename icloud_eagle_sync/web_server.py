"""Local HTTP server backing the icloud-eagle-sync graphical interface."""

import io
import json
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from .config import SyncConfig
from .eagle_api import EagleAPIClient, EagleAPIError
from .eagle_fs import EagleAsset, scan_eagle_library
from .executor import execute_plan
from .hashing import StateDB
from .icloud_fs import scan_icloud_dir
from .planner import RenameAction, SyncPlan, build_sync_plan, build_unique_size_map

WEB_UI_DIR = Path(__file__).resolve().parent / "web_ui"
UI_CONFIG_PATH = Path.home() / ".config" / "icloud-eagle-sync" / "ui_config.json"


class _LogCapture(io.TextIOBase):
    """Redirect stdout writes into a thread-safe log buffer."""

    def __init__(self, logs: List[str], lock: threading.Lock, orig: Any):
        self._logs = logs
        self._lock = lock
        self._orig = orig
        self._buf = ""

    def write(self, s: str) -> int:
        if self._orig:
            self._orig.write(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                with self._lock:
                    self._logs.append(line)
        return len(s)

    def flush(self) -> None:
        if self._orig:
            self._orig.flush()
        if self._buf.strip():
            with self._lock:
                self._logs.append(self._buf.strip())
            self._buf = ""


@dataclass
class JobState:
    job_id: str
    kind: str  # "scan" | "apply"
    status: str = "running"  # "running" | "done" | "error"
    logs: List[str] = field(default_factory=list)
    plan_data: Optional[Dict[str, Any]] = None
    stats: Optional[Dict[str, int]] = None
    error: Optional[str] = None


class SyncAppState:
    """Thread-safe container for latest scanned plan and background jobs."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.jobs: Dict[str, JobState] = {}
        self.latest_plan: Optional[SyncPlan] = None
        self.latest_config: Optional[SyncConfig] = None
        self.latest_eagle_assets: List[EagleAsset] = []
        self.active_job_id: Optional[str] = None

    def load_ui_config(self) -> Dict[str, Any]:
        defaults = {
            "icloud_dir": "",
            "eagle_library": "",
            "from_eagle_dirname": "_From_Eagle",
            "conflict_policy": "readable",
            "fast_size_match": True,
            "evict_after_download": False,
            "no_delete": False,
        }
        if UI_CONFIG_PATH.is_file():
            try:
                saved = json.loads(UI_CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    defaults.update(saved)
            except Exception:
                pass
        return defaults

    def save_ui_config(self, data: Dict[str, Any]) -> None:
        UI_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        UI_CONFIG_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def serialize_plan(plan: SyncPlan, config: SyncConfig) -> Dict[str, Any]:
    """Convert SyncPlan into JSON-serializable structure for the frontend."""
    return {
        "counts": {
            "already_synced": len(plan.already_synced),
            "add_to_eagle": len(plan.add_to_eagle),
            "add_to_icloud": len(plan.add_to_icloud),
            "rename_eagle": len(plan.rename_eagle),
            "rename_icloud": len(plan.rename_icloud),
            "trash_eagle": len(plan.trash_eagle),
            "trash_icloud": len(plan.trash_icloud),
            "conflicts": len(plan.conflicts),
            "needs_download": len(plan.needs_download),
        },
        "add_to_eagle": [
            {
                "rel_path": a.rel_path,
                "name": a.stem,
                "ext": a.ext,
                "size": a.size,
                "is_cloud_only": a.is_cloud_only,
            }
            for a in plan.add_to_eagle
        ],
        "add_to_icloud": [
            {
                "item_id": a.item_id,
                "name": a.name,
                "ext": a.ext,
                "size": a.size,
                "target_dir": config.from_eagle_dirname,
            }
            for a in plan.add_to_icloud
        ],
        "rename_eagle": [
            {
                "item_id": r.eagle_asset.item_id,
                "old_name": r.eagle_asset.name,
                "new_name": r.new_name,
                "ext": r.icloud_asset.ext,
                "rel_path": r.icloud_asset.rel_path,
                "reason": r.reason,
            }
            for r in plan.rename_eagle
        ],
        "rename_icloud": [
            {
                "item_id": r.eagle_asset.item_id,
                "old_name": r.icloud_asset.stem,
                "new_name": r.new_name,
                "ext": r.icloud_asset.ext,
                "rel_path": r.icloud_asset.rel_path,
                "reason": r.reason,
            }
            for r in plan.rename_icloud
        ],
        "trash_eagle": [
            {
                "item_id": a.item_id,
                "name": a.name,
                "ext": a.ext,
                "size": a.size,
            }
            for a in plan.trash_eagle
        ],
        "trash_icloud": [
            {
                "rel_path": a.rel_path,
                "name": a.stem,
                "ext": a.ext,
                "size": a.size,
            }
            for a in plan.trash_icloud
        ],
        "conflicts": [
            {
                "content_hash": c.content_hash,
                "rel_path": c.icloud_asset.rel_path,
                "ext": c.icloud_asset.ext,
                "icloud_name": c.icloud_asset.stem,
                "eagle_name": c.eagle_asset.name,
                "eagle_id": c.eagle_asset.item_id,
                "last_name": c.last_name,
                "suggested": c.suggested,
            }
            for c in plan.conflicts
        ],
        "needs_download": [
            {
                "rel_path": a.rel_path,
                "name": a.stem,
                "ext": a.ext,
                "size": a.size,
            }
            for a in plan.needs_download
        ],
        "duplicate_warnings": list(plan.duplicate_warnings),
    }


def pick_macos_folder(prompt: str) -> Optional[str]:
    """Open native macOS Finder folder chooser dialog via osascript."""
    escaped = prompt.replace('"', '\\"')
    script = f'POSIX path of (choose folder with prompt "{escaped}")'
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode == 0:
            path = res.stdout.strip()
            return path.rstrip("/") if len(path) > 1 else path
    except Exception:
        pass
    return None


def make_handler(app_state: SyncAppState):
    class SyncRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Silence noisy default HTTP access logs
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw else {}

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (WEB_UI_DIR / clean).resolve()
            if not str(target).startswith(str(WEB_UI_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return

            content_types = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
            }
            ctype = content_types.get(target.suffix.lower(), "application/octet-stream")
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/config":
                self._send_json(app_state.load_ui_config())
                return

            if path == "/api/status":
                qs = parse_qs(parsed.query)
                target_eagle = (qs.get("eagle") or [""])[0].strip()
                self._handle_status(target_eagle)
                return

            if path.startswith("/api/job/"):
                job_id = path[len("/api/job/") :]
                with app_state.lock:
                    job = app_state.jobs.get(job_id)
                    if not job:
                        self._send_json({"error": "Job not found"}, status=404)
                        return
                    payload = {
                        "job_id": job.job_id,
                        "kind": job.kind,
                        "status": job.status,
                        "logs": list(job.logs),
                        "plan": job.plan_data,
                        "stats": job.stats,
                        "error": job.error,
                    }
                self._send_json(payload)
                return

            self._serve_static(path)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/pick-folder":
                body = self._read_json()
                prompt = str(body.get("prompt") or "请选择文件夹")
                chosen = pick_macos_folder(prompt)
                self._send_json({"path": chosen})
                return

            if path == "/api/scan":
                body = self._read_json()
                self._handle_scan(body)
                return

            if path == "/api/apply":
                body = self._read_json()
                self._handle_apply(body)
                return

            self._send_json({"error": "Not found"}, status=404)

        def _handle_status(self, target_eagle: str) -> None:
            api = EagleAPIClient()
            eagle_running = False
            active_lib: Optional[str] = None
            library_matches = False
            helper_running = False

            try:
                api.check_running()
                eagle_running = True
                active_path = api.get_active_library_path()
                if active_path is not None:
                    active_lib = str(active_path)
                    if target_eagle:
                        target_resolved = Path(target_eagle).expanduser().resolve()
                        library_matches = active_path == target_resolved
            except EagleAPIError:
                pass

            helper_running = api.is_rename_helper_running()
            self._send_json(
                {
                    "eagle_running": eagle_running,
                    "active_library": active_lib,
                    "library_matches": library_matches,
                    "helper_running": helper_running,
                }
            )

        def _handle_scan(self, body: Dict[str, Any]) -> None:
            icloud_str = str(body.get("icloud_dir") or "").strip()
            eagle_str = str(body.get("eagle_library") or "").strip()

            if not icloud_str or not eagle_str:
                self._send_json({"error": "请先选择 iCloud 文件夹和 Eagle 资源库路径"}, status=400)
                return

            icloud_dir = Path(icloud_str).expanduser().resolve()
            eagle_lib = Path(eagle_str).expanduser().resolve()

            if not icloud_dir.is_dir():
                self._send_json({"error": f"iCloud 目录不存在: {icloud_dir}"}, status=400)
                return
            if not (eagle_lib / "images").is_dir():
                self._send_json(
                    {"error": f"Eagle 资源库无效（未找到 images 目录）: {eagle_lib}"},
                    status=400,
                )

            ui_cfg = {
                "icloud_dir": str(icloud_dir),
                "eagle_library": str(eagle_lib),
                "from_eagle_dirname": str(body.get("from_eagle_dirname") or "_From_Eagle"),
                "conflict_policy": str(body.get("conflict_policy") or "readable"),
                "fast_size_match": bool(body.get("fast_size_match", True)),
                "evict_after_download": bool(body.get("evict_after_download", False)),
                "no_delete": bool(body.get("no_delete", False)),
            }
            app_state.save_ui_config(ui_cfg)

            config = SyncConfig(
                icloud_dir=icloud_dir,
                eagle_library=eagle_lib,
                from_eagle_dirname=ui_cfg["from_eagle_dirname"],
                conflict_policy=ui_cfg["conflict_policy"],
                fast_size_match=ui_cfg["fast_size_match"],
                evict_after_download=ui_cfg["evict_after_download"],
                no_delete=ui_cfg["no_delete"],
                apply=False,
            )

            job_id = uuid.uuid4().hex[:12]
            job = JobState(job_id=job_id, kind="scan")
            with app_state.lock:
                app_state.jobs[job_id] = job
                app_state.active_job_id = job_id

            def _worker() -> None:
                orig_stdout = sys.stdout
                cap = _LogCapture(job.logs, app_state.lock, orig_stdout)
                sys.stdout = cap
                state_db = None
                try:
                    state_db = StateDB(config.resolved_state_db())
                    print(f"状态数据库: {config.resolved_state_db()}")
                    print(f"开始扫描 Eagle 库: {eagle_lib}")
                    eagle_assets = scan_eagle_library(eagle_lib, config.extensions, state_db)
                    size_map = (
                        build_unique_size_map(eagle_assets)
                        if config.fast_size_match
                        else None
                    )
                    print(f"开始扫描 iCloud 目录: {icloud_dir}")
                    icloud_assets = scan_icloud_dir(
                        icloud_dir,
                        config.extensions,
                        state_db,
                        eagle_unique_size_map=size_map,
                        fast_size_match=config.fast_size_match,
                    )
                    synced_records = state_db.load_synced_items()
                    plan = build_sync_plan(icloud_assets, eagle_assets, synced_records, config)
                    plan_json = serialize_plan(plan, config)
                    print("扫描预览完成！")
                    cap.flush()
                    with app_state.lock:
                        app_state.latest_plan = plan
                        app_state.latest_config = config
                        app_state.latest_eagle_assets = eagle_assets
                        job.plan_data = plan_json
                        job.status = "done"
                except Exception as e:
                    cap.flush()
                    with app_state.lock:
                        job.error = str(e)
                        job.status = "error"
                finally:
                    if state_db is not None:
                        state_db.close()
                    sys.stdout = orig_stdout

            threading.Thread(target=_worker, daemon=True).start()
            self._send_json({"job_id": job_id})

        def _handle_apply(self, body: Dict[str, Any]) -> None:
            with app_state.lock:
                plan = app_state.latest_plan
                base_config = app_state.latest_config
                eagle_assets = list(app_state.latest_eagle_assets)

            if plan is None or base_config is None:
                self._send_json({"error": "请先点击「扫描预览」生成同步计划"}, status=400)
                return

            conflict_choices: Dict[str, str] = body.get("conflict_choices") or {}

            # Apply user's UI conflict resolutions before executing
            remaining_conflicts = []
            for c in plan.conflicts:
                choice = conflict_choices.get(c.content_hash, "skip")
                if choice == "icloud":
                    plan.rename_eagle.append(
                        RenameAction(
                            c.content_hash,
                            "to_eagle",
                            c.icloud_asset,
                            c.eagle_asset,
                            c.icloud_asset.stem,
                            "手动选择保留 iCloud 名称",
                        )
                    )
                elif choice == "eagle":
                    plan.rename_icloud.append(
                        RenameAction(
                            c.content_hash,
                            "to_icloud",
                            c.icloud_asset,
                            c.eagle_asset,
                            c.eagle_asset.name,
                            "手动选择保留 Eagle 名称",
                        )
                    )
                else:
                    remaining_conflicts.append(c)
            plan.conflicts = remaining_conflicts

            exec_config = SyncConfig(
                icloud_dir=base_config.icloud_dir,
                eagle_library=base_config.eagle_library,
                state_db=base_config.state_db,
                from_eagle_dirname=base_config.from_eagle_dirname,
                eagle_api_url=base_config.eagle_api_url,
                rename_helper_url=base_config.rename_helper_url,
                extensions=base_config.extensions,
                conflict_policy="skip",  # Already resolved via UI; never block on stdin
                fast_size_match=base_config.fast_size_match,
                evict_after_download=base_config.evict_after_download,
                no_delete=base_config.no_delete,
                apply=True,
            )

            job_id = uuid.uuid4().hex[:12]
            job = JobState(job_id=job_id, kind="apply")
            with app_state.lock:
                app_state.jobs[job_id] = job
                app_state.active_job_id = job_id

            def _worker() -> None:
                orig_stdout = sys.stdout
                cap = _LogCapture(job.logs, app_state.lock, orig_stdout)
                sys.stdout = cap
                state_db = None
                try:
                    state_db = StateDB(exec_config.resolved_state_db())
                    eagle_api = EagleAPIClient(
                        base_url=exec_config.eagle_api_url,
                        rename_helper_url=exec_config.rename_helper_url,
                    )
                    existing_hashes = {a.content_hash: a.item_id for a in eagle_assets}
                    stats = execute_plan(plan, exec_config, state_db, eagle_api, existing_hashes)
                    print("同步执行完成！")
                    cap.flush()
                    with app_state.lock:
                        app_state.latest_plan = None
                        job.stats = stats
                        job.status = "done"
                except Exception as e:
                    cap.flush()
                    with app_state.lock:
                        job.error = str(e)
                        job.status = "error"
                finally:
                    if state_db is not None:
                        state_db.close()
                    sys.stdout = orig_stdout

            threading.Thread(target=_worker, daemon=True).start()
            self._send_json({"job_id": job_id})

    return SyncRequestHandler


def create_server(host: str = "127.0.0.1", port: int = 41598) -> ThreadingHTTPServer:
    """Create the ThreadingHTTPServer, falling back to an ephemeral port if busy."""
    app_state = SyncAppState()
    handler_cls = make_handler(app_state)
    try:
        server = ThreadingHTTPServer((host, port), handler_cls)
    except OSError:
        server = ThreadingHTTPServer((host, 0), handler_cls)
    server.app_state = app_state  # type: ignore[attr-defined]
    return server
