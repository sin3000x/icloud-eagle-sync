#!/usr/bin/env python3
"""Launch the graphical Web UI for icloud-eagle-sync."""

import argparse
import threading
import webbrowser

from icloud_eagle_sync.web_server import create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 iCloud <-> Eagle 双向同步图形界面")
    parser.add_argument("--port", type=int, default=41598, help="本地服务端口（默认 41598）")
    parser.add_argument("--no-browser", action="store_true", help="仅启动服务，不自动打开浏览器")
    args = parser.parse_args()

    server = create_server(host="127.0.0.1", port=args.port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"

    print("=" * 60)
    print(f"iCloud <-> Eagle 同步图形界面已启动: {url}")
    print("按 Ctrl+C 可退出服务。")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止图形界面服务。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
