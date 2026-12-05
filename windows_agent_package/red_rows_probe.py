"""Safe red-row detector for VKAccountsManager."""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from PIL import ImageGrab
from pywinauto import Desktop

TITLE = "VKAccountsManager v.4.3.1.6"


def find_main_window():
    windows = Desktop(backend="uia").windows(title=TITLE)
    if not windows:
        raise RuntimeError(f"Не найдено окно: {TITLE}")
    return windows[0]


def detect_red_rows(image, min_pixels: int | None = None):
    rows = []
    for y in range(image.height):
        pixels = list(image.crop((0, y, image.width, y + 1)).getdata())
        # Require red background coverage across the row, not merely red text.
        sample = pixels[::4]
        red_ratio = sum(1 for r, g, b, *_ in sample
                        if r >= 170 and r > g * 1.35 and r > b * 1.35) / max(1, len(sample))
        if red_ratio >= 0.45:
            rows.append(y)
    groups = []
    for y in rows:
        if not groups or y > groups[-1][-1] + 1:
            groups.append([y])
        else:
            groups[-1].append(y)
    # Ignore thin separators/borders; a real table row is materially taller.
    return [(group[0], group[-1]) for group in groups if len(group) >= 8]


def main() -> int:
    parser = argparse.ArgumentParser(description="Безопасный поиск красных строк")
    parser.add_argument("--screenshot", type=Path, default=Path("red_rows_probe.png"))
    args = parser.parse_args()
    window = find_main_window()
    if window.is_minimized():
        window.restore()
    window.set_focus()
    time.sleep(0.8)
    rect = window.rectangle()
    screenshot = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom))
    screenshot.save(args.screenshot)
    groups = detect_red_rows(screenshot, max(80, int(screenshot.width * 0.12)))
    print(f"Снимок сохранён: {args.screenshot}")
    print(f"Красных строк найдено: {len(groups)}")
    for index, (start, end) in enumerate(groups, 1):
        print(f"{index}. координаты внутри окна: y={start}..{end}")
    print("Режим диагностики: никаких действий в программе не выполнено.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
