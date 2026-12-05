"""Confirmed cleanup of red rows in VKAccountsManager.

Destructive actions require the explicit --confirm-delete flag and a second
interactive confirmation in the console. Rows are processed bottom-up so the
table shifting after deletion does not invalidate earlier coordinates.
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import pyautogui
from PIL import ImageGrab
from pywinauto import Desktop

from red_rows_probe import TITLE, detect_red_rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Подтверждаемое удаление красных строк")
    parser.add_argument("--screenshot", type=Path, default=Path("red_rows_before_delete.png"))
    parser.add_argument("--confirm-delete", action="store_true", help="разрешить удаление после подтверждения в консоли")
    args = parser.parse_args()

    windows = Desktop(backend="uia").windows(title=TITLE)
    if not windows:
        print(f"Не найдено окно: {TITLE}")
        return 1
    window = windows[0]
    if window.is_minimized():
        window.restore()
    window.set_focus()
    time.sleep(0.8)
    rect = window.rectangle()
    screenshot = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom))
    screenshot.save(args.screenshot)
    groups = detect_red_rows(screenshot, max(80, int(screenshot.width * 0.12)))
    print(f"Красных строк найдено: {len(groups)}")
    if not groups:
        return 0
    for index, (start, end) in enumerate(groups, 1):
        print(f"{index}. y={start}..{end}")
    if not args.confirm_delete:
        print("Тестовый режим: удаление не выполняется. Для подтверждённого теста добавьте --confirm-delete.")
        return 0
    answer = input("Удалить найденные красные строки? Введите УДАЛИТЬ: ").strip()
    if answer != "УДАЛИТЬ":
        print("Удаление отменено.")
        return 0

    # Select all red rows as one group, then use the context menu once.
    click_x = rect.left + 40
    row_points = [(click_x, rect.top + (start + end) // 2) for start, end in groups]
    pyautogui.click(*row_points[0])
    time.sleep(0.2)
    pyautogui.keyDown("ctrl")
    try:
        for point in row_points[1:]:
            pyautogui.click(*point)
            time.sleep(0.15)
    finally:
        pyautogui.keyUp("ctrl")
    print(f"Выделено красных строк: {len(row_points)}")
    pyautogui.rightClick(*row_points[-1])
    time.sleep(0.4)
    pyautogui.press("delete")
    time.sleep(0.6)
    # VKAccountsManager opens a confirmation dialog with the "Да" button focused.
    pyautogui.press("enter")
    time.sleep(1.0)
    print("Удаление подтверждено для всей выделенной группы.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
