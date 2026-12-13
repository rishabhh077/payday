"""PayDay for the Mac: a menu bar app that runs the website on this computer only (127.0.0.1) and opens it, already
signed in, in your browser. Run it with `python desktop.py`, or build PayDay.app with deploy/build-mac.sh.

This file sets everything up BEFORE `import app`, because app.py reads its settings when it
is imported. It never goes through app.py's `__main__`."""
import atexit
import logging
import os
import socket
import sys
import threading
import urllib.request
import webbrowser
from contextlib import closing
from pathlib import Path

PORT = int(os.environ.get("PAYDAY_DESKTOP_PORT", 5057))  # fixed, so a second launch can find the first
BASE = f"http://127.0.0.1:{PORT}"
DATA = Path.home() / "Library" / "Application Support" / "PayDay"
LOGS = Path.home() / "Library" / "Logs" / "PayDay"
SOCK = DATA / "open.sock"  # a second launch tells the running copy to open the browser through this


def setup():
    """Folders, the log file and the settings app.py will read. Runs before `import app`."""
    DATA.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    # A windowed app has no stderr: send everything, tracebacks included, to a log file, so a crash is never silent.
    stream = open(LOGS / "payday.log", "a", buffering=1)
    sys.stdout = sys.stderr = stream
    logging.basicConfig(stream=stream, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("payday.reminders").propagate = False  # app.py gives it its own handler on this same file
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # its access lines would print the one-use sign-in token
    # A desktop copy is private to this Mac: no public-host rules, no Postgres, no debugger, no timer endpoint.
    for name in ("DATABASE_URL", "PAYDAY_BASE_URL", "PAYDAY_HTTPS", "PAYDAY_DEBUG", "VERCEL", "CRON_SECRET",
                 "PAYDAY_SIGNUP_EMAILS", "PAYDAY_SIGNUP_OPEN", "PAYDAY_PROXIES",
                 "PAYDAY_SCHEDULER"):  # nothing is sent until email can be set up, or due reminders would fail for good
        os.environ.pop(name, None)
    os.environ.update(PAYDAY_DB=str(DATA / "payday.db"), PAYDAY_LOCAL_LOGIN="1")


def tell_running_copy():
    """True if another PayDay is running and has been asked to open the browser."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    try:
        s.connect(str(SOCK))
        s.sendall(b"open\n")
        return True
    except OSError:
        return False
    finally:
        s.close()


def listen_for_second_launch():
    """Bind the socket (this also marks us as the running copy). Returns it, or None if another copy owns it."""
    for _ in range(2):
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(SOCK))
            server.listen(4)
            atexit.register(lambda: SOCK.unlink(missing_ok=True))
            return server
        except OSError:
            server.close()
            if tell_running_copy():
                return None
            SOCK.unlink(missing_ok=True)  # nobody answered: a leftover file from a crash
    raise RuntimeError("could not take the PayDay socket")


def healthy():
    try:
        with urllib.request.urlopen(f"{BASE}/health", timeout=2) as r:
            return r.status == 200 and b'"ok"' in r.read()
    except OSError:
        return False


def wait_until_up(seconds=20):
    for _ in range(seconds * 10):
        if healthy():
            return True
        threading.Event().wait(0.1)
    return False


def main():
    setup()
    logging.info("PayDay desktop starting, data in %s", DATA)
    server_socket = listen_for_second_launch()
    if server_socket is None:
        logging.info("another PayDay is running; asked it to open the browser")
        return
    if healthy():  # the port is answered by something that is not us (a copy without the socket)
        logging.info("a PayDay already answers on port %s; opening it", PORT)
        webbrowser.open(BASE)
        return

    import app  # after setup(): it reads PAYDAY_DB at import
    # Two flags, because slice 2 turns sending on while the desktop still has no sign-in.
    app.app.config["DESKTOP"] = True  # no "Sign out", and the sign-in page points at the menu bar
    app.app.config["SENDING_OFF"] = True  # no manual send, and the pages say email is not sent yet
    import rumps
    import rumps.rumps

    with closing(app.connect()) as db:
        app.ensure_local_owner(db)  # before the server starts: the first account must be ours

    def serve():
        try:
            app.app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)
        except Exception:
            logging.exception("the PayDay server stopped")
            raise

    threading.Thread(target=serve, daemon=True, name="payday-server").start()

    def open_payday(_=None):
        if not wait_until_up():
            rumps.alert("PayDay did not start", f"See {LOGS / 'payday.log'}")
            return
        webbrowser.open(f"{BASE}/local-login?token={app.new_local_token()}")  # a fresh one-use token every time

    def answer_second_launches():
        while True:
            conn, _ = server_socket.accept()
            conn.close()
            open_payday()

    threading.Thread(target=answer_second_launches, daemon=True, name="payday-second-launch").start()

    def quit_payday(_):
        SOCK.unlink(missing_ok=True)
        rumps.quit_application()  # the server thread ends with the process

    # Opening a running app again in Finder starts no new process: macOS sends "reopen", which rumps does not handle.
    def applicationShouldHandleReopen_hasVisibleWindows_(self, sender, has_windows):
        open_payday()
        return True

    rumps.rumps.NSApp.applicationShouldHandleReopen_hasVisibleWindows_ = applicationShouldHandleReopen_hasVisibleWindows_

    rumps.App("PayDay", title="PayDay", quit_button=None,
              menu=[rumps.MenuItem("Open PayDay", callback=open_payday), None, rumps.MenuItem("Quit", callback=quit_payday)]).run()


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        logging.exception("PayDay desktop crashed")
        raise
