import ctypes
import json
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
DEFAULT_PORT = 8787
HEALTH_TIMEOUT_S = 15.0
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def healthy(port: int, timeout: float = HEALTH_TIMEOUT_S) -> bool:
    try:
        with _NO_PROXY_OPENER.open(f"http://{HOST}:{port}/api/health", timeout=timeout) as resp:
            data = json.loads(resp.read(65536).decode("utf-8"))
            return isinstance(data, dict) and data.get("ok") is True
    except Exception:
        return False


def _keep_alive_loop(
    port: int,
    proc: subprocess.Popen | None = None,
    *,
    interval: float = 5.0,
    max_failures: int = 3,
) -> None:
    failures = 0
    while True:
        time.sleep(interval)
        if proc is not None and proc.poll() is not None:
            if not healthy(port, timeout=HEALTH_TIMEOUT_S):
                return
            proc = None
            failures = 0
            continue
        if healthy(port, timeout=HEALTH_TIMEOUT_S):
            failures = 0
        else:
            failures += 1
            if failures >= max_failures:
                return


def show_error(message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, message, "SubExtract", 0x10)
    except Exception:
        if sys.stderr is not None:
            print(message, file=sys.stderr)


def _report_error(message: str, *, headless: bool, log_path: Path | None = None) -> None:
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"[launcher] {message}\n")
        except OSError:
            pass
    if headless:
        if sys.stderr is not None:
            print(message, file=sys.stderr)
    else:
        show_error(message)


def main() -> int:
    args = sys.argv[1:]
    no_browser = "--no-browser" in args
    keep_alive = "--keep-alive" in args
    headless = no_browser or keep_alive
    log_dir = ROOT / "data"
    log_path = log_dir / "server.log"
    port = DEFAULT_PORT
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
            if not (1 <= port <= 65535):
                raise ValueError("port out of range")
        except (IndexError, ValueError):
            _report_error("Tham số --port không hợp lệ.", headless=headless, log_path=log_path)
            return 2

    url = f"http://{HOST}:{port}/"
    if healthy(port, timeout=HEALTH_TIMEOUT_S):
        if not no_browser:
            webbrowser.open(url)
        if keep_alive:
            _keep_alive_loop(port, None)
        return 0

    log_dir.mkdir(parents=True, exist_ok=True)
    # Xoay vòng log: quá 5 MB thì dồn sang server.log.1 (giữ 1 thế hệ).
    if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
        rotated = log_dir / "server.log.1"
        if rotated.exists():
            rotated.unlink()
        log_path.replace(rotated)
    venv_python = ROOT / ".venv" / "Scripts" / "python.exe"
    python_exe = str(venv_python) if venv_python.exists() else sys.executable
    with open(log_path, "ab") as log:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [python_exe, "-m", "uvicorn", "app.main:app", "--host", HOST, "--port", str(port)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=flags,
            close_fds=True,
        )

    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        probe_timeout = min(HEALTH_TIMEOUT_S, max(1.0, remaining))
        if healthy(port, timeout=probe_timeout):
            if not no_browser:
                webbrowser.open(url)
            if keep_alive:
                _keep_alive_loop(port, proc)
            return 0
        if proc.poll() is not None:
            if healthy(port, timeout=min(HEALTH_TIMEOUT_S, max(1.0, deadline - time.monotonic()))):
                if not no_browser:
                    webbrowser.open(url)
                if keep_alive:
                    _keep_alive_loop(port, None)
                return 0
            break
        time.sleep(0.5)

    err_msg = (
        f"Không khởi động được SubExtract trên cổng {port} sau 60 giây.\n"
        f"Xem log tại: {log_path}"
    )
    _report_error(err_msg, headless=headless, log_path=log_path)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
