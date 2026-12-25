"""Native console smoke driver; only synthetic loopback data and temporary files.

The HTTP gate proves console ownership was checked before the observer attaches.
No timing assumption about onefile extraction is needed.
"""

import base64
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from uuid import uuid4


def main():
    exe, mode, outcome = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    reached, release = threading.Event(), threading.Event()
    progress_seen = threading.Event()
    pending_seen = threading.Event()
    first_wait_seen = threading.Event()
    check_progress = mode in ("owned", "basic-retry") and outcome == "success"
    token = uuid4().hex
    rejected = uuid4().hex
    username = "retryuser"
    basic_retry = mode == "basic-retry"
    token_retry = mode == "token-retry"
    entered_interactively = mode in ("prompt", "basic-retry")
    def authorization(secret):
        if basic_retry:
            return "Basic " + base64.b64encode(f"{username}:{secret}".encode("ascii")).decode("ascii")
        return "Token " + secret
    requests_seen = []

    def send_json(handler, status, records):
        body = json.dumps(records).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    root = exe.parent
    (root / "symbols").mkdir()
    (root / "footprints").mkdir()
    repo = Path(__file__).resolve().parents[3]
    shutil.copyfile(repo / "symbols/Diodes.SchLib", root / "symbols/Diodes.SchLib")
    footprint = root / "footprints/Diodes.PcbLib"
    if outcome == "corrupt":
        footprint.write_bytes(b"invalid compound document")
    else:
        shutil.copyfile(repo / "footprints/Diodes.PcbLib", footprint)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            reached.set()
            release.wait(30)
            header = self.headers.get("Authorization")
            if outcome == "error" or header != authorization(token):
                requests_seen.append("rejected")
                if outcome == "error":
                    reason = "Authentication credentials were not provided."
                else:
                    reason = "Invalid username/password." if basic_retry else "Invalid token."
                send_json(self, 401, {"detail": reason})
                return
            requests_seen.append("accepted")
            if check_progress and self.path.startswith("/api/part/category/"):
                first_wait_seen.wait(4)
            parameters = [
                {"pk": 1, "model_id": 20, "template": 1, "data": "Diodes.SchLib:Diode",
                 "template_detail": {"pk": 1, "name": "Altium Symbol", "units": ""}},
                {"pk": 2, "model_id": 20, "template": 2, "data": "Diodes.PcbLib:MiniMELF",
                 "template_detail": {"pk": 2, "name": "Altium Footprint", "units": ""}},
            ]
            records = ([{"pk": 1, "name": "Resistors", "parent": None}]
                       if self.path.startswith("/api/part/category/") else
                       [{"pk": 20, "IPN": "SYNTHETIC-20", "category": 1, "parameters": parameters}])
            if outcome == "warnings" and self.path.startswith("/api/part/?"):
                wrong_case = dict(parameters[1], pk=3, model_id=21, data="Diodes:MINIMELF")
                records.append({"pk": 21, "IPN": "SYNTHETIC-21", "category": 1, "parameters": [wrong_case]})
            if check_progress and self.path.startswith("/api/part/?"):
                if "offset=1" in self.path:
                    pending_seen.wait(5)
                    records[0].update(pk=21, IPN="SYNTHETIC-21")
                    for parameter in parameters:
                        parameter.update(pk=parameter["pk"] + 2, model_id=21)
                    next_page = None
                else:
                    time.sleep(0.4)  # A slow page on the disposable loopback server.
                    next_page = "?category=1&cascade=true&parameters=true&offset=1"
                records = {"count": 2, "results": records, "next": next_page}
            send_json(self, 200, records)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = root / "config.toml"
    auth_method = "basic" if basic_retry else "token"
    config.write_text(f'[inventree]\nbase_url="http://127.0.0.1:{server.server_port}"\n'
                      f'auth="{auth_method}"\nretries=0\n[scope]\nroot_category_path=["Resistors"]\n'
                      '[sync]\noutput="components.sqlite"\ndblib="Components.DbLib"\n'
                      '[libraries]\nsymbols="symbols"\nfootprints="footprints"\n', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")
           and k.upper() not in {"CI", "GITHUB_ACTIONS", "TF_BUILD", "VIRTUAL_ENV", "NO_COLOR", "TERM"}}
    if entered_interactively:
        env.pop("INVENTREE_API_TOKEN", None)
    else:
        env["INVENTREE_API_TOKEN"] = rejected if token_retry else token
    env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
    if mode == "ci":
        env["GITHUB_ACTIONS"] = "true"

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FreeConsole()
    kernel.AttachConsole.argtypes = [wintypes.DWORD]
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    class Coord(ctypes.Structure):
        _fields_ = [("x", wintypes.SHORT), ("y", wintypes.SHORT)]
    kernel.ReadConsoleOutputCharacterW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, Coord, ctypes.POINTER(wintypes.DWORD)]
    kernel.ReadConsoleOutputAttribute.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.WORD),
                                                   wintypes.DWORD, Coord, ctypes.POINTER(wintypes.DWORD)]
    class Character(ctypes.Union):
        _fields_ = [("UnicodeChar", wintypes.WCHAR), ("AsciiChar", ctypes.c_char)]
    class Key(ctypes.Structure):
        _fields_ = [("down", wintypes.BOOL), ("repeat", wintypes.WORD), ("virtual", wintypes.WORD), ("scan", wintypes.WORD), ("character", Character), ("control", wintypes.DWORD)]
    class Event(ctypes.Union):
        _fields_ = [("key", Key), ("padding", ctypes.c_byte * 16)]
    class InputRecord(ctypes.Structure):
        _fields_ = [("type", wintypes.WORD), ("event", Event)]
    kernel.WriteConsoleInputW.argtypes = [wintypes.HANDLE, ctypes.POINTER(InputRecord), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    # In terminal mode PowerShell remains attached while its child runs.
    command = [str(exe), "--no-color"] if basic_retry else [str(exe)]
    if mode == "terminal":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        command = [str(shell), "-NoProfile", "-Command", "& '" + str(exe).replace("'", "''") + "'; exit $LASTEXITCODE"]
    process = subprocess.Popen(command, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup)
    handles = []
    screen = ""
    paused = False
    colored = False
    yellow = False
    try:
        # Prompt mode attaches before the API call to supply hidden input.
        # The other modes wait so observation cannot affect console ownership.
        if not entered_interactively and not reached.wait(25):
            raise RuntimeError(f"Executable did not reach loopback API; status={process.poll()}")
        for _ in range(100):
            if kernel.AttachConsole(process.pid):
                break
            time.sleep(0.02)
        else:
            raise ctypes.WinError(ctypes.get_last_error())
        for name in ("CONOUT$", "CONIN$"):
            handle = kernel.CreateFileW(name, 0xC0000000, 3, None, 3, 0, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
        entered = False
        user_entries = password_entries = 0
        exposed = False
        def send_keys(text):
            keys = (InputRecord * (len(text) + 1))()
            for i, char in enumerate(text + "\r"):
                vk = 13 if char == "\r" else ord(char.upper())
                keys[i] = InputRecord(1, Event(key=Key(True, 1, vk, 0, Character(UnicodeChar=char), 0)))
            written = wintypes.DWORD()
            if not kernel.WriteConsoleInputW(handles[1], keys, len(keys), ctypes.byref(written)) or written.value != len(keys):
                raise RuntimeError("Cannot supply synthetic credentials")
        release.set()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            buffer, count = ctypes.create_unicode_buffer(32768), wintypes.DWORD()
            if kernel.ReadConsoleOutputCharacterW(handles[0], buffer, 32767, Coord(0, 0), ctypes.byref(count)):
                screen = buffer.value
                if check_progress and "1 / 2 components" in screen and "50%" in screen:
                    progress_seen.set()
                    if "Waiting for next page" in screen:
                        pending_seen.set()
                if check_progress and "Waiting for server response" in screen and "[3/8]" not in screen:
                    first_wait_seen.set()
                if outcome == "warnings" and "[WARNING]" in screen:
                    attrs = (wintypes.WORD * 32768)()
                    if kernel.ReadConsoleOutputAttribute(handles[0], attrs, 32767, Coord(0, 0), ctypes.byref(count)):
                        yellow = (attrs[screen.index("[WARNING]")] & 15) in (6, 14)
                if check_progress and "[1/8]" in screen:
                    attrs = (wintypes.WORD * 32768)()
                    if kernel.ReadConsoleOutputAttribute(handles[0], attrs, 32767, Coord(0, 0), ctypes.byref(count)):
                        colored = (attrs[screen.index("[1/8]")] & 15) in (3, 11)
            exposed |= token in screen or rejected in screen
            if (mode == "prompt" or token_retry) and "API token:" in screen and not entered:
                send_keys(token)
                entered = True
            if basic_retry:
                if "Username:" in screen and user_entries == 0:
                    send_keys(username)
                    user_entries += 1
                if f"Username [{username}]" in screen and user_entries == 1:
                    send_keys("")
                    user_entries += 1
                if screen.count("Password:") > password_entries and password_entries < user_entries:
                    send_keys(rejected if password_entries == 0 else token)
                    password_entries += 1
                    entered = password_entries == 2
            if "Press Enter to close this window..." in screen:
                paused = True
                if process.poll() is not None:
                    raise RuntimeError("Console prompt did not wait")
                record = InputRecord(1, Event(key=Key(True, 1, 13, 0, Character(UnicodeChar="\r"), 0)))
                if not kernel.WriteConsoleInputW(handles[1], ctypes.byref(record), 1, ctypes.byref(count)):
                    raise ctypes.WinError(ctypes.get_last_error())
                break
            if process.poll() is not None:
                break
            time.sleep(0.02)
        code = process.wait(timeout=10)
        log, = (root / "logs").glob("*.log")
        contents = log.read_text(encoding="utf-8")
        exposed |= token in contents or rejected in contents or authorization(rejected) in contents or authorization(token) in contents
        report = {"entered": entered, "rejections": requests_seen.count("rejected"),
                  "first_wait": first_wait_seen.is_set(), "next_wait": pending_seen.is_set(), "progress": progress_seen.is_set(), "colored": colored, "returncode": code, "paused": paused, "published": (root / "components.sqlite").is_file(),
                  "yellow": yellow, "warnings": "[WARNING]  Synchronization completed with warnings." in screen,
                  "success": "Synchronization completed successfully" in screen, "api_error": "API error" in screen,
                  "secret_leaked": exposed, "screen": screen.strip() if not exposed else "<redacted>"}
    finally:
        release.set()
        for handle in handles:
            kernel.CloseHandle(handle)
        kernel.FreeConsole()
        if process.poll() is None:
            process.kill()
            process.wait()
        server.shutdown()
        server.server_close()
    print(json.dumps(report))


if __name__ == "__main__":
    main()
