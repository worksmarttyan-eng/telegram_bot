"""Windows queue worker for VKAccountsManager.

The default execution mode imports the queued file, copies only the newly
added accounts, and transfers the verified TXT result back to Railway for
delivery. Optional task execution remains available with --run-task.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import logging
import os
import re
import socket
import sys
import time
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pyautogui
import pyperclip
import requests
from PIL import ImageChops, ImageGrab
from pywinauto import Desktop

from red_rows_probe import detect_red_rows

WINDOW_TITLE_RE = r"VKAccountsManager.*"
KYIV = ZoneInfo("Europe/Kyiv")


class AppUnavailable(RuntimeError):
    pass


class WaitingBinding(RuntimeError):
    pass


class ResultVerificationError(RuntimeError):
    pass


class QueueClient:
    def __init__(self, url: str, key: str, agent_id: str):
        key = key.strip().strip('"').strip("'")
        self.base = url.rstrip("/") + "/rest/v1"
        self.agent_id = agent_id
        self.headers = {
            "apikey": key,
            "Content-Type": "application/json",
        }
        # New Supabase sb_secret keys are API keys, not JWTs. Sending one as
        # Authorization: Bearer causes the API gateway to return 403.
        if not key.startswith("sb_"):
            self.headers["Authorization"] = f"Bearer {key}"

    def settings(self):
        response = requests.get(f"{self.base}/automation_settings?select=*&limit=1", headers=self.headers, timeout=30)
        response.raise_for_status()
        return (response.json() or [{}])[0]

    def next_order(self):
        params = {
            "select": "*",
            "processing_status": "in.(paid,waiting_schedule,waiting_time,waiting_mapping,waiting_program,waiting_app,waiting_binding)",
            "order": "created_at.asc",
            "limit": "1",
        }
        response = requests.get(f"{self.base}/automation_orders", params=params, headers=self.headers, timeout=30)
        response.raise_for_status()
        return (response.json() or [None])[0]

    def order(self, order_id: str):
        response = requests.get(
            f"{self.base}/automation_orders",
            params={"select": "*", "id": f"eq.{order_id}", "limit": "1"},
            headers=self.headers,
            timeout=30,
        )
        response.raise_for_status()
        return (response.json() or [None])[0]

    def claim(self, order_id: str, attempts: int = 0) -> bool:
        response = requests.patch(
            f"{self.base}/automation_orders",
            params={
                "id": f"eq.{order_id}",
                "processing_status": "in.(paid,waiting_schedule,waiting_time,waiting_mapping,waiting_program,waiting_app,waiting_binding)",
            },
            headers={**self.headers, "Prefer": "return=representation"},
            json={
                "processing_status": "processing",
                "started_at": datetime.now().astimezone().isoformat(),
                "agent_id": self.agent_id,
                "attempts": attempts + 1,
                "admin_notified_at": None,
            },
            timeout=30,
        )
        response.raise_for_status()
        return bool(response.json())

    def binding(self, employee_id: int, ad_method: str):
        params = {"select": "*", "employee_id": f"eq.{employee_id}", "ad_method": f"eq.{ad_method}", "active": "eq.true", "limit": "1"}
        response = requests.get(f"{self.base}/automation_task_bindings", params=params, headers=self.headers, timeout=30)
        response.raise_for_status()
        return (response.json() or [None])[0]

    def update(self, order_id: str, values: dict):
        response = requests.patch(
            f"{self.base}/automation_orders",
            params={"id": f"eq.{order_id}"},
            headers={**self.headers, "Prefer": "return=minimal"},
            json=values,
            timeout=30,
        )
        response.raise_for_status()

    def heartbeat(self, status: str, app_status: str, schedule_allowed: bool, current_order_id=None, error=None):
        payload = {
            "agent_id": self.agent_id,
            "hostname": socket.gethostname(),
            "status": status,
            "app_status": app_status,
            "schedule_allowed": schedule_allowed,
            "current_order_id": current_order_id,
            "last_error": error,
            "last_seen_at": datetime.now().astimezone().isoformat(),
            "updated_at": datetime.now().astimezone().isoformat(),
        }
        try:
            response = requests.post(
                f"{self.base}/automation_agents",
                headers={**self.headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                json=payload,
                timeout=30,
            )
            response.raise_for_status()
        except Exception as exc:
            # Heartbeat must never stop order processing when an older schema
            # is still deployed. The next heartbeat retries automatically.
            logging.warning("Не удалось отправить heartbeat Windows-агента: %s", exc)

    def recover_stale_orders(self):
        cutoff = (datetime.now().astimezone() - timedelta(minutes=30)).isoformat()
        response = requests.get(
            f"{self.base}/automation_orders",
            params={
                "select": "id",
                "processing_status": "eq.processing",
                "delivery_status": "eq.not_sent",
                "started_at": f"lt.{cutoff}",
            },
            headers=self.headers,
            timeout=30,
        )
        response.raise_for_status()
        for row in response.json() or []:
            self.update(row["id"], {
                "processing_status": "needs_review",
                "error_message": "Worker был перезапущен после незавершённой операции; результат требует проверки",
            })
            logging.warning("Старый заказ %s переведён в needs_review", row["id"])


def in_schedule(settings: dict) -> bool:
    if not settings.get("enabled", True):
        return False
    now = datetime.now(KYIV).time()
    start = dt_time.fromisoformat(str(settings.get("processing_start", "15:00:00")))
    end = dt_time.fromisoformat(str(settings.get("processing_end", "23:59:59")))
    return start <= now <= end


def main_window():
    windows = Desktop(backend="uia").windows(title_re=WINDOW_TITLE_RE)
    if not windows:
        raise AppUnavailable("Окно VKAccountsManager не найдено")
    window = windows[0]
    if window.is_minimized():
        window.restore()
    window.set_focus()
    return window


def application_available() -> bool:
    try:
        return bool(Desktop(backend="uia").windows(title_re=WINDOW_TITLE_RE))
    except Exception:
        return False


def select_task(window, task_name: str):
    def normalize(value: str) -> str:
        # VKAccountsManager may expose Cyrillic and Latin look-alike letters
        # differently through UIA (for example М and M in "Марина M3 1").
        # Normalize only the common look-alikes so the configured task remains
        # unambiguous while still matching the visible tab.
        value = (value or "").strip().casefold()
        value = value.translate(str.maketrans({
            "м": "m", "і": "i", "ї": "i", "ё": "е",
        }))
        return re.sub(r"\s+", " ", value)

    target = normalize(task_name)

    # Direct lookup avoids traversing the whole account grid, which can take
    # 10–15 seconds on a large task.
    try:
        tab = window.child_window(title=task_name, control_type="TabItem")
        if tab.exists(timeout=2):
            tab.click_input()
            time.sleep(0.3)
            return
    except Exception:
        pass

    # Compatibility fallback for older builds that expose task tabs as
    # MenuItem, Button, Hyperlink, or Custom. Compare normalized labels because
    # UIA can change the alphabet used for look-alike characters.
    candidate_types = ("MenuItem", "Button", "Hyperlink", "Custom")
    for control_type in candidate_types:
        try:
            controls = window.descendants(control_type=control_type)
        except Exception:
            continue
        for control in controls:
            try:
                if normalize(control.window_text()) != target:
                    continue
                control.click_input()
                time.sleep(0.5)
                return
            except Exception:
                continue

    raise RuntimeError(f"Вкладка задачи не найдена: {task_name}")


def import_file(window, path: Path, manual_file: bool = False):
    rows = account_list(window)
    def row_count(control):
        counts = [
            len(control.descendants(control_type=control_type))
            for control_type in ("ListItem", "DataItem", "TreeItem")
        ]
        try:
            counts.append(len(control.children()))
        except Exception:
            pass
        try:
            counts.append(sum(1 for item in control.descendants() if item.window_text().strip()))
        except Exception:
            pass
        return max(counts, default=0)

    table_rect = rows.rectangle()
    table_before = ImageGrab.grab(
        bbox=(table_rect.left, table_rect.top, table_rect.right, table_rect.bottom)
    )
    before_count = row_count(rows)

    # Clear any selection left by the previous order. Right-clicking the
    # center of the list can hit an old selected row and later copy it.
    blank_x = max(table_rect.left + 8, table_rect.right - 12)
    blank_y = max(table_rect.top + 8, table_rect.bottom - 12)
    pyautogui.click(blank_x, blank_y)
    time.sleep(0.2)
    # Shift+F10 opens VK Manager's context menu without selecting the old row
    # under the mouse pointer.
    pyautogui.hotkey("shift", "f10")
    time.sleep(0.25)
    # Stable VKAccountsManager path: Add accounts -> VKTalker file.
    # Do not click a visible row in the native dialog: depending on the
    # current folder that can open a directory instead of selecting the file.
    pyautogui.press("home")
    pyautogui.press("right")
    pyautogui.press("down", presses=2, interval=0.1)
    pyautogui.press("enter")
    # Dialog discovery below is event-driven; this small settle time avoids
    # adding a fixed multi-second delay to every import.
    time.sleep(0.35)
    try:
        app_pid = window.element_info.process_id
    except Exception:
        app_pid = None

    expected_dialog_name = path.name.casefold()

    def candidate_process_id(candidate):
        try:
            return candidate.element_info.process_id
        except Exception:
            return None

    def is_app_dialog(candidate) -> bool:
        """Accept VK's dialog even when Windows hosts it under another PID."""
        title = ""
        try:
            title = candidate.window_text().casefold()
        except Exception:
            pass
        # Common dialogs can be hosted by Explorer or a shell process rather
        # than by VKAccountsManager. The expected source filename is a safer
        # identity signal than requiring the application PID.
        if expected_dialog_name and expected_dialog_name in title:
            return True
        if app_pid and candidate_process_id(candidate) == app_pid:
            return True
        return False

    def all_file_dialogs():
        found = []
        for backend in ("uia", "win32"):
            try:
                found.extend(
                    (backend, item)
                    for item in Desktop(backend=backend).windows(
                        title_re=r".*(Выберите файл|Choose File|Select File).*"
                    )
                )
            except Exception:
                continue
        return found

    def dialog_score(entry):
        _backend, candidate = entry
        score = 0
        if is_app_dialog(candidate):
            score += 10
        try:
            if candidate.is_active():
                score += 5
        except Exception:
            pass
        try:
            if candidate.descendants(control_type="Edit"):
                score += 3
        except Exception:
            pass
        return score

    dialog = None
    dialog_backend = None
    dialog_candidates = []
    # The submenu can take several seconds to create the native dialog on a
    # busy Windows desktop. Keep polling long enough to cover that delay.
    for _ in range(60):
        all_candidates = all_file_dialogs()
        preferred_candidates = [
            entry for entry in all_candidates if is_app_dialog(entry[1])
        ]
        dialog_candidates = preferred_candidates or all_candidates
        # Prefer the UIA wrapper first. This is the wrapper used by the known
        # working 531fb55 sequence; the Win32 wrapper can expose the same
        # dialog but fail to activate its Open button.
        for backend, candidate in sorted(
            dialog_candidates, key=dialog_score, reverse=True
        ):
            try:
                if candidate.descendants(control_type="Edit"):
                    dialog_backend, dialog = backend, candidate
                    break
            except Exception:
                continue
        if dialog is None and dialog_candidates:
            dialog_backend, dialog = dialog_candidates[-1]
        if dialog is not None:
            break
        time.sleep(0.25)
    if dialog is None:
        raise RuntimeError("Диалог выбора файла не найден")
    dialog.set_focus()

    def click_open_button() -> bool:
        """Click the native dialog's Open button through either backend."""
        live_candidates = []
        all_candidates = all_file_dialogs()
        preferred_candidates = [
            entry for entry in all_candidates if is_app_dialog(entry[1])
        ]
        live_candidates = preferred_candidates or all_candidates
        candidates = live_candidates or dialog_candidates
        seen = set()
        for _backend, candidate in [*candidates, (dialog_backend, dialog)]:
            if candidate is None or id(candidate) in seen:
                continue
            seen.add(id(candidate))
            try:
                buttons = candidate.descendants(control_type="Button")
            except Exception:
                continue
            for button in buttons:
                try:
                    label = button.window_text().strip().casefold()
                    if label in {"открыть", "open"}:
                        button.click_input()
                        return True
                except Exception:
                    continue
        return False

    if manual_file:
        logging.info("Импорт: выберите %s вручную и нажмите «Открыть»", path.name)
        manual_deadline = time.time() + 300
        while time.time() < manual_deadline:
            open_dialogs = [
                item for item in Desktop(backend="uia").windows()
                if item.window_text() == dialog.window_text() and is_app_dialog(item)
            ]
            if not open_dialogs:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Диалог выбора файла не закрыт после ручного выбора")
    else:
        # The queue file is stored under automation_inbox\<order-id>, while
        # the native dialog can open in any previously used folder. Always
        # set the complete absolute path in the filename control. Do not type
        # the path key-by-key: on a Russian keyboard layout, ':' and '\\' can
        # be translated into unrelated characters and Windows then reports
        # "Недопустимое имя файла".
        target = str(path.resolve())

        def matches_target(value) -> bool:
            if value is None:
                return False
            value = str(value).strip().strip('"')
            return os.path.normcase(value) == os.path.normcase(target)

        def set_edit_text_exact(wrapper) -> bool:
            try:
                wrapper.set_edit_text(target)
            except Exception:
                return False
            for getter_name in ("window_text", "get_value"):
                try:
                    value = getattr(wrapper, getter_name)()
                except Exception:
                    continue
                if matches_target(value):
                    return True
            # If UIA cannot read the value back, let the native HWND fallback
            # handle it instead of assuming that the field changed.
            return False

        def set_native_edit_text(dialog_handle: int) -> bool:
            """Set a native file-dialog Edit control without keyboard input."""
            if sys.platform != "win32" or not dialog_handle:
                return False
            try:
                user32 = ctypes.windll.user32
                edit_handles = []
                rect_type = ctypes.c_long * 4
                enum_proc_type = ctypes.WINFUNCTYPE(
                    ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p
                )

                @enum_proc_type
                def enum_child(hwnd, _lparam):
                    name = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, name, len(name))
                    if name.value.casefold() in {
                        "edit",
                        "richedit20w",
                        "richedit50w",
                    }:
                        rect = rect_type()
                        user32.GetWindowRect(hwnd, ctypes.byref(rect))
                        edit_handles.append((hwnd, rect[3]))
                    return True

                user32.EnumChildWindows(dialog_handle, enum_child, 0)
                # In the standard Windows picker the filename box is the
                # lowest Edit control; the other Edit is usually the search
                # box at the top of the dialog.
                edit_handles.sort(key=lambda item: item[1], reverse=True)
                for hwnd, _bottom in edit_handles[:1]:
                    result = user32.SendMessageW(
                        hwnd, 0x000C, 0, ctypes.c_wchar_p(target)
                    )  # WM_SETTEXT
                    length = user32.GetWindowTextLengthW(hwnd)
                    value = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, value, length + 1)
                    if result or matches_target(value.value):
                        return True
            except Exception:
                logging.debug("Не удалось заполнить native Edit через Win32", exc_info=True)
            return False

        edit_wrappers = []
        for _backend, candidate in dialog_candidates:
            try:
                edit_wrappers.extend(candidate.descendants(control_type="Edit"))
            except Exception:
                continue
        # Prefer the bottom-most field, which is the filename field, but try
        # every exposed Edit because some dialog builds return a different
        # ordering of child controls.
        try:
            edit_wrappers.sort(key=lambda edit: edit.rectangle().bottom, reverse=True)
        except Exception:
            pass
        path_set = False
        # Prefer the native HWND route. It writes the exact Unicode path and
        # does not depend on the current keyboard layout or clipboard state.
        for _backend, candidate in dialog_candidates:
            try:
                handle = int(candidate.handle)
            except Exception:
                continue
            if set_native_edit_text(handle):
                path_set = True
                break
        if not path_set:
            for filename_edit in edit_wrappers:
                if set_edit_text_exact(filename_edit):
                    path_set = True
                    break
        if not path_set:
            raise RuntimeError("Не удалось точно заполнить поле имени файла")
        time.sleep(0.15)
        logging.info("Импорт: полный путь файла установлен: %s", path)
        if not click_open_button():
            pyautogui.press("enter")
        # The dialog may be recreated after the filename is entered. Poll
        # until it closes instead of sleeping a fixed two seconds.
        remaining = []
        close_deadline = time.time() + 6
        while time.time() < close_deadline:
            remaining = []
            for backend in ("uia", "win32"):
                try:
                    remaining.extend(
                        Desktop(backend=backend).windows(
                            title_re=r".*(Выберите файл|Choose File|Select File).*"
                        )
                    )
                except Exception:
                    continue
            remaining = [item for item in remaining if is_app_dialog(item)]
            if not remaining:
                break
            if not click_open_button():
                remaining[-1].set_focus()
                pyautogui.press("enter")
            time.sleep(0.25)
        if remaining:
            raise RuntimeError(f"Файл не был открыт в VKAccountsManager: {path.name}")
    deadline = time.time() + 12
    while time.time() < deadline:
        after_count = row_count(account_list(window))
        if after_count > before_count:
            logging.info("Импорт подтверждён: строк в таблице стало больше (%s -> %s)", before_count, after_count)
            return
        # UIA often reports no rows for this third-party grid. Scroll to the
        # end and use a screenshot comparison as a second, independent signal.
        current_rows = account_list(window)
        current_rows.click_input()
        pyautogui.press("end")
        time.sleep(0.2)
        table_after = ImageGrab.grab(
            bbox=(table_rect.left, table_rect.top, table_rect.right, table_rect.bottom)
        )
        diff = ImageChops.difference(table_before, table_after).convert("L")
        changed = sum(1 for pixel in diff.resize((96, 64)).getdata() if pixel >= 18)
        if changed >= 120:
            logging.info("Импорт подтверждён по изменению таблицы (%s пикселей)", changed)
            return
        time.sleep(0.25)
    raise ResultVerificationError(
        "Файл принят диалогом, но новые аккаунты не появились в таблице VKAccountsManager"
    )


