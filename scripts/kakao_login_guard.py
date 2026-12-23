from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT_DIR = Path(__file__).resolve().parents[1]
for candidate in (
    ROOT_DIR / ".venv" / "Lib" / "site-packages",
    Path.home()
    / ".cache"
    / "codex-runtimes"
    / "codex-primary-runtime"
    / "dependencies"
    / "python"
    / "Lib"
    / "site-packages",
):
    if candidate.exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import pyautogui
import pyperclip
import win32api
import win32con
import win32gui
import win32process
import win32service
import win32ts

try:
    from kakao_mcp import controller
except Exception:
    controller = None


APP_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "qwerty"
SECRET_PATH = APP_DIR / "kakao-password.dpapi"
DEFAULT_KAKAO_PATHS = (
    Path(r"C:\Program Files\Kakao\KakaoTalk\KakaoTalk.exe"),
    Path(r"C:\Program Files (x86)\Kakao\KakaoTalk\KakaoTalk.exe"),
)

pyautogui.FAILSAFE = False


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("hwndActive", ctypes.wintypes.HWND),
        ("hwndFocus", ctypes.wintypes.HWND),
        ("hwndCapture", ctypes.wintypes.HWND),
        ("hwndMenuOwner", ctypes.wintypes.HWND),
        ("hwndMoveSize", ctypes.wintypes.HWND),
        ("hwndCaret", ctypes.wintypes.HWND),
        ("rcCaret", ctypes.wintypes.RECT),
    ]


def _input_desktop_ready() -> bool:
    """Never switch desktops or try to unlock Windows."""
    try:
        state = win32ts.WTSQuerySessionInformation(
            win32ts.WTS_CURRENT_SERVER_HANDLE, win32ts.WTS_CURRENT_SESSION, win32ts.WTSConnectState,
        )
        if state != win32ts.WTSActive:
            return False
        desktop = win32service.OpenInputDesktop(0, False, win32con.DESKTOP_READOBJECTS)
        try:
            name = win32service.GetUserObjectInformation(desktop, win32con.UOI_NAME)
            return name.casefold() == "default" and bool(win32gui.GetForegroundWindow())
        finally:
            desktop.CloseDesktop()
    except win32api.error:
        return False


def _wait_until(check: Callable[[], Any], seconds: float, interval: float = 0.15) -> Any:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        result = check()
        remaining = deadline - time.monotonic()
        if result or remaining <= 0:
            return result
        time.sleep(min(interval, remaining))


def _kakao_pid(hwnd: int) -> int | None:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            path = Path(win32process.GetModuleFileNameEx(handle, 0))
            return pid if path in DEFAULT_KAKAO_PATHS else None
        finally:
            handle.Close()
    except win32api.error:
        return None


def _focus_matches(root: int, edit: int) -> bool:
    # GetFocus() would read the Python thread, not the thread owning the Edit.
    if not _input_desktop_ready() or win32gui.GetForegroundWindow() != root:
        return False
    info = _GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    thread, _ = win32process.GetWindowThreadProcessId(root)
    return bool(
        ctypes.windll.user32.GetGUIThreadInfo(thread, ctypes.byref(info))
        and info.hwndActive == root and info.hwndFocus == edit
        and win32gui.IsChild(root, edit)
        and win32gui.IsWindowVisible(edit) and win32gui.IsWindowEnabled(edit)
    )


def _send(hwnd: int, message: int, wparam: int = 0, lparam: int | str = 0) -> int:
    ok, value = win32gui.SendMessageTimeout(
        hwnd, message, wparam, lparam, win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK, 600,
    )
    if not ok:
        raise RuntimeError("KakaoTalk control did not respond.")
    return value


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.c_void_p),
    ]


CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPT32 = ctypes.windll.crypt32
KERNEL32 = ctypes.windll.kernel32
KERNEL32.LocalFree.argtypes = [ctypes.c_void_p]
KERNEL32.LocalFree.restype = ctypes.c_void_p


