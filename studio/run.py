"""Run one local server. Multiple workers would duplicate the processing queue."""
import argparse
import logging
import socket
import threading
import webbrowser
import sys
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    log_dir = Path(__file__).parent / "data"
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(log_dir / "app.log", encoding="utf-8")])
    url = f"http://127.0.0.1:{args.port}"
    # Bind first to prevent a second queue worker on the same port.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", args.port))
        sock.listen(128)
    except OSError:
        print(f"Port {args.port} is in use. Open {url} or choose --port.")
        if not args.no_browser:
            webbrowser.open(url)
        raise SystemExit(1)
    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    config = uvicorn.Config("shorts.app:app", host="127.0.0.1", port=args.port, workers=1, access_log=False)
    try:
        uvicorn.Server(config).run(sockets=[sock])
    finally:
        sock.close()
