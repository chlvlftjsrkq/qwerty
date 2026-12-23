from __future__ import annotations

import asyncio
import ctypes
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from scripts import kakao_login_guard, post_kakao_image_attach, post_summary_mcp


class PasswordControlTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.gui = self.mock("win32gui")
        self.keys = self.mock("pyautogui")
        self.clip = self.mock("pyperclip")
        self.password = self.mock("load_password", return_value="test-only")
        self.mock("_input_desktop_ready", return_value=True)
        self.mock("launch_kakao_if_needed")
        self.mock("find_login_window", return_value=100)
        self.mock("_bring_to_front", return_value=True)
        self.mock("_foreground", return_value=True)
        self.mock("_kakao_pid", return_value=111)
        self.mock("win32process").GetWindowThreadProcessId.return_value = (1, 111)
        self.focus = self.mock("_focus_matches", return_value=True)
        self.mock("_visible_child_windows", return_value=[102, 101])
        self.gui.GetClassName.return_value = "Edit"
        self.gui.GetWindowRect.side_effect = lambda h: (80, 200, 230, 227) if h == 101 else (80, 230, 230, 257)
        self.gui.IsWindowEnabled.return_value = self.gui.IsChild.return_value = True
        self.gui.GetWindowLong.side_effect = lambda h, _: 32 if h == 102 else 0
        self.post = self.mock("_post_enter")
        self.calls = []
        self.mask = 9679
        self.length = 0
        self.mock("_send", side_effect=self.send)

    def mock(self, name, **kwargs):
        return self.stack.enter_context(patch.object(kakao_login_guard, name, **kwargs))

    def send(self, h, message, wparam=0, lparam=0):
        con = kakao_login_guard.win32con
        if message == con.EM_GETPASSWORDCHAR:
            return self.mask
        if message == con.WM_GETTEXTLENGTH:
            return self.length
        if message == con.WM_SETTEXT:
            self.calls.append(h)
            self.length = len(lparam)
            return 1
        self.fail("Unexpected request to a login control")

    def tearDown(self):
        self.clip.copy.assert_not_called()
        self.clip.paste.assert_not_called()
        self.keys.hotkey.assert_not_called()
        self.keys.press.assert_not_called()
        self.assertNotIn(101, self.calls)

    def test_unique_masked_input_is_used_even_with_reversed_enumeration(self):
        self.assertEqual(kakao_login_guard._password_field(100), 102)
        kakao_login_guard._submit_password(100, 102, Path("unused"))
        self.password.assert_called_once()
        self.assertEqual([102], self.calls)
        self.post.assert_called_once_with(102)

    def test_only_id_or_two_masked_controls_never_reads_the_password(self):
        for style in (0, 32):
            self.gui.GetWindowLong.side_effect = lambda h, _: style
            with self.assertRaisesRegex(RuntimeError, "unique verified"):
                kakao_login_guard.login_with_stored_password(wait_seconds=0)
        self.password.assert_not_called()
        self.keys.click.assert_not_called()
        self.post.assert_not_called()

    def test_small_hidden_foreign_or_unmasked_edit_is_rejected(self):
        self.gui.GetWindowRect.side_effect = lambda h: (0, 0, 220, 12 if h == 102 else 25)
        self.assertIsNone(kakao_login_guard._password_field(100))
        self.gui.GetWindowRect.side_effect = None
        self.gui.GetWindowRect.return_value = (0, 0, 220, 24)
        self.mask = 0
        self.assertIsNone(kakao_login_guard._password_field(100))
        self.mask = 9679
        kakao_login_guard.win32process.GetWindowThreadProcessId.return_value = (1, 999)
        self.assertIsNone(kakao_login_guard._password_field(100))
        self.assertIsNone(kakao_login_guard._password_field(999))
        self.password.assert_not_called()

    def test_focus_stays_on_id_or_is_lost_before_submission(self):
        self.focus.return_value = False
        self.gui.WindowFromPoint.return_value = 101
        with self.assertRaisesRegex(RuntimeError, "not focused"):
            kakao_login_guard._submit_password(100, 102, Path("unused"))
        self.password.assert_not_called()
        self.keys.click.assert_not_called()
        self.focus.side_effect = [True, True, False]
        with self.assertRaisesRegex(RuntimeError, "focus changed"):
            kakao_login_guard._submit_password(100, 102, Path("unused"))
        self.assertEqual([], self.calls)
        self.post.assert_not_called()

    def test_partial_manual_input_is_not_overwritten(self):
        self.length = 4
        with self.assertRaisesRegex(RuntimeError, "already contains"):
            kakao_login_guard._submit_password(100, 102, Path("unused"))
        self.password.assert_not_called()
        self.post.assert_not_called()

    def test_an_open_login_window_blocks_all_room_actions(self):
        room = self.mock("find_open_room")
        search = self.mock("try_open_room")
        tab = self.mock("ensure_chat_tab")
        with self.assertRaisesRegex(RuntimeError, "login not confirmed"):
            kakao_login_guard.ensure_kakao_ready("test", wait_seconds=0)
        self.assertEqual([102], self.calls)
        self.post.assert_called_once()
        room.assert_not_called()
        search.assert_not_called()
        tab.assert_not_called()

    def test_disappearing_login_window_without_main_is_not_success(self):
        kakao_login_guard.find_login_window.return_value = None
        self.mock("find_main_window", return_value=None)
        search = self.mock("try_open_room")
        with self.assertRaisesRegex(RuntimeError, "login not confirmed"):
            kakao_login_guard.ensure_kakao_ready("test", wait_seconds=0)
        self.password.assert_not_called()
        search.assert_not_called()

    def test_no_launch_or_login_on_locked_desktop(self):
        kakao_login_guard._input_desktop_ready.return_value = False
        with self.assertRaisesRegex(RuntimeError, "locked"):
            kakao_login_guard.ensure_kakao_ready("test", wait_seconds=0)
        kakao_login_guard.launch_kakao_if_needed.assert_not_called()
        self.password.assert_not_called()

    def test_visible_pin_blocks_main_even_if_mainview_is_present(self):
        kakao_login_guard.find_login_window.return_value = None
        self.mock("find_main_window", return_value=100)
        self.mock("_send", return_value=0)
        self.gui.GetClassName.side_effect = lambda h: "EVA_ChildWindow" if h == 101 else "Edit"
        self.gui.GetWindowText.return_value = "MainView"
        self.assertIsNone(kakao_login_guard._ready_main_window())
        kakao_login_guard._visible_child_windows.return_value = [101]
        self.assertEqual(100, kakao_login_guard._ready_main_window())
        self.gui.GetWindowText.return_value = "NotReady"
        self.assertIsNone(kakao_login_guard._ready_main_window())
        self.password.assert_not_called()

    def test_skip_automatic_login_still_requires_unlocked_main(self):
        with self.assertRaisesRegex(RuntimeError, "login not confirmed"):
            kakao_login_guard.ensure_kakao_ready("test", wait_seconds=0, allow_login=False)
        self.password.assert_not_called()

    def test_windows_resume_waits_for_a_stable_main_window(self):
        self.mock("find_login_window", return_value=None)
        self.mock("find_main_window", return_value=101)
        ready = self.mock("_ready_main_window", side_effect=[None, 101, None, 102, 102])
        kakao_login_guard._input_desktop_ready.side_effect = [False, False, True]
        with patch.object(kakao_login_guard.time, "sleep"):
            result = kakao_login_guard.login_with_stored_password(wait_seconds=1)
        self.assertFalse(result["login_attempted"])
        self.assertEqual(ready.call_count, 5)
        self.password.assert_not_called()

    def test_focus_loss_after_entry_prevents_login_submit(self):
        self.focus.side_effect = [True, True, True, False]
        with self.assertRaisesRegex(RuntimeError, "focus changed"):
            kakao_login_guard._submit_password(100, 102, Path("unused"))
        self.assertEqual([102], self.calls)
        self.post.assert_not_called()

    def test_completed_login_requires_main_before_opening_room(self):
        logged_in = False

        def accept(edit):
            nonlocal logged_in
            self.assertEqual(edit, 102)
            logged_in = True

        self.post.side_effect = accept
        kakao_login_guard.find_login_window.side_effect = lambda: None if logged_in else 100
        self.mock("find_main_window", side_effect=lambda: 201 if logged_in else None)
        self.mock("find_open_room", return_value=None)
        open_room = self.mock("try_open_room", return_value={"success": True, "hwnd": 301})
        self.mock("_ready_main_window", side_effect=lambda: 201 if logged_in else None)
        with patch.object(kakao_login_guard.time, "sleep"):
            result = kakao_login_guard.ensure_kakao_ready("test", wait_seconds=0)
        self.assertTrue(result["login"]["login_attempted"])
        self.assertTrue(result["login"]["login_closed"])
        open_room.assert_called_once()
        self.assertEqual([102], self.calls)