def _blob_from_bytes(data: bytes) -> tuple[DATA_BLOB, ctypes.Array[ctypes.c_char]]:
    buffer = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.c_void_p)), buffer


def _bytes_from_blob(blob: DATA_BLOB) -> bytes:
    if not blob.pbData or blob.cbData == 0:
        return b""
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        KERNEL32.LocalFree(blob.pbData)


def protect_secret(text: str) -> bytes:
    input_blob, _buffer = _blob_from_bytes(text.encode("utf-8"))
    output_blob = DATA_BLOB()
    ok = CRYPT32.CryptProtectData(
        ctypes.byref(input_blob),
        "qwerty KakaoTalk password",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not ok:
        raise ctypes.WinError()
    return _bytes_from_blob(output_blob)


def unprotect_secret(data: bytes) -> str:
    input_blob, _buffer = _blob_from_bytes(data)
    output_blob = DATA_BLOB()
    ok = CRYPT32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not ok:
        raise ctypes.WinError()
    return _bytes_from_blob(output_blob).decode("utf-8")


def store_password_from_clipboard(secret_path: Path = SECRET_PATH) -> dict[str, Any]:
    password = pyperclip.paste().rstrip("\r\n")
    if not password:
        raise RuntimeError("Clipboard is empty; KakaoTalk password was not stored.")

    secret_path.parent.mkdir(parents=True, exist_ok=True)
    secret_path.write_text(base64.b64encode(protect_secret(password)).decode("ascii"), encoding="ascii")
    return {"stored": True, "path": str(secret_path)}


def load_password(secret_path: Path = SECRET_PATH) -> str:
    if not secret_path.exists():
        raise FileNotFoundError(f"KakaoTalk password secret was not found: {secret_path}")
    encrypted = base64.b64decode(secret_path.read_text(encoding="ascii").strip())
    return unprotect_secret(encrypted)


def _enum_top_windows() -> list[int]:
    result: list[int] = []

    def cb(hwnd: int, _extra: object) -> bool:
        if win32gui.IsWindowVisible(hwnd):
            result.append(hwnd)
        return True

    win32gui.EnumWindows(cb, None)
    return result


def _window_text(hwnd: int) -> str:
    try:
        return win32gui.GetWindowText(hwnd)
    except Exception:
        return ""


def _window_class(hwnd: int) -> str:
    try:
        return win32gui.GetClassName(hwnd)
    except Exception:
        return ""


def _visible_child_windows(root_hwnd: int) -> list[int]:
    result: list[int] = []
    # EnumChildWindows already traverses descendants, including nested edits.
    win32gui.EnumChildWindows(root_hwnd, lambda child, _: result.append(child) or True, None)
    return [hwnd for hwnd in result if win32gui.IsWindowVisible(hwnd)]


def _visible_child_edits(root_hwnd: int) -> list[int]:
    edits: list[int] = []
    for hwnd in _visible_child_windows(root_hwnd):
        if _window_class(hwnd) != "Edit":
            continue
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right - left >= 80 and bottom - top >= 14:
            edits.append(hwnd)
    return edits


def find_login_window() -> int | None:
    for hwnd in _enum_top_windows():
        if _window_text(hwnd) != "카카오톡":
            continue
        if _window_class(hwnd) != "EVA_Window":
            continue
        if _kakao_pid(hwnd):
            return hwnd
    return None


def find_main_window() -> int | None:
    for hwnd in _enum_top_windows():
        if _window_text(hwnd) == "카카오톡" and _window_class(hwnd) == "EVA_Window_Dblclk" and _kakao_pid(hwnd):
            return hwnd
    return None


def _foreground(hwnd: int) -> bool:
    return bool(
        _input_desktop_ready() and win32gui.GetForegroundWindow() == hwnd
        and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd)
        and win32gui.IsWindowEnabled(hwnd)
    )


