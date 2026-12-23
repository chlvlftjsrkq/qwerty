from __future__ import annotations

import platform
import time

from .config import Config
from .delivery_control import is_kakao_delivery_paused, kakao_delivery_lock


def split_message(message: str, max_chars: int) -> list[str]:
    if len(message) <= max_chars:
        return [message]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in message.splitlines():
        line_len = len(line) + 1
        if current and current_len + line_len > max_chars:
            chunks.append("\n".join(current).strip())
            current = []
            current_len = 0
        if line_len > max_chars:
            for start in range(0, len(line), max_chars):
                chunks.append(line[start : start + max_chars])
            continue
        current.append(line)
        current_len += line_len
    if current:
        chunks.append("\n".join(current).strip())
    return [chunk for chunk in chunks if chunk]


def post_to_kakao(config: Config, message: str) -> bool:
    if is_kakao_delivery_paused():
        return False
    if platform.system() != "Windows":
        raise RuntimeError("PC 카카오톡 자동 게시는 Windows GUI 환경에서만 실행할 수 있습니다.")
    room = config.target_chatroom
    if not room:
        raise RuntimeError("TARGET_CHATROOM이 비어 있습니다.")

    import pyautogui
    import pyperclip
    from scripts.kakao_login_guard import (
        ensure_kakao_ready, focus_room_input, require_message_focus,
    )

    with kakao_delivery_lock():
        if is_kakao_delivery_paused():
            return False
        guard = ensure_kakao_ready(room=room, wait_seconds=max(15.0, config.kakao_wait_seconds))
        hwnd = guard["room_result"]["hwnd"]
        chunks = split_message(message, config.kakao_max_chunk_chars)
        for index, chunk in enumerate(chunks, start=1):
            if is_kakao_delivery_paused():
                return False
            edit = focus_room_input(room, hwnd)
            body = chunk if len(chunks) == 1 else f"({index}/{len(chunks)})\n{chunk}"
            pyperclip.copy(body)
            require_message_focus(room, hwnd, edit)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(config.kakao_step_delay_seconds)
            if config.kakao_send_enter:
                require_message_focus(room, hwnd, edit)
                pyautogui.press("enter")
            time.sleep(config.kakao_step_delay_seconds)
    return True