def find_menu_item(title: str):
    for backend in ("uia", "win32"):
        try:
            for popup in Desktop(backend=backend).windows(class_name="#32768"):
                for item in popup.descendants():
                    if item.window_text().strip() == title:
                        return item
        except Exception:
            continue
    return None


def find_menu_item_contains(words):
    for backend in ("uia", "win32"):
        try:
            for popup in Desktop(backend=backend).windows(class_name="#32768"):
                for item in popup.descendants():
                    label = item.window_text().strip().lower()
                    if any(word in label for word in words):
                        return item
        except Exception:
            continue
    return None


def find_menu_item_candidates(*candidates):
    normalized = [candidate.strip().lower() for candidate in candidates]
    # Prefer the exact VK Talker file importer.
    for backend in ("uia", "win32"):
        try:
            for popup in Desktop(backend=backend).windows(class_name="#32768"):
                for item in popup.descendants():
                    label = item.window_text().strip().lower()
                    if any(candidate == label for candidate in normalized):
                        return item
        except Exception:
            continue
    # Some versions append a shortcut or ellipsis to the label.
    for backend in ("uia", "win32"):
        try:
            for popup in Desktop(backend=backend).windows():
                for item in popup.descendants(control_type="MenuItem"):
                    label = item.window_text().strip().lower()
                    if "файл" in label and ("толкер" in label or "talker" in label):
                        return item
        except Exception:
            continue
    return None


