"""Safe diagnostic worker for VKAccountsManager.

The first stage only attaches to the already running application and reports
what Windows UI Automation can see. It never uploads files, starts jobs, or
deletes rows unless a later explicit execution mode is implemented.
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
from pathlib import Path

try:
    from pywinauto import Desktop
except ImportError:  # pragma: no cover - exercised on Windows installation
    Desktop = None


WINDOW_TITLE = "VKAccountsManager v.4.3.1.6"
SECRET_PATTERNS = (
    re.compile(r"^\d+:[^:]+$"),
    re.compile(r"socks(?:4|5)?://?", re.I),
    re.compile(r"socks5:", re.I),
    re.compile(r"vk1\.", re.I),
)


def safe_text(value: str) -> str:
    if any(pattern.search(value) for pattern in SECRET_PATTERNS):
        return "[скрыто: чувствительные данные]"
    return value


def inspect_window() -> int:
    if Desktop is None:
        print("Не установлен pywinauto. Выполните: pip install -r windows_agent_requirements.txt")
        return 2

    found_any = False
    for backend in ("uia", "win32"):
        try:
            windows = Desktop(backend=backend).windows(title_re=r"VKAccountsManager.*")
        except Exception as exc:
            logging.debug("Backend %s недоступен: %s", backend, exc)
            continue
        if not windows:
            continue
        found_any = True
        window = windows[0]
        print(f"Найдено окно ({backend}): {window.window_text() or WINDOW_TITLE}")
        print(f"Доступные элементы интерфейса ({backend}):")
        for control in window.descendants():
            try:
                name = safe_text(control.window_text().strip())
                control_type = getattr(control.element_info, "control_type", "")
                if name or control_type in {"TabItem", "Button", "DataItem", "MenuItem"}:
                    print(f"- {control_type}: {name or '[без текста]'}")
            except Exception as exc:  # UI can change while the app refreshes
                logging.debug("Не удалось прочитать элемент: %s", exc)
    if found_any:
        return 0
    print("Окно VKAccountsManager не найдено. Откройте программу и повторите запуск.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Безопасная диагностика VKAccountsManager")
    parser.add_argument("--test-file", type=Path, help="Проверить наличие тестового TXT-файла")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.test_file:
        if not args.test_file.is_file():
            print(f"Тестовый файл не найден: {args.test_file}")
            return 1
        print(f"Тестовый файл найден: {args.test_file} ({args.test_file.stat().st_size} байт)")
    return inspect_window()


if __name__ == "__main__":
    sys.exit(main())


