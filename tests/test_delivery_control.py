from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from kakao_mma_news.delivery_control import (
    _keep_delivery_awake,
    delivery_status,
    is_kakao_delivery_paused,
    pause_file_path,
    pause_kakao_delivery,
    resume_kakao_delivery,
)
from kakao_mma_news.kakao import post_to_kakao


class DeliveryControlTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows power management")
    def test_failure_restores_original_power_request(self) -> None:
        with patch("ctypes.WinDLL") as library:
            request = library.return_value.SetThreadExecutionState
            request.return_value = 0x80000001
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with _keep_delivery_awake():
                    raise RuntimeError("interrupted")
            self.assertEqual([call(0x80000003), call(0x80000001)], request.call_args_list)

    @unittest.skipUnless(os.name == "nt", "Windows direct delivery")
    def test_direct_post_refuses_enter_if_focus_changes(self):
        config = SimpleNamespace(
            target_chatroom="test", kakao_wait_seconds=1.0, kakao_step_delay_seconds=0,
            kakao_max_chunk_chars=3000, kakao_send_enter=True,
        )
        with (
            patch("kakao_mma_news.kakao.is_kakao_delivery_paused", return_value=False),
            patch("kakao_mma_news.kakao.kakao_delivery_lock"),
            patch("scripts.kakao_login_guard.ensure_kakao_ready", return_value={"room_result": {"hwnd": 100}}),
            patch("scripts.kakao_login_guard.focus_room_input", return_value=101),
            patch("scripts.kakao_login_guard.require_message_focus", side_effect=[None, RuntimeError("lost focus")]),
            patch("pyperclip.copy"),
            patch("pyautogui.hotkey") as paste,
            patch("pyautogui.press") as press,
        ):
            with self.assertRaisesRegex(RuntimeError, "lost focus"):
                post_to_kakao(config, "dummy")
        paste.assert_called_once_with("ctrl", "v")
        press.assert_not_called()

    def test_pause_and_resume_use_configured_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            marker = Path(temporary_directory) / "delivery.pause"
            with patch.dict(os.environ, {"KAKAO_DELIVERY_PAUSE_FILE": str(marker)}):
                self.assertEqual(pause_file_path(), marker)
                self.assertFalse(is_kakao_delivery_paused())

                pause_kakao_delivery()
                self.assertTrue(is_kakao_delivery_paused())
                self.assertEqual(delivery_status()["delivery_status"], "paused")

                resume_kakao_delivery()
                self.assertFalse(is_kakao_delivery_paused())
                self.assertEqual(delivery_status()["delivery_status"], "enabled")

    def test_direct_kakao_post_stops_before_touching_the_ui(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            marker = Path(temporary_directory) / "delivery.pause"
            with patch.dict(os.environ, {"KAKAO_DELIVERY_PAUSE_FILE": str(marker)}):
                pause_kakao_delivery()
                self.assertFalse(post_to_kakao(object(), "test message"))


if __name__ == "__main__":
    unittest.main()