def account_list(window):
    try:
        table = window.child_window(control_type="List", found_index=0)
        if table.exists(timeout=2):
            return table
    except Exception:
        pass
    lists = window.descendants(control_type="List")
    if not lists:
        raise RuntimeError("Список аккаунтов VKAccountsManager не найден")
    return lists[0]


def blue_selected_row_point(window):
    """Return a point inside the first visibly blue selected table row."""
    rows = account_list(window)
    rect = rows.rectangle()
    image = pyautogui.screenshot()
    width = max(1, rect.right - rect.left)
    step_x = max(2, width // 250)
    bands = []
    active_start = None
    for y in range(rect.top, rect.bottom):
        blue = 0
        for x in range(rect.left + 3, rect.right - 3, step_x):
            r, g, b = image.getpixel((x, y))[:3]
            if b - r >= 22 and g - r >= 8 and b - g >= 12:
                blue += 1
        is_blue_row = blue >= max(8, int(width / step_x * 0.25))
        if is_blue_row and active_start is None:
            active_start = y
        elif not is_blue_row and active_start is not None:
            if y - active_start >= 8:
                bands.append((active_start, y - 1))
            active_start = None
    if active_start is not None and rect.bottom - active_start >= 8:
        bands.append((active_start, rect.bottom - 1))
    if not bands:
        return None
    top, bottom = bands[0]
    return (rect.left + max(12, width // 2), (top + bottom) // 2)


def context_action(window, list_control, title: str):
    preserve_selection = title in {
        "Скопировать аккаунты в буфер обмена",
        "Запустить задание с данного аккаунта",
    }
    if preserve_selection:
        point = blue_selected_row_point(window)
        selected = []
        try:
            selected = [item for item in list_control.descendants() if item.is_selected()]
        except Exception:
            pass
        if point is None and not selected:
            raise RuntimeError("Не найдены синие выделенные аккаунты")
        # Right-clicking the grid can clear its blue multi-selection in some
        # VK Manager builds. Shift+F10 opens the same context menu for the
        # focused list without changing which rows are selected.
        try:
            if selected:
                selected[0].set_focus()
            else:
                list_control.set_focus()
        except Exception:
            list_control.set_focus()
        pyautogui.hotkey("shift", "f10")
    else:
        list_control.click_input()
        list_control.right_click_input()
    time.sleep(0.3)
    if title == "Скопировать аккаунты в буфер обмена":
        # The custom popup is not exposed consistently to UIA. Its visible
        # order is stable and this item is the fifth entry.
        pyautogui.press("home")
        pyautogui.press("down", presses=4, interval=0.1)
        pyautogui.press("enter")
        time.sleep(0.4)
        return
    if title == "Запустить задание с данного аккаунта":
        # This custom menu is not exposed consistently to UIA. Its stable
        # order is: Запустить, Запустить только, Запустить задание с данного
        # аккаунта.
        pyautogui.press("home")
        pyautogui.press("down", presses=2, interval=0.1)
        pyautogui.press("enter")
        time.sleep(0.4)
        return
    for popup in Desktop(backend="uia").windows(class_name="#32768"):
        for item in popup.descendants(control_type="MenuItem"):
            if item.window_text().strip() == title:
                item.click_input()
                time.sleep(0.4)
                return
    raise RuntimeError(f"Пункт контекстного меню не найден: {title}")


def source_record_count(path: Path) -> int:
    try:
        return sum(1 for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip())
    except OSError:
        return 1


def select_last_rows(window, count: int):
    if count < 1:
        raise RuntimeError("В исходном файле не найдены строки аккаунтов")
    rows = account_list(window)
    rows.click_input()
    pyautogui.press("end")
    if count > 1:
        pyautogui.keyDown("shift")
        pyautogui.press("up", presses=count - 1, interval=0.05)
        pyautogui.keyUp("shift")


def select_imported_rows(window, count: int):
    """Keep VK Manager's blue selection of newly imported rows when present."""
    if blue_selected_row_point(window) is not None:
        logging.info("Использую синее выделение импортированных аккаунтов")
        return
    # Fallback only after import_file has confirmed that rows were added.
    # This selects the appended rows and never runs before that confirmation.
    select_last_rows(window, count)


def run_task_and_copy_result(window, selected_count: int, max_wait_seconds: int = 900) -> str:
    rows = account_list(window)
    select_imported_rows(window, selected_count)
    context_action(window, rows, "Запустить задание с данного аккаунта")
    deadline = time.time() + max_wait_seconds
    while time.time() < deadline:
        time.sleep(5)
        texts = " ".join(
            control.window_text().strip()
            for control in window.descendants()
            if control.window_text().strip()
        )
        if "Работа окончена" in texts or "Задание завершено" in texts:
            break
    else:
        raise RuntimeError("VKAccountsManager не сообщил о завершении задания")
    select_imported_rows(window, selected_count)
    return copy_result(window, selected_count)


def copy_imported_accounts(window, selected_count: int) -> str:
    """Copy only the accounts appended by the current order."""
    select_imported_rows(window, selected_count)
    result = copy_result(window, selected_count)
    result_count = sum(1 for line in result.splitlines() if line.strip())
    if result_count < selected_count:
        raise ResultVerificationError(
            f"Скопировано аккаунтов меньше ожидаемого: {result_count} из {selected_count}"
        )
    return result


def red_row_groups_in_task(window):
    """Return red row bands detected only inside the current task table."""
    window.set_focus()
    time.sleep(0.25)
    rows = account_list(window)
    rect = rows.rectangle()
    screenshot = ImageGrab.grab(
        bbox=(rect.left, rect.top, rect.right, rect.bottom)
    )
    groups = detect_red_rows(
        screenshot,
        max(80, int(screenshot.width * 0.12)),
    )
    return rect, groups


def probe_red_rows(window) -> int:
    """Diagnose red rows without selecting, deleting, importing, or copying."""
    rect, groups = red_row_groups_in_task(window)
    logging.info(
        "Пробная проверка красных строк: найдено %s; область таблицы %sx%s",
        len(groups),
        rect.right - rect.left,
        rect.bottom - rect.top,
    )
    for index, (start, end) in enumerate(groups, 1):
        logging.info("Красная строка %s: y=%s..%s внутри таблицы", index, start, end)
    logging.info("Пробный режим завершён: никаких изменений в VKAccountsManager не выполнено")
    return len(groups)


def delete_red_rows(window, max_passes: int = 30) -> int:
    """Delete only visibly red rows from the currently selected task.

    The screenshot is restricted to the account list, not the whole manager
    window. This prevents red controls or rows from another UI area from
    being interpreted as accounts belonging to the current task.
    """
    window.set_focus()
    deleted_total = 0
    for _ in range(max_passes):
        rect, groups = red_row_groups_in_task(window)
        if not groups:
            if deleted_total == 0:
                logging.info("В текущем задании красных строк не найдено")
            else:
                logging.info("Всего удалено красных строк: %s", deleted_total)
            return deleted_total

        # Click in the first visible column of the account list, not in the
        # manager window coordinate space outside the current task table.
        click_x = rect.left + min(40, max(8, rect.right - rect.left - 8))
        points = [
            (click_x, rect.top + (start + end) // 2)
            for start, end in groups
        ]
        pyautogui.click(*points[0])
        time.sleep(0.15)
        pyautogui.keyDown("ctrl")
        try:
            for point in points[1:]:
                pyautogui.click(*point)
                time.sleep(0.08)
        finally:
            pyautogui.keyUp("ctrl")

        # Delete the selected red rows as one group. The confirmation dialog
        # is accepted only after the rows were selected from the current list.
        pyautogui.rightClick(*points[-1])
        time.sleep(0.3)
        pyautogui.press("delete")
        time.sleep(0.5)
        pyautogui.press("enter")
        time.sleep(0.8)
        deleted_total += len(points)

    raise RuntimeError(
        f"Не удалось завершить удаление красных строк в текущем задании: "
        f"удалено {deleted_total}, превышено число проходов"
    )


def copy_result(window, expected_count: int | None = None) -> str:
    rows = account_list(window)
    # Never use Ctrl+A: it would replace the intended selection with the
    # entire table. context_action opens the menu without changing the
    # existing blue multi-selection.
    sentinel = f"__VK_AUTOMATION_CLIPBOARD_SENTINEL__{time.time_ns()}"
    for attempt in range(2):
        pyperclip.copy(sentinel)
        context_action(window, rows, "Скопировать аккаунты в буфер обмена")
        deadline = time.time() + 6
        result = ""
        while time.time() < deadline:
            result = pyperclip.paste()
            if result.strip() and result != sentinel:
                break
            time.sleep(0.1)

        lines = [line for line in result.splitlines() if line.strip()]
        lower_result = result.casefold()
        invalid_clipboard_markers = (
            "py -3.13",
            "automation_worker.py",
            "invoke-webrequest",
            "powershell",
            "ps c:\\",
        )
        valid = result != sentinel and bool(lines) and not any(
            marker in lower_result for marker in invalid_clipboard_markers
        )
        if expected_count is not None:
            valid = valid and len(lines) >= expected_count
        if valid:
            logging.info("Копирование подтверждено: строк в буфере %s", len(lines))
            return result
        if attempt == 0:
            logging.warning(
                "Буфер не содержит корректный результат VK Manager; повторяю копирование"
            )
            time.sleep(0.25)
    raise ResultVerificationError(
        "VKAccountsManager не подтвердил копирование аккаунтов: в буфере остались другие данные"
    )


def download_sources(order: dict, inbox: Path, shop_api_key: str):
    target = inbox / str(order["id"])
    target.mkdir(parents=True, exist_ok=True)
    paths = []
    for item in order.get("source_files") or []:
        filename = Path(item.get("filename", "source.txt")).name
        path = target / filename
        content = item.get("content_base64")
        if content:
            try:
                path.write_bytes(base64.b64decode(content, validate=True))
            except (ValueError, TypeError) as exc:
                raise RuntimeError(f"Некорректное содержимое исходного файла {filename}") from exc
        else:
            if not shop_api_key:
                raise RuntimeError("SHOP_API_KEY не задан: невозможно скачать исходный файл заказа")
            headers = {"Authorization": f"Bearer {shop_api_key}"}
            response = requests.get(item["url"], headers=headers, timeout=120)
            response.raise_for_status()
            path.write_bytes(response.content)
        paths.append(path)
    if not paths:
        raise RuntimeError("У заказа нет исходных файлов")
    return paths


def process_one(
    client: QueueClient,
    order: dict,
    inbox: Path,
    run_task: bool,
    shop_api_key: str,
    local_files=None,
    manual_file: bool = False,
    red_mode: str = "confirm",
):
    order_id = order["id"]
    employee_id = int(order["employee_id"])
    client.update(order_id, {
        "processing_status": "processing",
        "started_at": datetime.now().astimezone().isoformat(),
        "agent_id": client.agent_id,
    })
    try:
        binding = client.binding(employee_id, order["ad_method"])
        if not binding:
            raise WaitingBinding(f"Не найдена активная задача для {employee_id}/{order['ad_method']}")
        paths = [Path(path) for path in local_files] if local_files else download_sources(order, inbox, shop_api_key)
        for path in paths:
            if not path.is_file():
                raise RuntimeError(f"Локальный файл не найден: {path}")
        window = main_window()
        select_task(window, binding["task_name"])
        # Remove only red rows from this employee's selected task before the
        # new order is imported. The tested detector is limited to this task's
        # account table; working and blue-selected rows are not touched.
        delete_red_rows(window)
        for path in paths:
            import_file(window, path, manual_file=manual_file)
        selected_count = sum(source_record_count(path) for path in paths)
        if run_task:
            result_text = run_task_and_copy_result(window, selected_count)
        else:
            result_text = copy_imported_accounts(window, selected_count)
        result_path = inbox / str(order_id) / f"processed_{order_id}.txt"
        result_path.write_text(result_text, encoding="utf-8")
        cleanup_error = None
        if red_mode == "automatic":
            try:
                delete_red_rows(window)
            except Exception as exc:
                cleanup_error = str(exc)
                logging.exception("Ошибка удаления красных строк в заказе %s", order_id)
        client.update(order_id, {
            "processing_status": "waiting_delivery",
            "delivery_status": "not_sent",
            "task_binding_id": binding["id"],
            "result_files": [{"filename": result_path.name, "path": str(result_path), "records": selected_count}],
            "result_filename": result_path.name,
            "result_content_base64": base64.b64encode(result_path.read_bytes()).decode("ascii"),
            "error_message": cleanup_error,
        })
        logging.info("Результат заказа %s передан Railway для доставки", order_id)
        return True
    except WaitingBinding as exc:
        logging.warning("Заказ %s ожидает привязку: %s", order_id, exc)
        client.update(order_id, {"processing_status": "waiting_binding", "error_message": str(exc)[:1000]})
        return False
    except AppUnavailable as exc:
        logging.warning("Заказ %s ожидает VKAccountsManager: %s", order_id, exc)
        client.update(order_id, {"processing_status": "waiting_app", "error_message": str(exc)[:1000]})
        return False
    except ResultVerificationError as exc:
        logging.exception("Результат заказа %s невозможно подтвердить", order_id)
        client.update(order_id, {"processing_status": "needs_review", "error_message": str(exc)[:1000]})
        return False
    except Exception as exc:
        logging.exception("Ошибка заказа %s", order_id)
        client.update(order_id, {"processing_status": "error", "error_message": str(exc)[:1000]})
        return False


def collect_result(client: QueueClient, order: dict, inbox: Path):
    order_id = order["id"]
    employee_id = int(order["employee_id"])
    try:
        binding = client.binding(employee_id, order["ad_method"])
        if not binding:
            raise RuntimeError(f"Не найдена активная задача для {employee_id}/{order['ad_method']}")
        window = main_window()
        # Do not switch task tabs here: that click can clear the user's blue
        # selection. The operator has already selected the result rows.
        expected_count = int(order.get("quantity") or 0) or None
        result_text = copy_result(window, expected_count)
        result_path = inbox / str(order_id) / f"processed_{order_id}.txt"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(result_text, encoding="utf-8")
        client.update(order_id, {
            "processing_status": "waiting_delivery",
            "delivery_status": "not_sent",
            "task_binding_id": binding["id"],
            "result_files": [{"filename": result_path.name, "path": str(result_path)}],
            "result_filename": result_path.name,
            "result_content_base64": base64.b64encode(result_path.read_bytes()).decode("ascii"),
            "error_message": None,
        })
        logging.info("Результат заказа %s передан Railway для доставки", order_id)
    except Exception as exc:
        logging.exception("Ошибка выдачи результата %s", order_id)
        client.update(order_id, {"processing_status": "error", "error_message": str(exc)[:1000]})


def acquire_single_instance():
    """Prevent two Windows workers from manipulating one VK Manager window."""
    if os.name != "nt":
        return None
    import ctypes

    name = "Global\\VKAccountsManagerAutomationWorker"
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
    if not handle:
        raise RuntimeError("Не удалось создать блокировку единственного Windows-агента")
    if ctypes.windll.kernel32.GetLastError() == 183:
        ctypes.windll.kernel32.CloseHandle(handle)
        raise RuntimeError("Windows-агент уже запущен в другом окне")
    return handle


def main():
    parser = argparse.ArgumentParser(description="Очередь файлов для VKAccountsManager")
    parser.add_argument("--once", action="store_true", help="обработать одно задание и завершиться")
    parser.add_argument("--run-task", action="store_true", help="после импорта запустить задачу и отправить результат")
    parser.add_argument("--manual-file", action="store_true", help="после открытия диалога выбрать файл вручную")
    parser.add_argument("--force-order", help="принудительно обработать конкретную заявку")
    parser.add_argument(
        "--probe-red-rows",
        action="store_true",
        help="выбрать задание и только проверить красные строки, без удаления и импорта",
    )
    parser.add_argument(
        "--delete-red-rows-test",
        action="store_true",
        help="тестово удалить красные строки после ручного подтверждения, без импорта",
    )
    parser.add_argument(
        "--confirm-red-delete",
        action="store_true",
        help="подтвердить тестовое удаление параметром, без ввода в консоли",
    )
    parser.add_argument("--collect-order", help="скопировать готовый результат и отправить его сотруднику")
    parser.add_argument("--file", action="append", dest="local_files", help="локальный файл для --force-order; можно указать несколько")
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--inbox", type=Path, default=Path("automation_inbox"))
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    _mutex = acquire_single_instance()
    url = os.environ["SUPABASE_URL"]
    key = os.getenv("SUPABASE_WORKER_KEY") or os.getenv("SUPABASE_SERVICE_KEY")
    if not key:
        raise RuntimeError("Не задан SUPABASE_WORKER_KEY или SUPABASE_SERVICE_KEY")
    agent_id = os.getenv("WINDOWS_AGENT_ID") or socket.gethostname()
    client = QueueClient(url, key, agent_id)
    if not args.force_order and not args.collect_order:
        client.recover_stale_orders()
    shop_api_key = os.getenv("SHOP_API_KEY", "").strip().strip('"').strip("'")
    if args.force_order:
        order = client.order(args.force_order)
        if not order:
            raise RuntimeError(f"Заявка не найдена: {args.force_order}")
        if args.probe_red_rows:
            binding = client.binding(int(order["employee_id"]), order["ad_method"])
            if not binding:
                raise RuntimeError(
                    f"Не найдена активная привязка для {order['employee_id']}/{order['ad_method']}"
                )
            window = main_window()
            select_task(window, binding["task_name"])
            probe_red_rows(window)
            return
        if args.delete_red_rows_test:
            binding = client.binding(int(order["employee_id"]), order["ad_method"])
            if not binding:
                raise RuntimeError(
                    f"Не найдена активная привязка для {order['employee_id']}/{order['ad_method']}"
                )
            window = main_window()
            select_task(window, binding["task_name"])
            _, groups = red_row_groups_in_task(window)
            logging.info("Перед тестовым удалением найдено красных строк: %s", len(groups))
            if not groups:
                logging.info("Красных строк нет; удаление не требуется")
                return
            if not args.confirm_red_delete:
                answer = input("Введите DELETE для удаления найденных красных строк (иначе отмена): ").strip()
                if answer != "DELETE":
                    logging.info("Тестовое удаление отменено; изменения не выполнены")
                    return
            deleted = delete_red_rows(window)
            logging.info("Тестовое удаление завершено: удалено красных строк: %s", deleted)
            return
        if not args.local_files and not order.get("source_files"):
            raise RuntimeError("Для --force-order укажите --file или сохранённый исходный файл в заказе")
        settings = client.settings()
        success = process_one(
            client, order, args.inbox, args.run_task, shop_api_key,
            args.local_files, args.manual_file, settings.get("red_item_deletion_mode", "confirm")
        )
        if not success:
            raise SystemExit(1)
        return
    if args.collect_order:
        order = client.order(args.collect_order)
        if not order:
            raise RuntimeError(f"Заявка не найдена: {args.collect_order}")
        collect_result(client, order, args.inbox)
        return
    while True:
        settings = client.settings()
        allowed = in_schedule(settings)
        app_status = "available" if application_available() else "unavailable"
        client.heartbeat("online", app_status, allowed)
        if not settings.get("enabled", True):
            logging.info("Автоматизация отключена в настройках")
        elif not allowed:
            logging.info("Вне окна обработки; заявки сохраняются и будут обработаны после 15:00 по Europe/Kyiv")
        else:
            order = client.next_order()
            if order:
                binding = client.binding(int(order["employee_id"]), order["ad_method"])
                if not binding:
                    client.update(order["id"], {"processing_status": "waiting_binding", "error_message": "Не найдена активная привязка задания"})
                    logging.warning("Заказ %s ожидает привязку задания", order["id"])
                elif app_status != "available":
                    client.update(order["id"], {"processing_status": "waiting_app", "error_message": "VKAccountsManager недоступен"})
                    logging.warning("Заказ %s ожидает запуска VKAccountsManager", order["id"])
                elif client.claim(order["id"], int(order.get("attempts") or 0)):
                    client.heartbeat("busy", "available", allowed, order["id"])
                    process_one(
                        client, order, args.inbox, args.run_task, shop_api_key,
                        manual_file=args.manual_file, red_mode=settings.get("red_item_deletion_mode", "confirm")
                    )
                    client.heartbeat("online", "available", allowed)
                else:
                    logging.info("Заявка уже обрабатывается другим агентом: %s", order["id"])
            else:
                logging.info("Ожидание новых заявок")
        if args.once:
            if not allowed:
                print("Заявки сохраняются. Обработка начнётся после 15:00 по Europe/Kyiv.")
            return
        time.sleep(max(5, args.poll_seconds))


if __name__ == "__main__":
    main()