class NativeEditTests(unittest.TestCase):
    """Exercise real Win32 controls without showing windows or changing focus."""

    def setUp(self):
        self.g = kakao_login_guard
        self.c = self.g.win32con
        self.root = self.g.win32gui.CreateWindowEx(0, "Static", "", self.c.WS_POPUP, 0, 0, 320, 240, 0, 0, 0, None)
        self.addCleanup(self.g.win32gui.DestroyWindow, self.root)
        self.id_edit = self.create_edit(0)
        self.password_edit = self.create_edit(self.c.ES_PASSWORD)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (
            ("_foreground", True), ("_focus_matches", True), ("_visible_child_windows", [self.id_edit, self.password_edit]),
            ("_kakao_pid", self.g.win32api.GetCurrentProcessId()), ("find_login_window", self.root),
        ):
            self.stack.enter_context(patch.object(self.g, name, return_value=value))
        self.stack.enter_context(patch.object(self.g, "pyautogui", spec=[]))
        self.stack.enter_context(patch.object(self.g, "pyperclip", spec=[]))
        self.post = self.stack.enter_context(patch.object(self.g, "_post_enter"))

    def create_edit(self, style):
        return self.g.win32gui.CreateWindowEx(
            0, "Edit", "", self.c.WS_CHILD | self.c.WS_VISIBLE | style,
            0, 0, 200, 25, self.root, 0, 0, None,
        )

    def test_native_mask_and_targeted_write_leave_plain_id_intact(self):
        self.g._send(self.id_edit, self.c.WM_SETTEXT, 0, "test account")
        self.assertEqual(self.g._password_field(self.root), self.password_edit)
        with patch.object(self.g, "load_password", return_value="dummy-only"):
            self.g._submit_password(self.root, self.password_edit, Path("unused"))
        self.assertEqual("test account", self.g.win32gui.GetWindowText(self.id_edit))
        self.assertEqual(10, self.g._send(self.password_edit, self.c.WM_GETTEXTLENGTH))
        self.post.assert_called_once_with(self.password_edit)

    def test_native_search_filters_masked_control_and_checks_korean_name(self):
        self.g.find_login_window.return_value = None
        with (
            patch.object(self.g, "_chat_list", return_value=self.root),
            patch.object(self.g, "_search_results_visible", return_value=True),
            patch.object(self.g.time, "sleep"),
        ):
            self.assertTrue(self.g._search_chat_room(self.root, "AI 병무청 데일리 모닝톡"))
        self.assertEqual("AI 병무청 데일리 모닝톡", self.g.win32gui.GetWindowText(self.id_edit))
        self.assertEqual(0, self.g._send(self.password_edit, self.c.WM_GETTEXTLENGTH))
        self.post.assert_called_once_with(self.id_edit)


class KakaoLoginGuardTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(kakao_login_guard, "_require_main", return_value=100))
        self.stack.enter_context(patch.object(kakao_login_guard, "_kakao_pid", return_value=123))
        self.stack.enter_context(patch.object(kakao_login_guard, "_window_text", return_value="AI 병무청 데일리 모닝톡"))
        self.stack.enter_context(patch.object(kakao_login_guard, "pyautogui"))
        self.stack.enter_context(patch.object(kakao_login_guard, "load_password", side_effect=AssertionError))

    def test_try_open_room_reuses_an_existing_chat_window(self) -> None:
        controller = Mock()
        controller.find_chat_window.return_value = 12345

        with patch.object(kakao_login_guard, "controller", controller):
            result = kakao_login_guard.try_open_room("AI 병무청 데일리 모닝톡")

        self.assertTrue(result["success"])
        self.assertTrue(result["already_open"])
        self.assertEqual(result["hwnd"], 12345)
        controller.search_and_open_room.assert_not_called()

    def test_try_open_room_searches_when_no_chat_window_is_open(self) -> None:
        controller = Mock()
        controller.find_chat_window.side_effect = [None, 67890]

        with (
            patch.object(kakao_login_guard, "controller", controller),
            patch.object(kakao_login_guard, "ensure_chat_tab", return_value=True),
            patch.object(kakao_login_guard, "_search_chat_room", return_value=True) as search,
        ):
            result = kakao_login_guard.try_open_room("AI 병무청 데일리 모닝톡")

        self.assertEqual(result["hwnd"], 67890)
        self.assertFalse(result["already_open"])
        search.assert_called_once_with(100, "AI 병무청 데일리 모닝톡")
        controller.search_and_open_room.assert_not_called()

    def test_ready_check_can_detect_without_opening_the_room(self) -> None:
        with (
            patch.object(kakao_login_guard, "login_with_stored_password", return_value={"login_needed": False}),
            patch.object(kakao_login_guard, "find_open_room", return_value=None),
            patch.object(kakao_login_guard, "ensure_chat_tab", return_value=True),
            patch.object(kakao_login_guard, "try_open_room") as try_open_room,
        ):
            result = kakao_login_guard.ensure_kakao_ready(
                room="AI 병무청 데일리 모닝톡",
                open_room=False,
            )

        self.assertTrue(result["chat_tab_ready"])
        self.assertFalse(result["room_open_requested"])
        self.assertIsNone(result["room_result"])
        try_open_room.assert_not_called()

    def test_failed_tab_does_not_trigger_a_search_or_blind_paste(self):
        with (
            patch.object(kakao_login_guard, "find_open_room", return_value=None),
            patch.object(kakao_login_guard, "ensure_chat_tab", return_value=False),
            patch.object(kakao_login_guard, "_search_chat_room") as search,
            patch.object(kakao_login_guard.time, "sleep"),
            self.assertRaisesRegex(RuntimeError, "tab not ready"),
        ):
            kakao_login_guard.try_open_room("test", attempts=2)
        search.assert_not_called()
        kakao_login_guard.pyautogui.hotkey.assert_not_called()

    def test_recovery_after_delayed_chat_tab_never_types_on_first_attempt(self):
        with (
            patch.object(kakao_login_guard, "find_open_room", side_effect=[None, None, {"hwnd": 87}]),
            patch.object(kakao_login_guard, "ensure_chat_tab", side_effect=[False, True]),
            patch.object(kakao_login_guard, "_search_chat_room", return_value=True) as search,
            patch.object(kakao_login_guard.time, "sleep"),
        ):
            self.assertEqual(87, kakao_login_guard.try_open_room("test", attempts=2)["hwnd"])
        search.assert_called_once_with(100, "test")

    def test_partial_room_title_is_not_accepted(self):
        with patch.object(kakao_login_guard, "controller") as controller:
            controller.find_chat_window.return_value = 10
            self.assertIsNone(kakao_login_guard.find_open_room("모닝톡"))

    def test_hidden_search_box_does_not_receive_keys(self):
        with (
            patch.object(kakao_login_guard, "_foreground", return_value=True),
            patch.object(kakao_login_guard, "_chat_list", return_value=42),
            patch.object(kakao_login_guard, "find_login_window", return_value=None),
            patch.object(kakao_login_guard, "_search_edit", return_value=None),
            patch.object(kakao_login_guard, "_wait_until", return_value=None),
            patch.object(kakao_login_guard, "_send") as send,
            patch.object(kakao_login_guard, "_post_enter") as enter,
        ):
            self.assertFalse(kakao_login_guard._search_chat_room(100, "test"))
        kakao_login_guard.pyautogui.hotkey.assert_called_once_with("ctrl", "f")
        send.assert_not_called()
        enter.assert_not_called()

    def test_wrong_or_corrupt_search_text_never_gets_enter(self):
        def fake_control(hwnd, msg, wparam=0, lparam=0):
            if msg == kakao_login_guard.win32con.WM_GETTEXT:
                ctypes.cast(lparam, ctypes.POINTER(ctypes.c_wchar * wparam)).contents.value = "???"
            return 1
        with (
            patch.object(kakao_login_guard, "_foreground", return_value=True),
            patch.object(kakao_login_guard, "_chat_list", return_value=42),
            patch.object(kakao_login_guard, "find_login_window", return_value=None),
            patch.object(kakao_login_guard, "_search_edit", return_value=11),
            patch.object(kakao_login_guard, "_search_results_visible", return_value=True),
            patch.object(kakao_login_guard, "_focus_matches", return_value=True),
            patch.object(kakao_login_guard, "_send", side_effect=fake_control),
            patch.object(kakao_login_guard.time, "sleep"),
            patch.object(kakao_login_guard, "_post_enter") as enter,
        ):
            self.assertFalse(kakao_login_guard._search_chat_room(100, "병무청 모닝톡"))
        enter.assert_not_called()

    def test_normal_chat_list_cannot_be_mistaken_for_search_results(self):
        with (
            patch.object(kakao_login_guard, "_chat_list", return_value=42),
            patch.object(kakao_login_guard, "_visible_child_windows", return_value=[10]),
            patch.object(kakao_login_guard, "_window_class", return_value="EVA_VH_ListControl_Dblclk"),
            patch.object(kakao_login_guard, "_window_text", side_effect=["ChatRoomListCtrl_1", "SearchListCtrl_2"]),
        ):
            self.assertFalse(kakao_login_guard._search_results_visible(100))
            self.assertTrue(kakao_login_guard._search_results_visible(100))


