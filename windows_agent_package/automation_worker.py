"""Windows queue worker for VKAccountsManager.

The first execution mode imports a queued file into the configured task and
stops for review. Automatic task start is opt-in with --run-task because it
changes state in VKAccountsManager.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import datetime, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import pyautogui
import pyperclip
import requests
from pywinauto import Desktop

WINDOW_TITLE_RE = r"VKAccountsManager.*"
KYIV = ZoneInfo("Europe/Kyiv")


class QueueClient:
    def __init__(self, url: str, key: str):
        key = key.strip().strip('"').strip("'")
        self.base = url.rstrip("/") + "/rest/v1"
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
            "processing_status": "eq.waiting_schedule",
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

    def claim(self, order_id: str) -> bool:
        response = requests.patch(
            f"{self.base}/automation_orders",
            params={"id": f"eq.{order_id}", "processing_status": "eq.waiting_schedule"},
            headers={**self.headers, "Prefer": "return=representation"},
            json={"processing_status": "processing", "started_at": datetime.now().astimezone().isoformat()},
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
        raise RuntimeError("Окно VKAccountsManager не найдено")
    window = windows[0]
    if window.is_minimized():
        window.restore()
    window.set_focus()
    return window


def select_task(window, task_name: str):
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
    # MenuItem.
    matches = [c for c in window.descendants(control_type="MenuItem") if c.window_text().strip() == task_name]
    if not matches:
        raise RuntimeError(f"Вкладка задачи не найдена: {task_name}")
    matches[0].click_input()
    time.sleep(1)


def import_file(window, path: Path, manual_file: bool = False):
    started = time.monotonic()
    logging.info("Импорт: начинаю выбор файла %s", path.name)
    rows = account_list(window)
    rows.click_input()
    rows.right_click_input()
    time.sleep(0.5)
    # This is the stable menu path confirmed for VKAccountsManager:
    # Добавить аккаунты -> Из файла для VKTalker-VKAccountsManager.
    pyautogui.press("home")
    pyautogui.press("right")
    pyautogui.press("down", presses=2, interval=0.1)
    pyautogui.press("enter")
    time.sleep(0.8)
    logging.info("Импорт: меню выбора файла открыто (%.1f с)", time.monotonic() - started)

    # Do not use the last non-VK window: a Windows Explorer context menu can
    # appear there and receive the next click. Bind to the actual native file
    # dialog title instead.
    dialog = None
    deadline = time.time() + 5
    while time.time() < deadline and dialog is None:
        for backend in ("uia", "win32"):
            try:
                candidates = Desktop(backend=backend).windows()
                for candidate in candidates:
                    title = candidate.window_text().strip()
                    class_name = getattr(candidate.element_info, "class_name", "")
                    if (
                        "Выберите файл" in title
                        or "Choose File" in title
                        or class_name == "#32770"
                    ) and "VKAccountsManager" not in title:
                        dialog = candidate
                        break
                if dialog is not None:
                    break
            except Exception:
                continue
        if dialog is None:
            time.sleep(0.25)
    if dialog is None:
        raise RuntimeError("Диалог выбора файла не найден")
    dialog.set_focus()
    if manual_file:
        logging.info("Импорт: выберите %s вручную и нажмите «Открыть»", path.name)
        deadline = time.time() + 120
        while time.time() < deadline:
            still_open = False
            for backend in ("uia", "win32"):
                try:
                    if Desktop(backend=backend).windows(title_re=r".*(Выберите файл|Choose File).*"):
                        still_open = True
                        break
                except Exception:
                    continue
            if not still_open:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Ожидание ручного выбора файла истекло")
        time.sleep(1)
        logging.info("Импорт: ручной выбор файла завершён (%.1f с)", time.monotonic() - started)
        return
    edits = dialog.descendants(class_name="Edit")
    if not edits:
        edits = dialog.descendants(control_type="Edit")
    if not edits:
        raise RuntimeError("Поле имени файла в диалоге не найдено")

    # The bottom-most Edit is the native File name field; the other Edit is
    # normally the Search box. Use the Windows control API directly so the
    # remote keyboard layout and clipboard cannot corrupt the path.
    filename_edit = max(edits, key=lambda edit: edit.rectangle().bottom)
    filename_edit.set_edit_text(str(path))
    try:
        actual = filename_edit.window_text().strip()
    except Exception:
        actual = ""
    if actual and actual != str(path):
        raise RuntimeError(f"Поле имени файла заполнено неверно: {actual}")

    open_button = None
    for button in dialog.descendants():
        if button.window_text().strip().lower() in {"открыть", "open"}:
            open_button = button
            break
    if open_button is None:
        raise RuntimeError("Кнопка «Открыть» в диалоге не найдена")
    open_button.click_input()
    time.sleep(1)
    logging.info("Импорт: файл передан VKAccountsManager (%.1f с)", time.monotonic() - started)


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


def context_action(window, list_control, title: str):
    list_control.click_input()
    list_control.right_click_input()
    time.sleep(0.5)
    if title == "Скопировать аккаунты в буфер обмена":
        # The custom popup is not exposed consistently to UIA. Its visible
        # order is stable and this item is the fifth entry.
        pyautogui.press("home")
        pyautogui.press("down", presses=4, interval=0.1)
        pyautogui.press("enter")
        time.sleep(0.8)
        return
    if title == "Запустить задание с данного аккаунта":
        # This custom menu is not exposed consistently to UIA. Its stable
        # order is: Запустить, Запустить только, Запустить задание с данного
        # аккаунта.
        pyautogui.press("home")
        pyautogui.press("down", presses=2, interval=0.1)
        pyautogui.press("enter")
        time.sleep(0.8)
        return
    for popup in Desktop(backend="uia").windows(class_name="#32768"):
        for item in popup.descendants(control_type="MenuItem"):
            if item.window_text().strip() == title:
                item.click_input()
                time.sleep(0.8)
                return
    raise RuntimeError(f"Пункт контекстного меню не найден: {title}")


def run_task_and_copy_result(window, max_wait_seconds: int = 900) -> str:
    rows = account_list(window)
    rows.click_input()
    pyautogui.hotkey("ctrl", "a")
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
    return copy_result(window)


def copy_result(window) -> str:
    rows = account_list(window)
    # Preserve the selection made by VKAccountsManager.  Ctrl+A here would
    # replace it with every account in the table.  Right-click a selected row
    # directly; Windows keeps the multi-selection for the context action.
    selected = []
    try:
        selected = [item for item in rows.descendants() if item.is_selected()]
    except Exception:
        pass
    target = selected[0] if selected else rows
    target.right_click_input()
    time.sleep(0.5)
    pyautogui.press("home")
    pyautogui.press("down", presses=4, interval=0.1)
    pyautogui.press("enter")
    time.sleep(0.8)
    result = pyperclip.paste()
    if not result.strip():
        raise RuntimeError("VKAccountsManager скопировал пустой результат")
    return result


def download_sources(order: dict, inbox: Path):
    target = inbox / str(order["id"])
    target.mkdir(parents=True, exist_ok=True)
    paths = []
    for item in order.get("source_files") or []:
        filename = Path(item.get("filename", "source.txt")).name
        response = requests.get(item["url"], timeout=120)
        response.raise_for_status()
        path = target / filename
        path.write_bytes(response.content)
        paths.append(path)
    if not paths:
        raise RuntimeError("У заказа нет исходных файлов")
    return paths


def notify(token: str, chat_id: int, text: str):
    if not token or not chat_id:
        return
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=30).raise_for_status()


def notify_owner(token: str, text: str):
    owner_value = os.getenv("TELEGRAM_OWNER_ID") or os.getenv("OWNER_ID")
    if not owner_value:
        logging.warning("OWNER_ID не задан; уведомление владельцу не отправлено")
        return
    notify(token, int(owner_value), text)


def send_document(token: str, chat_id: int, path: Path):
    with path.open("rb") as stream:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": chat_id},
            files={"document": (path.name, stream, "text/plain")},
            timeout=120,
        )
    response.raise_for_status()


def process_one(client: QueueClient, order: dict, inbox: Path, run_task: bool, telegram_token: str, local_files=None, manual_file: bool = False):
    order_id = order["id"]
    employee_id = int(order["employee_id"])
    client.update(order_id, {"processing_status": "processing", "started_at": datetime.now().astimezone().isoformat()})
    try:
        binding = client.binding(employee_id, order["ad_method"])
        if not binding:
            raise RuntimeError(f"Не найдена активная задача для {employee_id}/{order['ad_method']}")
        paths = [Path(path) for path in local_files] if local_files else download_sources(order, inbox)
        for path in paths:
            if not path.is_file():
                raise RuntimeError(f"Локальный файл не найден: {path}")
        window = main_window()
        select_task(window, binding["task_name"])
        for path in paths:
            import_file(window, path, manual_file=manual_file)
        if not run_task:
            client.update(order_id, {
                "processing_status": "needs_review",
                "task_binding_id": binding["id"],
                "error_message": "Файл импортирован; запуск отключён без --run-task.",
            })
            notify(telegram_token, employee_id, "Файл загружен в VKAccountsManager и ожидает запуска тестовой обработки.")
            return
        result_text = run_task_and_copy_result(window)
        result_path = inbox / str(order_id) / f"processed_{order_id}.txt"
        result_path.write_text(result_text, encoding="utf-8")
        send_document(telegram_token, employee_id, result_path)
        client.update(order_id, {
            "processing_status": "completed",
            "delivery_status": "sent",
            "task_binding_id": binding["id"],
            "result_files": [{"filename": result_path.name, "path": str(result_path)}],
            "completed_at": datetime.now().astimezone().isoformat(),
            "delivered_at": datetime.now().astimezone().isoformat(),
            "error_message": None,
        })
        notify(telegram_token, employee_id, "Обработанный файл из VKAccountsManager отправлен в Telegram.")
        notify_owner(
            telegram_token,
            f"Обработанный файл отправлен сотруднику. Заказ: {order_id}; сотрудник: {employee_id}.",
        )
    except Exception as exc:
        logging.exception("Ошибка заказа %s", order_id)
        client.update(order_id, {"processing_status": "error", "error_message": str(exc)[:1000]})
        notify(telegram_token, employee_id, f"Не удалось обработать файл в VKAccountsManager: {exc}")


def collect_result(client: QueueClient, order: dict, inbox: Path, telegram_token: str):
    order_id = order["id"]
    employee_id = int(order["employee_id"])
    try:
        binding = client.binding(employee_id, order["ad_method"])
        if not binding:
            raise RuntimeError(f"Не найдена активная задача для {employee_id}/{order['ad_method']}")
        window = main_window()
        select_task(window, binding["task_name"])
        result_text = copy_result(window)
        result_path = inbox / str(order_id) / f"processed_{order_id}.txt"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(result_text, encoding="utf-8")
        send_document(telegram_token, employee_id, result_path)
        client.update(order_id, {
            "processing_status": "completed",
            "delivery_status": "sent",
            "task_binding_id": binding["id"],
            "result_files": [{"filename": result_path.name, "path": str(result_path)}],
            "completed_at": datetime.now().astimezone().isoformat(),
            "delivered_at": datetime.now().astimezone().isoformat(),
            "error_message": None,
        })
        notify(telegram_token, employee_id, "Обработанный файл из VKAccountsManager отправлен в Telegram.")
        notify_owner(
            telegram_token,
            f"Обработанный файл отправлен сотруднику. Заказ: {order_id}; сотрудник: {employee_id}.",
        )
    except Exception as exc:
        logging.exception("Ошибка выдачи результата %s", order_id)
        client.update(order_id, {"processing_status": "error", "error_message": str(exc)[:1000]})


def main():
    parser = argparse.ArgumentParser(description="Очередь файлов для VKAccountsManager")
    parser.add_argument("--once", action="store_true", help="обработать одно задание и завершиться")
    parser.add_argument("--run-task", action="store_true", help="зарезервировано для подтверждённого автозапуска")
    parser.add_argument("--manual-file", action="store_true", help="после открытия диалога выбрать файл вручную")
    parser.add_argument("--force-order", help="принудительно обработать конкретную заявку")
    parser.add_argument("--collect-order", help="скопировать готовый результат и отправить его сотруднику")
    parser.add_argument("--file", action="append", dest="local_files", help="локальный файл для --force-order; можно указать несколько")
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--inbox", type=Path, default=Path("automation_inbox"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_KEY"]
    client = QueueClient(url, key)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if args.force_order:
        order = client.order(args.force_order)
        if not order:
            raise RuntimeError(f"Заявка не найдена: {args.force_order}")
        if not args.local_files:
            raise RuntimeError("Для --force-order укажите хотя бы один --file")
        process_one(client, order, args.inbox, args.run_task, token, args.local_files, args.manual_file)
        return
    if args.collect_order:
        order = client.order(args.collect_order)
        if not order:
            raise RuntimeError(f"Заявка не найдена: {args.collect_order}")
        collect_result(client, order, args.inbox, token)
        return
    while True:
        settings = client.settings()
        if not settings.get("enabled", True):
            logging.info("Автоматизация отключена в настройках")
        elif not in_schedule(settings):
            logging.info("Вне окна обработки; заявки сохраняются и будут обработаны после 15:00 по Europe/Kyiv")
        else:
            order = client.next_order()
            if order:
                if client.claim(order["id"]):
                    process_one(client, order, args.inbox, args.run_task, token, manual_file=args.manual_file)
                else:
                    logging.info("Заявка уже обрабатывается другим агентом: %s", order["id"])
            else:
                logging.info("Ожидание новых заявок")
        if args.once:
            if not in_schedule(settings):
                print("Заявки сохраняются. Обработка начнётся после 15:00 по Europe/Kyiv.")
            return
        time.sleep(max(5, args.poll_seconds))


if __name__ == "__main__":
    main()