def _bring_to_front(hwnd: int) -> bool:
    if not _input_desktop_ready() or not win32gui.IsWindowEnabled(hwnd):
        return False
    if _foreground(hwnd):
        return True
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        pass
    if not _foreground(hwnd) and controller is not None and _input_desktop_ready():
        controller.bring_window_to_front(hwnd)
    return bool(_wait_until(lambda: _foreground(hwnd), 1.5))


def _rect_center(hwnd: int) -> tuple[int, int]:
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    return (left + right) // 2, (top + bottom) // 2


def launch_kakao_if_needed(wait_seconds: float = 2.0) -> None:
    if find_main_window() or find_login_window():
        return
    for path in DEFAULT_KAKAO_PATHS:
        if path.exists():
            subprocess.Popen([str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(wait_seconds)
            return


def _password_field(root: int) -> int | None:
    if find_login_window() != root or not _foreground(root):
        return None
    owner = _kakao_pid(root)
    if not owner:
        return None
    fields = []
    for edit in _visible_child_edits(root):
        style = win32gui.GetWindowLong(edit, win32con.GWL_STYLE)
        if (
            style & win32con.ES_PASSWORD and not style & win32con.ES_READONLY
            and win32gui.IsWindowEnabled(edit) and win32gui.IsChild(root, edit)
            and win32process.GetWindowThreadProcessId(edit)[1] == owner
            and _send(edit, win32con.EM_GETPASSWORDCHAR)
        ):
            fields.append(edit)
    return fields[0] if len(fields) == 1 else None


def _focus_edit(root: int, edit: int) -> bool:
    if _focus_matches(root, edit):
        return True
    point = _rect_center(edit)
    if not _foreground(root) or win32gui.WindowFromPoint(point) != edit:
        return False
    pyautogui.click(*point)
    return bool(_wait_until(lambda: _focus_matches(root, edit), 1.0))


def _require_password_focus(root: int, edit: int) -> None:
    if _password_field(root) != edit or not _focus_matches(root, edit):
        raise RuntimeError("KakaoTalk password field or focus changed; login stopped.")


def _submit_password(root: int, edit: int, secret_path: Path) -> None:
    if not _focus_edit(root, edit):
        raise RuntimeError("KakaoTalk password field is not focused; login stopped.")
    _require_password_focus(root, edit)
    if _send(edit, win32con.WM_GETTEXTLENGTH):
        raise RuntimeError("KakaoTalk password field already contains input; finish login manually.")
    password = load_password(secret_path)
    try:
        if not password or any(ch in password for ch in ("\r", "\n", "\0")):
            raise RuntimeError("Invalid stored KakaoTalk password format.")
        _require_password_focus(root, edit)
        # Address the verified masked control directly. Never put the secret
        # on the clipboard or send it to the system's current keyboard focus.
        if not _send(edit, win32con.WM_SETTEXT, 0, password):
            raise RuntimeError("KakaoTalk refused direct password entry.")
        if _send(edit, win32con.WM_GETTEXTLENGTH) != len(password.encode("utf-16-le")) // 2:
            raise RuntimeError("KakaoTalk password input could not be confirmed.")
    finally:
        del password
    _require_password_focus(root, edit)
    _post_enter(edit)


def _post_enter(edit: int) -> None:
    win32gui.PostMessage(edit, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0x001C0001)
    # KakaoTalk can ignore a down/up pair queued in the same instant.
    time.sleep(0.12)
    if win32gui.IsWindow(edit):
        win32gui.PostMessage(edit, win32con.WM_KEYUP, win32con.VK_RETURN, 0xC01C0001)


def _ready_main_window() -> int | None:
    if not _input_desktop_ready() or find_login_window():
        return None
    main = find_main_window()
    if not main or not win32gui.IsWindowEnabled(main):
        return None
    try:
        _send(main, win32con.WM_NULL)
        children = _visible_child_windows(main)
        # A locked KakaoTalk window can retain the main window's title/class.
        # Its PIN edits are much smaller than normal login controls.
        if any(
            _window_class(child) == "Edit"
            and win32gui.GetWindowLong(child, win32con.GWL_STYLE) & win32con.ES_PASSWORD
            for child in children
        ):
            return None
        if not any(
            _window_class(child) == "EVA_ChildWindow" and "MainView" in _window_text(child)
            for child in children
        ):
            return None
    except (win32api.error, RuntimeError):
        return None
    return main


def _require_main(wait_seconds: float) -> int:
    def stable_main() -> int | None:
        candidate = _ready_main_window()
        if candidate:
            time.sleep(0.25)
            if candidate == _ready_main_window():
                return candidate
        return None

    main = _wait_until(stable_main, wait_seconds, 0.3)
    if not main:
        raise RuntimeError("KakaoTalk login not confirmed; check the desktop, login or additional verification.")
    return main


def login_with_stored_password(secret_path: Path = SECRET_PATH, wait_seconds: float = 15.0) -> dict[str, Any]:
    if not _wait_until(_input_desktop_ready, wait_seconds, 0.3):
        raise RuntimeError("Windows input desktop is locked or unavailable; KakaoTalk input stopped.")
    launch_kakao_if_needed()
    if not _wait_until(lambda: find_login_window() or find_main_window(), wait_seconds):
        raise RuntimeError("KakaoTalk login not confirmed; no KakaoTalk window appeared.")
    login_hwnd = find_login_window()
    attempted = False
    if login_hwnd:
        if not _bring_to_front(login_hwnd):
            raise RuntimeError("KakaoTalk login window is not in the foreground.")

        # KakaoTalk may finish its own automatic login while controls load.
        def login_state() -> int | None:
            return _password_field(login_hwnd) if find_login_window() else _ready_main_window()

        field = _wait_until(login_state, min(5.0, wait_seconds))
        if find_login_window():
            if not field or _password_field(login_hwnd) != field:
                raise RuntimeError("KakaoTalk has no unique verified masked password field.")
            _submit_password(login_hwnd, field, secret_path)
            attempted = True
    _require_main(wait_seconds)
    return {"login_needed": bool(login_hwnd), "login_attempted": attempted, "login_closed": True}


def _chat_list(main_hwnd: int) -> int | None:
    for hwnd in _visible_child_windows(main_hwnd):
        if _window_class(hwnd) == "EVA_Window" and "ChatRoomListView" in _window_text(hwnd):
            return hwnd
    return None


def ensure_chat_tab(wait_seconds: float = 0.5) -> bool:
    main_hwnd = _ready_main_window()
    if not main_hwnd or not _bring_to_front(main_hwnd):
        return False

    def ready() -> bool:
        return _foreground(main_hwnd) and not find_login_window() and bool(_chat_list(main_hwnd))

    if ready():
        return True
    if _foreground(main_hwnd) and not find_login_window():
        pyautogui.hotkey("ctrl", "2")
        if _wait_until(ready, wait_seconds):
            return True
    # Some builds ignore Ctrl+2. Only use the sidebar when the click still
    # belongs to the foreground main window, never a popup or another app.
    scale = (ctypes.windll.user32.GetDpiForWindow(main_hwnd) or 96) / 96
    for offset in dict.fromkeys((round(105 * scale), 105)):
        if not _foreground(main_hwnd) or find_login_window():
            return False
        left, top, _, _ = win32gui.GetWindowRect(main_hwnd)
        point = left + round(32 * scale), top + offset
        child = win32gui.WindowFromPoint(point)
        if child and win32gui.GetAncestor(child, win32con.GA_ROOT) == main_hwnd:
            pyautogui.click(*point)
            if _wait_until(ready, wait_seconds):
                return True
    return False


def _search_edit(main: int) -> int | None:
    if not _foreground(main) or find_login_window():
        return None
    view = _chat_list(main)
    if not view:
        return None
    edits = [
        edit for edit in _visible_child_edits(view)
        if win32gui.IsWindowEnabled(edit)
        and not win32gui.GetWindowLong(edit, win32con.GWL_STYLE) & (win32con.ES_PASSWORD | win32con.ES_READONLY)
        and not _send(edit, win32con.EM_GETPASSWORDCHAR)
    ]
    return edits[0] if len(edits) == 1 else None


def _search_results_visible(main: int) -> bool:
    view = _chat_list(main)
    return bool(view and any(
        _window_class(child) == controller.config.KAKAO_LIST_CONTROL_CLASS
        and _window_text(child).startswith("SearchListCtrl")
        for child in _visible_child_windows(view)
    ))


def _search_chat_room(main: int, room: str) -> bool:
    if not _foreground(main) or not _chat_list(main) or find_login_window():
        return False
    edit = _search_edit(main)
    if not edit:
        pyautogui.hotkey("ctrl", "f")
        edit = _wait_until(lambda: _search_edit(main), 2.0)
    if not edit or not _focus_edit(main, edit) or _search_edit(main) != edit:
        return False

    # Keep the MCP controller's Unicode WM_CHAR approach, but never type
    # into a hidden control or press Enter on a different window.
    _send(edit, win32con.EM_SETSEL, 0, -1)
    _send(edit, win32con.WM_CLEAR)
    for ch in room:
        if not _focus_matches(main, edit):
            return False
        _send(edit, win32con.WM_CHAR, ord(ch))
        time.sleep(0.02)
    if not _wait_until(lambda: _search_results_visible(main), 3.0):
        return False
    # The result list is created before the last character is filtered.
    time.sleep(0.8)
    if _search_edit(main) != edit or not _focus_matches(main, edit):
        return False
    value = ctypes.create_unicode_buffer(len(room.encode("utf-16-le")) // 2 + 2)
    _send(edit, win32con.WM_GETTEXT, len(value), ctypes.addressof(value))
    if value.value != room or not _search_results_visible(main) or not _focus_matches(main, edit):
        return False
    _post_enter(edit)
    return True


def find_open_room(room: str) -> dict[str, Any] | None:
    if controller is None:
        return None
    hwnd = controller.find_chat_window(room)
    if not hwnd or not _kakao_pid(hwnd) or _window_text(hwnd) != room:
        return None
    return {
        "success": True,
        "hwnd": int(hwnd),
        "already_open": True,
    }


def try_open_room(room: str, attempts: int = 4, retry_wait: float = 1.5) -> dict[str, Any]:
    if controller is None:
        raise RuntimeError("kakao_mcp controller is not available")
    if not room.strip() or not room.isprintable():
        raise ValueError("Invalid KakaoTalk room name.")
    reason = "chat tab not ready"
    for attempt in range(1, max(1, attempts) + 1):
        if attempt > 1:
            time.sleep(max(0.1, retry_wait))
        main = _require_main(2.0)
        existing = find_open_room(room)
        if existing:
            return existing
        if not ensure_chat_tab():
            reason = "chat tab not ready"
        elif not _search_chat_room(main, room):
            reason = "chat search field or focus not confirmed"
        else:
            opened = _wait_until(lambda: find_open_room(room), 2.5)
            if opened:
                return {**opened, "already_open": False}
            reason = "exact chat room not found"
        print(json.dumps({"open_attempt": attempt, "reason": reason}), flush=True)
    raise RuntimeError(f"KakaoTalk room not ready: {reason}. Delivery stopped.")


def require_room_foreground(room: str, hwnd: int) -> None:
    def ready() -> bool:
        if (
            not _foreground(hwnd) or not _ready_main_window()
            or (find_open_room(room) or {}).get("hwnd") != hwnd
        ):
            return False
        classes = {_window_class(child) for child in _visible_child_windows(hwnd)}
        return {controller.config.KAKAO_EDIT_CLASS, controller.config.KAKAO_LIST_CONTROL_CLASS} <= classes

    if not _wait_until(ready, 1.5):
        raise RuntimeError("KakaoTalk target room or foreground not confirmed; delivery stopped.")


def focus_room_input(room: str, hwnd: int) -> int:
    from kakao_mma_news.kakao_ui_guard import clear_blocking_dialogs_or_raise

    clear_blocking_dialogs_or_raise(hwnd)
    if not _bring_to_front(hwnd):
        raise RuntimeError("Unable to activate the KakaoTalk room.")
    require_room_foreground(room, hwnd)
    edits = [
        child for child in _visible_child_windows(hwnd)
        if _window_class(child) == controller.config.KAKAO_EDIT_CLASS
        and not win32gui.GetWindowLong(child, win32con.GWL_STYLE) & (win32con.ES_READONLY | win32con.ES_PASSWORD)
    ]
    if len(edits) != 1 or not _focus_edit(hwnd, edits[0]):
        raise RuntimeError("KakaoTalk message input focus not confirmed; delivery stopped.")
    return edits[0]


def require_message_focus(room: str, hwnd: int, edit: int) -> None:
    require_room_foreground(room, hwnd)
    if not _focus_matches(hwnd, edit):
        raise RuntimeError("KakaoTalk input focus changed; delivery stopped.")


def ensure_kakao_ready(
    room: str = "",
    wait_seconds: float = 15.0,
    open_room: bool = True,
    *,
    open_attempts: int = 4,
    retry_wait: float = 1.5,
    allow_login: bool = True,
) -> dict[str, Any]:
    if allow_login:
        login_result = login_with_stored_password(wait_seconds=wait_seconds)
    else:
        _require_main(wait_seconds)
        login_result = {"login_needed": False, "login_attempted": False}
    if login_result.get("login_needed") and not login_result.get("login_closed"):
        raise RuntimeError("KakaoTalk login not confirmed; delivery stopped.")
    room_result = find_open_room(room) if room else None
    chat_tab_ready = False
    if room and room_result is None and open_room:
        room_result = try_open_room(room, attempts=open_attempts, retry_wait=retry_wait)
        chat_tab_ready = not room_result.get("already_open", False)
    elif room_result is None:
        chat_tab_ready = ensure_chat_tab()
        if not chat_tab_ready:
            raise RuntimeError("KakaoTalk chat tab not confirmed; search stopped.")

    return {
        "login_window_present_before": login_result["login_needed"],
        "login": login_result,
        "chat_tab_ready": chat_tab_ready,
        "room": room,
        "room_result": room_result,
        "room_open_requested": open_room,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Store and use a KakaoTalk login password via Windows DPAPI.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("store-password-from-clipboard")

    login_parser = subparsers.add_parser("login")
    login_parser.add_argument("--room", default="")
    login_parser.add_argument("--wait-seconds", type=float, default=15.0)

    ready_parser = subparsers.add_parser("ensure-ready")
    ready_parser.add_argument("--room", default="")
    ready_parser.add_argument("--wait-seconds", type=float, default=15.0)

    subparsers.add_parser("status")
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()

    if args.command == "store-password-from-clipboard":
        result = store_password_from_clipboard()
    elif args.command == "login" and not args.room:
        result = login_with_stored_password(wait_seconds=args.wait_seconds)
    elif args.command in {"ensure-ready", "login"}:
        result = ensure_kakao_ready(room=args.room, wait_seconds=args.wait_seconds)
    elif args.command == "status":
        result = {
            "login_window_present": find_login_window() is not None,
            "main_window_present": find_main_window() is not None,
            "secret_exists": SECRET_PATH.exists(),
        }
    else:
        raise RuntimeError(f"Unsupported command: {args.command}")

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