class OpenRoomDeliveryTests(unittest.TestCase):
    def test_open_room_fast_path_sends_without_starting_mcp_session(self) -> None:
        args = SimpleNamespace(room="test", verify=False)
        controller = Mock()
        controller.send_message_to_room.return_value = {
            "success": True,
            "message": "sent",
        }

        with (
            patch("kakao_mcp.controller", controller),
            patch.object(post_summary_mcp, "ensure_room_not_blocked") as guard,
            patch.object(post_summary_mcp, "is_kakao_delivery_paused", return_value=False),
            patch("builtins.print"),
        ):
            result = post_summary_mcp.post_chunks_to_open_room(
                args,
                Path("summary.md"),
                ["first", "second"],
            )

        self.assertEqual(result, 0)
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(
            controller.send_message_to_room.call_args_list,
            [
                call("test", "(1/2)\nfirst"),
                call("test", "(2/2)\nsecond"),
            ],
        )

    def test_guard_failure_blocks_image_and_text_before_any_sender(self):
        args = SimpleNamespace(
            room="test", summary=__file__, max_chars=3000, open_attempts=1,
            open_retry_wait=0.0, skip_login_guard=False,
        )
        with (
            patch.object(post_summary_mcp, "is_kakao_delivery_paused", return_value=False),
            patch.object(post_kakao_image_attach, "is_kakao_delivery_paused", return_value=False),
            patch.object(post_summary_mcp, "ensure_kakao_ready", side_effect=RuntimeError("locked")),
            patch.object(post_kakao_image_attach, "ensure_kakao_ready", side_effect=RuntimeError("locked")),
            patch.object(post_summary_mcp, "post_chunks_to_open_room") as sender,
            patch.object(post_kakao_image_attach, "pyautogui") as keys,
            patch.object(post_kakao_image_attach, "controller") as controller,
        ):
            with self.assertRaisesRegex(RuntimeError, "locked"):
                asyncio.run(post_summary_mcp.post_summary(args))
            with self.assertRaisesRegex(RuntimeError, "locked"):
                post_kakao_image_attach.attach_image("test", Path(__file__), None, 0, 1, 0, 0)
        sender.assert_not_called()
        keys.click.assert_not_called()
        controller.search_and_open_room.assert_not_called()

    def test_mcp_message_success_is_distinct_from_transport_failure(self):
        self.assertTrue(post_summary_mcp._sent_by_mcp({"message": "sent"}))
        for failure in ({}, {"raw": "error"}, {"error": "timeout"}, {"message": "failed", "success": False}):
            self.assertFalse(post_summary_mcp._sent_by_mcp(failure))


if __name__ == "__main__":
    unittest.main()
