import asyncio
import base64
import logging
import os
import uuid
import json
from typing import Optional
from datetime import datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo

import aiosqlite
import aiohttp
from aiogram.exceptions import TelegramBadRequest
import requests
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup
from dotenv import load_dotenv
from supabase import create_client
from quota import PURCHASE_WEEK_TIMEZONE, WEEKLY_PURCHASE_LIMIT, current_week_start

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
OWNER_AUTOMATION_TASK_NAME = os.getenv("OWNER_AUTOMATION_TASK_NAME", "Тест Софт").strip() or "Тест Софт"
DB_PATH = os.getenv("DATABASE_PATH", "bot.sqlite3")
SHOP_API_URL = os.getenv("SHOP_API_URL", "http://46.224.165.101/api/shop/v1")
SHOP_API_KEY = os.getenv("SHOP_API_KEY", "")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
SUPABASE_SERVER_KEY = os.getenv("SUPABASE_SERVICE_KEY") or SUPABASE_KEY
AUTOMATION_TEST_EMPLOYEE_ID = int(os.getenv("AUTOMATION_TEST_EMPLOYEE_ID", "8689272146"))
AUTOMATION_TEST_ACCOUNT_LINE = os.getenv(
    "AUTOMATION_TEST_ACCOUNT_LINE",
    "100000000001:TEST_PASSWORD_01:Mozilla/5.0_(Windows_NT_10.0;_Win64;_x64):test_profile_01",
).strip()
if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("Не заданы SUPABASE_URL и SUPABASE_KEY")
cloud_db = create_client(SUPABASE_URL, SUPABASE_KEY)

if not TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

router = Router()

class PurchaseForm(StatesGroup):
    position = State()
    amount = State()
    quantity = State()
    format = State()
    subscription_wallet = State()

def menu(is_owner=False):
    rows = [[KeyboardButton(text="Добавить покупку"), KeyboardButton(text="Оплата подписки")]]
    if is_owner:
        rows.append([KeyboardButton(text="Общая статистика расходов")])
        rows.append([KeyboardButton(text="Автоматизация")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

@router.message(F.text == "Оплата подписки")
async def subscription_start(message: Message, state: FSMContext):
    await ensure_employee(message)
    await state.clear()
    await state.set_state(PurchaseForm.subscription_wallet)
    await message.answer("Введите BSC-кошелёк для оплаты подписки. Сумма фиксированная: 35 USDT.")

@router.message(PurchaseForm.subscription_wallet)
async def subscription_wallet(message: Message, state: FSMContext):
    wallet = message.text.strip()
    if not (wallet.startswith("0x") and len(wallet) == 42):
        await message.answer("Введите корректный BSC-кошелёк: адрес должен начинаться с 0x и содержать 42 символа.")
        return
    position = {"kind": "subscription", "title": "Подписка на софт", "wallet": wallet, "price": 35, "network": "BSC", "currency": "USDT"}
    buyer = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    try:
        request_id = create_purchase_request(message.from_user.id, message.from_user.full_name, buyer, position, 1, "subscription")
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Подтвердить заявку", callback_data=f"purchase_approve:{request_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"purchase_reject:{request_id}"),
        ]])
        await message.bot.send_message(OWNER_ID, f"Заявка на оплату подписки\nСотрудник: {message.from_user.full_name}\nСеть: BSC\nКошелёк: {wallet}\nСумма: 35 USDT\n\nПосле подтверждения переведите сумму вручную и нажмите «Оплата отправлена».", reply_markup=buttons)
        await message.answer("Заявка отправлена владельцу. Перевод будет выполнен вручную после подтверждения.")
    except Exception:
        await message.answer("Не удалось отправить заявку владельцу. Попробуйте позже.")
    await state.clear()

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS employees (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT NOT NULL,
            joined_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            amount REAL NOT NULL,
            comment TEXT,
            status TEXT NOT NULL DEFAULT 'manual_test',
            created_at TEXT NOT NULL,
            FOREIGN KEY(employee_id) REFERENCES employees(telegram_id)
        );
        """)
        await db.commit()

async def ensure_employee(message: Message):
    u = message.from_user
    existing = cloud_db.table("employees").select("telegram_id").eq("telegram_id", u.id).execute().data
    if not existing:
        cloud_db.table("employees").insert({"telegram_id": u.id, "username": u.username, "full_name": u.full_name, "joined_at": datetime.now().isoformat()}).execute()

def reserve_purchase_limit(employee_id: int, quantity: int):
    result = cloud_db.rpc("reserve_purchase_limit", {
        "p_employee_id": employee_id,
        "p_quantity": quantity,
        "p_week_start": current_week_start(),
        "p_limit": WEEKLY_PURCHASE_LIMIT,
    }).execute()
    return (result.data or {})

def release_purchase_limit(reservation_id: str):
    cloud_db.rpc("release_purchase_limit", {"p_reservation_id": reservation_id}).execute()

def complete_purchase(reservation_id: str, employee_id: int, title: str, amount: float, comment: str, status: str = "completed"):
    result = cloud_db.rpc("complete_purchase", {
        "p_reservation_id": reservation_id,
        "p_employee_id": employee_id,
        "p_title": title,
        "p_amount": amount,
        "p_comment": comment,
        "p_status": status,
        "p_created_at": datetime.now(timezone.utc).isoformat(),
    }).execute()
    return result.data

def create_purchase_request(employee_id: int, employee_name: str, buyer: str, position: dict, quantity: int, fmt: str):
    request_id = str(uuid.uuid4())
    result = cloud_db.rpc("create_purchase_request", {
        "p_request_id": request_id, "p_employee_id": employee_id, "p_employee_name": employee_name,
        "p_buyer": buyer, "p_position": position, "p_quantity": quantity, "p_format": fmt,
    }).execute()
    if not (result.data or {}).get("success"):
        raise RuntimeError("purchase request was not created")
    return request_id

def claim_purchase_request(request_id: str):
    result = cloud_db.rpc("claim_purchase_request", {"p_request_id": request_id, "p_owner_id": OWNER_ID}).execute()
    return result.data or {}

def reject_purchase_request(request_id: str):
    result = cloud_db.rpc("reject_purchase_request", {"p_request_id": request_id, "p_owner_id": OWNER_ID}).execute()
    return result.data or {}

def find_automation_order_by_request(purchase_request_id: str):
    """Find a queue row after an uncertain RPC response without creating a duplicate."""
    if not SUPABASE_SERVER_KEY:
        return None
    rows = server_rest_request(
        "GET",
        "automation_orders",
        params={
            "select": "*",
            "purchase_request_id": f"eq.{purchase_request_id}",
            "limit": "1",
        },
    ) or []
    return rows[0] if rows else None


def enqueue_automation_order(purchase_request_id: str, employee_id: int, ad_method: str, quantity: int, source_files: list[dict]):
    if ad_method not in {"1.0", "2.0"}:
        return None
    try:
        existing = find_automation_order_by_request(purchase_request_id)
    except Exception:
        # The RPC remains the primary path when the recovery lookup is unavailable.
        logging.exception("Не удалось проверить существующую заявку %s", purchase_request_id)
        existing = None
    if existing:
        return existing

    try:
        result = cloud_db.rpc("enqueue_automation_order", {
            "p_purchase_request_id": purchase_request_id,
            "p_employee_id": employee_id,
            "p_ad_method": ad_method,
            "p_quantity": quantity,
            "p_source_files": source_files,
        }).execute()
    except Exception:
        # The RPC may have committed the row before its response was lost.
        try:
            existing = find_automation_order_by_request(purchase_request_id)
        except Exception:
            existing = None
        if existing:
            logging.warning("Заявка %s уже создана несмотря на ошибку ответа RPC", purchase_request_id)
            return existing
        raise

    data = result.data or {}
    if not data.get("success"):
        raise RuntimeError(data.get("message", "automation order was not created"))
    return data.get("order")


def create_automation_test_order(ad_method: str):
    """Create one owner-only MQ19 test job without creating a purchase."""
    if ad_method not in {"1.0", "2.0"}:
        raise ValueError("Для теста доступен метод 1.0 или 2.0")
    if not AUTOMATION_TEST_ACCOUNT_LINE:
        raise RuntimeError("AUTOMATION_TEST_ACCOUNT_LINE пустой")
    filename = f"Worker_Test_MQ19_{ad_method.replace('.', '_')}_1pcs.txt"
    content = (AUTOMATION_TEST_ACCOUNT_LINE + "\n").encode("utf-8")
    source_files = [{
        "filename": filename,
        "content_base64": base64.b64encode(content).decode("ascii"),
        "test_mode": True,
    }]
    external_order_id = f"TEST-MQ19-{uuid.uuid4().hex[:12]}"
    result = cloud_db.rpc("create_automation_test_order", {
        "p_owner_id": OWNER_ID,
        "p_employee_id": AUTOMATION_TEST_EMPLOYEE_ID,
        "p_ad_method": ad_method,
        "p_external_order_id": external_order_id,
        "p_source_files": source_files,
    }).execute()
    data = result.data or {}
    if not data.get("success"):
        raise RuntimeError(data.get("message", "Тестовый заказ не добавлен в очередь"))
    return data["order"]


def ensure_owner_automation_bindings():
    """Keep the owner's VK Manager task binding ready for both ad methods."""
    if not OWNER_ID or not SUPABASE_SERVER_KEY:
        logging.warning("Привязка владельца пропущена: нет OWNER_ID или SUPABASE_SERVICE_KEY")
        return

    now = datetime.now(timezone.utc).isoformat()
    binding_values = {
        "employee_id": OWNER_ID,
        "task_name": OWNER_AUTOMATION_TASK_NAME,
        "task_key": OWNER_AUTOMATION_TASK_NAME,
        "active": True,
        "updated_at": now,
    }
    for ad_method in ("1.0", "2.0"):
        rows = server_rest_request(
            "GET",
            "automation_task_bindings",
            params={
                "select": "id,task_name,task_key,active",
                "employee_id": f"eq.{OWNER_ID}",
                "ad_method": f"eq.{ad_method}",
                "limit": "100",
            },
        )
        current = rows if isinstance(rows, list) else []
        if current:
            for row in current:
                already_correct = (
                    row.get("task_name") == OWNER_AUTOMATION_TASK_NAME
                    and row.get("task_key") in {None, "", OWNER_AUTOMATION_TASK_NAME}
                    and row.get("active") is True
                )
                if already_correct:
                    logging.info(
                        "Привязка владельца уже актуальна: %s / %s -> %s",
                        OWNER_ID,
                        ad_method,
                        OWNER_AUTOMATION_TASK_NAME,
                    )
                    continue
                if row.get("id"):
                    server_rest_request(
                        "PATCH",
                        "automation_task_bindings",
                        params={"id": f"eq.{row['id']}"},
                        payload=binding_values,
                    )
        else:
            server_rest_request(
                "POST",
                "automation_task_bindings",
                payload={**binding_values, "ad_method": ad_method, "created_at": now},
                extra_headers={"Prefer": "return=representation"},
            )
        logging.info(
            "Привязка владельца готова: %s / %s -> %s",
            OWNER_ID,
            ad_method,
            OWNER_AUTOMATION_TASK_NAME,
        )


def automation_snapshot():
    result = cloud_db.rpc("automation_admin_snapshot", {"p_owner_id": OWNER_ID}).execute()
    data = result.data or {}
    if not data.get("success"):
        raise RuntimeError(data.get("message", "Не удалось получить состояние автоматизации"))

    # Some older versions of automation_admin_snapshot do not include
    # red_item_deletion_mode. Read it directly so the owner sees the real
    # worker setting in the Telegram status screen.
    settings = data.get("settings") or {}
    red_mode = settings.get("red_item_deletion_mode")
    if red_mode not in {"automatic", "confirm"}:
        try:
            rows = server_rest_request(
                "GET",
                "automation_settings",
                params={
                    "select": "red_item_deletion_mode",
                    "id": "eq.true",
                    "limit": "1",
                },
            )
            if rows and isinstance(rows[0], dict):
                red_mode = rows[0].get("red_item_deletion_mode")
        except Exception:
            logging.warning("Не удалось получить режим удаления красных строк", exc_info=True)
    settings["red_item_deletion_mode"] = red_mode
    data["settings"] = settings
    return data


def server_rest_request(
    method: str,
    table: str,
    params: dict | None = None,
    payload: dict | None = None,
    extra_headers: dict | None = None,
):
    """Use the correct header shape for legacy JWT and new sb_* keys."""
    if not SUPABASE_SERVER_KEY:
        raise RuntimeError("SUPABASE_SERVICE_KEY не задан")
    headers = {
        "apikey": SUPABASE_SERVER_KEY,
        "Content-Type": "application/json",
    }
    if not SUPABASE_SERVER_KEY.startswith("sb_"):
        headers["Authorization"] = f"Bearer {SUPABASE_SERVER_KEY}"
    if extra_headers:
        headers.update(extra_headers)
    response = requests.request(
        method,
        f"{SUPABASE_URL.rstrip('/')}/rest/v1/{table}",
        params=params,
        headers=headers,
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    return response.json() if response.content else []


def owner_source_orders(include_completed: bool = False):
    """Return stored source files for owner recovery delivery."""
    rows = server_rest_request(
        "GET",
        "automation_orders",
        params={
            "select": "id,employee_id,buyer_name,ad_method,quantity,processing_status,delivery_status,external_order_id,source_files,created_at",
            "order": "created_at.asc",
            "limit": "500",
        },
    ) or []
    if include_completed:
        return rows
    return [
        row for row in rows
        if row.get("processing_status") != "completed"
        or row.get("delivery_status") != "sent"
    ]


def owner_backup_filename(order: dict, source_name: str) -> str:
    order_label = str(order.get("external_order_id") or order.get("id") or "unknown")
    order_label = order_label.replace("/", "_").replace("\\", "_")
    source_name = os.path.basename(source_name or "source.txt")
    return f"backup_order_{order_label}_{source_name}"


async def send_owner_source_files(bot: Bot, orders: list[dict]):
    """Send stored purchase files to the owner without changing order state."""
    sent = 0
    failures = []
    for order in orders:
        source_files = order.get("source_files") or []
        for source in source_files:
            filename = source.get("filename") or "source.txt"
            payload = source.get("content_base64")
            if not payload:
                failures.append(f"{order.get('id')}: {filename} — отсутствует содержимое")
                continue
            try:
                content = base64.b64decode(payload, validate=True)
                caption = (
                    "Резервная копия исходного товара\n"
                    f"Заказ: {order.get('external_order_id') or order.get('id')}\n"
                    f"Покупатель: {order.get('buyer_name') or order.get('employee_id')}\n"
                    f"Статус: {order.get('processing_status')} / {order.get('delivery_status')}"
                )
                await bot.send_document(
                    OWNER_ID,
                    BufferedInputFile(
                        content,
                        filename=owner_backup_filename(order, filename),
                    ),
                    caption=caption,
                )
                sent += 1
            except Exception as exc:
                logging.exception("Не удалось отправить владельцу исходный файл заказа %s", order.get("id"))
                failures.append(f"{order.get('id')}: {filename} — {exc}")
    return sent, failures


def owner_combined_filename(employee_id: int, buyer_name: str | None) -> str:
    label = str(buyer_name or employee_id)
    safe_label = "".join(
        char if char.isalnum() or char in "._-" else "_"
        for char in label
    ).strip("_") or str(employee_id)
    return f"owner_accounts_{employee_id}_{safe_label}.txt"


async def send_owner_combined_source_files(bot: Bot, orders: list[dict]):
    """Combine all saved source files per buyer and send one file per buyer."""
    groups = {}
    failures = []
    for order in orders:
        source_files = order.get("source_files") or []
        if not source_files:
            failures.append(f"{order.get('id')}: исходный файл не сохранён")
            continue
        employee_id = int(order["employee_id"])
        group = groups.setdefault(
            employee_id,
            {
                "employee_id": employee_id,
                "buyer_name": order.get("buyer_name") or str(employee_id),
                "parts": [],
                "orders": [],
                "accounts": 0,
                "files": 0,
            },
        )
        order_label = order.get("external_order_id") or order.get("id")
        group["orders"].append(
            f"{order_label} ({order.get('processing_status')}/{order.get('delivery_status')})"
        )
        group["accounts"] += int(order.get("quantity") or 0)
        for source in source_files:
            filename = source.get("filename") or "source.txt"
            payload = source.get("content_base64")
            if not payload:
                failures.append(f"{order.get('id')}: {filename} — отсутствует содержимое")
                continue
            try:
                content = base64.b64decode(payload, validate=True)
            except Exception as exc:
                failures.append(f"{order.get('id')}: {filename} — {exc}")
                continue
            if group["parts"] and not group["parts"][-1].endswith(b"\n"):
                group["parts"].append(b"\n")
            group["parts"].append(content)
            group["files"] += 1

    sent_users = 0
    sent_accounts = 0
    for group in groups.values():
        content = b"".join(group["parts"])
        if not content:
            failures.append(f"{group['employee_id']}: объединённый файл пуст")
            continue
        caption = (
            "Объединённая резервная копия купленных аккаунтов\n"
            f"Пользователь: {group['buyer_name']}\n"
            f"Telegram ID: {group['employee_id']}\n"
            f"Заказов: {len(group['orders'])}\n"
            f"Аккаунтов по заказам: {group['accounts']}\n"
            f"Файлов объединено: {group['files']}\n"
            f"Заказы: {', '.join(group['orders'])[:700]}"
        )
        try:
            await bot.send_document(
                OWNER_ID,
                BufferedInputFile(
                    content,
                    filename=owner_combined_filename(group["employee_id"], group["buyer_name"]),
                ),
                caption=caption,
            )
            sent_users += 1
            sent_accounts += group["accounts"]
        except Exception as exc:
            logging.exception("Не удалось отправить объединённый файл владельцу для %s", group["employee_id"])
            failures.append(f"{group['employee_id']}: объединённый файл — {exc}")
    return sent_users, sent_accounts, failures


async def deliver_automation_results(bot: Bot):
    """Deliver verified worker results from Railway and never re-run VK work."""
    if not os.getenv("SUPABASE_SERVICE_KEY"):
        logging.error("SUPABASE_SERVICE_KEY не задан: доставка результатов автоматизации отключена")
        return
    logging.info("Automation delivery loop started")
    delivery_tracking_supported = True
    while True:
        try:
            # A claim is only temporary.  After a bot restart, an old
            # `sending` row must become retryable again; otherwise it is
            # invisible to the delivery query forever.
            if delivery_tracking_supported:
                try:
                    sending_rows = server_rest_request(
                        "GET",
                        "automation_orders",
                        params={
                            "select": "id,processing_status,delivery_started_at",
                            "delivery_status": "eq.sending",
                            "order": "created_at.asc",
                            "limit": "100",
                        },
                    ) or []
                except requests.HTTPError as exc:
                    if "delivery_started_at" not in str(exc):
                        raise
                    delivery_tracking_supported = False
                    logging.warning(
                        "В базе ещё нет delivery_started_at; применяю безопасный режим восстановления до обновления SQL-схемы"
                    )
                    sending_rows = server_rest_request(
                        "GET",
                        "automation_orders",
                        params={
                            "select": "id,processing_status,delivery_status",
                            "delivery_status": "eq.sending",
                            "order": "created_at.asc",
                            "limit": "100",
                        },
                    ) or []
            else:
                sending_rows = server_rest_request(
                    "GET",
                    "automation_orders",
                    params={
                        "select": "id,processing_status,delivery_status",
                        "delivery_status": "eq.sending",
                        "order": "created_at.asc",
                        "limit": "100",
                    },
                ) or []
            now = datetime.now(timezone.utc)
            for sending in sending_rows:
                started_at = sending.get("delivery_started_at")
                try:
                    started_at = datetime.fromisoformat(str(started_at).replace("Z", "+00:00")) if started_at else None
                    if started_at and started_at.tzinfo is None:
                        started_at = started_at.replace(tzinfo=timezone.utc)
                except ValueError:
                    started_at = None
                invalid_state = sending.get("processing_status") != "waiting_delivery"
                stale_claim = (
                    not delivery_tracking_supported
                    or not started_at
                    or now - started_at.astimezone(timezone.utc) > timedelta(minutes=10)
                )
                if not (invalid_state or stale_claim):
                    continue
                recovery_payload = {
                    "delivery_status": "not_sent",
                    "delivery_error": "Состояние доставки восстановлено после перезапуска или тайм-аута",
                    "admin_notified_at": None,
                }
                if delivery_tracking_supported:
                    recovery_payload["delivery_started_at"] = None
                server_rest_request(
                    "PATCH",
                    "automation_orders",
                    params={"id": f"eq.{sending['id']}", "delivery_status": "eq.sending"},
                    payload=recovery_payload,
                )
                logging.warning("Восстановлено зависшее состояние доставки: %s", sending["id"])

            rows = server_rest_request(
                "GET",
                "automation_orders",
                params={
                    "select": "id,employee_id,processing_status,delivery_status,error_message,delivery_error,result_filename,result_content_base64,external_order_id",
                    "processing_status": "eq.waiting_delivery",
                    "delivery_status": "in.(not_sent,error)",
                    "order": "created_at.asc",
                    "limit": "10",
                },
            ) or []
            logging.info("Automation delivery queue checked: %s order(s) ready", len(rows))
            for order in rows:
                order_id = order["id"]
                claim_params = {
                    "id": f"eq.{order_id}",
                    "processing_status": "eq.waiting_delivery",
                    "delivery_status": "in.(not_sent,error)",
                }
                claim_payload = {"delivery_status": "sending"}
                if delivery_tracking_supported:
                    claim_payload["delivery_started_at"] = datetime.now(timezone.utc).isoformat()
                try:
                    claimed = server_rest_request(
                        "PATCH",
                        "automation_orders",
                        params=claim_params,
                        payload=claim_payload,
                        extra_headers={"Prefer": "return=representation"},
                    ) or []
                except requests.HTTPError as exc:
                    if "delivery_started_at" not in str(exc):
                        raise
                    delivery_tracking_supported = False
                    claim_payload = {"delivery_status": "sending"}
                    claimed = server_rest_request(
                        "PATCH",
                        "automation_orders",
                        params=claim_params,
                        payload=claim_payload,
                        extra_headers={"Prefer": "return=representation"},
                    ) or []
                if not claimed:
                    logging.info("Automation delivery claim skipped: %s", order_id)
                    continue
                try:
                    payload = order.get("result_content_base64")
                    filename = order.get("result_filename") or f"order_{order_id}.txt"
                    if not payload:
                        raise RuntimeError("В очереди отсутствует подтверждённый результат")
                    content = base64.b64decode(payload, validate=True)
                    logging.info(
                        "Sending automation result: order=%s recipient=%s filename=%s bytes=%s",
                        order_id,
                        order["employee_id"],
                        filename,
                        len(content),
                    )
                    is_test_order = str(order.get("external_order_id") or "").startswith("TEST-MQ19-")
                    buyer_id = int(order["employee_id"])
                    if not is_test_order:
                        await bot.send_document(
                            buyer_id,
                            BufferedInputFile(content, filename=filename),
                        )
                        logging.info("Telegram accepted automation result: %s", order_id)
                    if OWNER_ID and (is_test_order or OWNER_ID != buyer_id):
                        owner_caption = (
                            "🧪 Результат теста воркера MQ19\n"
                            f"Метод: {order.get('external_order_id')}\n"
                            "Файл сформирован после очистки красных строк и импорта."
                            if is_test_order else None
                        )
                        await bot.send_document(
                            OWNER_ID,
                            BufferedInputFile(content, filename=filename),
                            caption=owner_caption,
                        )
                        logging.info("Telegram accepted owner copy: %s", order_id)
                    final_status = "needs_review" if order.get("error_message") else "completed"
                    delivery_update = {
                        "processing_status": final_status,
                        "delivery_status": "sent",
                        "delivered_at": datetime.now(timezone.utc).isoformat(),
                        "delivery_error": None,
                        # Remove the result payload after Telegram accepted it.
                        "result_content_base64": None,
                    }
                    if final_status == "completed":
                        delivery_update["completed_at"] = datetime.now(timezone.utc).isoformat()
                    if delivery_tracking_supported:
                        delivery_update["delivery_started_at"] = None
                    server_rest_request(
                        "PATCH", "automation_orders", params={"id": f"eq.{order_id}"}, payload=delivery_update
                    )
                    if is_test_order:
                        await bot.send_message(
                            OWNER_ID,
                            "🧪 Тест воркера MQ19 завершён. Результат отправлен владельцу в этом чате.",
                        )
                    else:
                        text = (
                            "Ваш заказ обработан. Итоговый файл прикреплён к сообщению."
                            if final_status == "completed"
                            else "Файл отправлен, но заказ требует проверки администратора."
                        )
                        await bot.send_message(int(order["employee_id"]), text)
                    logging.info("Automation delivery completed: %s", order_id)
                except Exception as exc:
                    logging.exception("Ошибка доставки результата %s", order_id)
                    delivery_error_update = {
                        "delivery_status": "error",
                        "delivery_error": str(exc)[:1000],
                        "admin_notified_at": None,
                    }
                    if delivery_tracking_supported:
                        delivery_error_update["delivery_started_at"] = None
                    server_rest_request(
                        "PATCH",
                        "automation_orders",
                        params={"id": f"eq.{order_id}"},
                        payload=delivery_error_update,
                    )
                    if OWNER_ID and not order.get("delivery_error"):
                        await bot.send_message(OWNER_ID, f"Не удалось отправить результат заказа {order_id}: {exc}")
            if OWNER_ID:
                issues = server_rest_request(
                    "GET",
                    "automation_orders",
                    params={
                        "select": "id,employee_id,processing_status,error_message,delivery_error",
                        "processing_status": "in.(error,needs_review,waiting_binding,waiting_app)",
                        "admin_notified_at": "is.null",
                        "order": "created_at.asc",
                        "limit": "10",
                    },
                ) or []
                for issue in issues:
                    reason = issue.get("error_message") or issue.get("delivery_error") or "требуется проверка"
                    await bot.send_message(
                        OWNER_ID,
                        f"Автоматизация: заказ {issue['id']} имеет статус {issue['processing_status']}. "
                        f"Причина: {reason}",
                    )
                    server_rest_request(
                        "PATCH",
                        "automation_orders",
                        params={"id": f"eq.{issue['id']}", "admin_notified_at": "is.null"},
                        payload={"admin_notified_at": datetime.now(timezone.utc).isoformat()},
                    )
        except Exception:
            logging.exception("Ошибка цикла доставки результатов автоматизации")
        # Check for completed worker results frequently so delivery is prompt.
        await asyncio.sleep(5)

@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await ensure_employee(message)
    await message.answer(f"Здравствуйте, {message.from_user.full_name}! Бот учета покупок готов к работе.", reply_markup=menu(message.from_user.id == OWNER_ID))

@router.message(F.text == "Добавить покупку")
async def purchase_start(message: Message, state: FSMContext):
    await state.clear()
    await ensure_employee(message)
    if not SHOP_API_KEY:
        await message.answer("API магазина пока не настроен владельцем бота.")
        return
    headers = {"Authorization": f"Bearer {SHOP_API_KEY}"}
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(f"{SHOP_API_URL}/positions", timeout=20) as response:
                data = await response.json()
    except Exception:
        await message.answer("Магазин временно недоступен. Попробуйте позже.")
        return
    positions = [p for p in data.get("positions", []) if p.get("available", 0) > 0]
    if not positions:
        await message.answer("Доступных товаров сейчас нет.")
        return
    await state.update_data(positions={str(p["position_id"]): p for p in positions})
    await state.update_data(all_positions=positions)
    await state.set_state(PurchaseForm.position)
    await message.answer("Выберите тип товара:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Женские", callback_data="shop_gender:f"), InlineKeyboardButton(text="Мужские", callback_data="shop_gender:m")],
    ]))

def category_match(title: str, category: str) -> Optional[str]:
    t = title.upper()
    if "[ЖЕН]" in t:
        gender = "f"
    elif "[МУЖ]" in t:
        gender = "m"
    else:
        return None
    if "СНГ" in t:
        region = "cis"
    elif "EU" in t or any(country in t for country in ("GERMANY", "FRANCE", "ITALY", "SPAIN", "POLAND", "NETHERLANDS", "🇩🇪", "🇫🇷", "🇮🇹", "🇪🇸", "🇵🇱", "🇳🇱")):
        region = "eu"
    else:
        region = "other"
    return f"{gender}_{region}"

@router.callback_query(F.data.startswith("shop_gender:"))
async def gender_button(callback: CallbackQuery, state: FSMContext):
    gender = callback.data.split(":", 1)[1]
    await state.update_data(selected_gender=gender)
    await callback.message.edit_text("Выберите регион:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="СНГ", callback_data=f"shop_region:{gender}_cis"), InlineKeyboardButton(text="EU", callback_data=f"shop_region:{gender}_eu")],
        [InlineKeyboardButton(text="Другие", callback_data=f"shop_region:{gender}_other")],
    ]))
    await callback.answer()

@router.callback_query(F.data.startswith("shop_region:"))
async def region_button(callback: CallbackQuery, state: FSMContext):
    selected = callback.data.split(":", 1)[1]
    data = await state.get_data()
    positions = [p for p in data.get("all_positions", []) if p.get("available", 0) > 0 and category_match(p.get("title", ""), p.get("category", "")) == selected]
    if not positions:
        await callback.answer("В этой категории товаров пока нет.", show_alert=True)
        return
    await state.update_data(positions={str(p["position_id"]): p for p in positions})
    lines = ["Выберите товар:\n"]
    buttons = []
    for index, p in enumerate(positions, 1):
        lines.append(f"{index}. {p['title']}\n   Цена: {p['price']} USDT · Доступно: {p['available']} шт.")
        buttons.append([InlineKeyboardButton(text=f"№{index} · {p['price']} USDT · {p['available']} шт.", callback_data=f"shop_pos:{p['position_id']}")])
    await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

@router.callback_query(F.data.startswith("shop_pos:"))
async def purchase_position_button(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    position_id = callback.data.split(":", 1)[1]
    position = data.get("positions", {}).get(position_id)
    if not position:
        await callback.answer("Товар устарел. Откройте каталог заново.", show_alert=True)
        return
    await state.update_data(position=position)
    await state.set_state(PurchaseForm.quantity)
    await callback.message.edit_text(
        f"Вы выбрали: {position['title']}\nЦена: {position['price']} USDT\n\nВыберите метод рекламы:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="1.0", callback_data="shop_ad_method:1.0"),
            InlineKeyboardButton(text="2.0", callback_data="shop_ad_method:2.0"),
        ]]),
    )
    await callback.answer()

@router.message(F.text == "Автоматизация")
async def automation_menu(message: Message, state: FSMContext):
    await state.clear()
    if message.from_user.id != OWNER_ID:
        return
    try:
        snapshot = automation_snapshot()
        await message.answer(automation_snapshot_text(snapshot), reply_markup=automation_keyboard())
    except Exception as exc:
        logging.exception("Не удалось открыть меню автоматизации")
        await message.answer(f"Не удалось получить состояние автоматизации: {exc}")


@router.message(PurchaseForm.position)
async def purchase_position(message: Message, state: FSMContext):
    await message.answer("Пожалуйста, выберите товар кнопкой выше.")

@router.message(PurchaseForm.quantity)
async def purchase_quantity(message: Message, state: FSMContext):
    try:
        quantity = int(message.text.strip())
        data = await state.get_data()
        if quantity < 1 or quantity > min(1000, data["position"]["available"]): raise ValueError
    except ValueError:
        await message.answer("Введите корректное количество:")
        return
    await state.update_data(quantity=quantity)
    position = data["position"]
    if position["category"] == "tg":
        await state.set_state(PurchaseForm.format)
        await message.answer("Выберите формат:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="TData + Session", callback_data="shop_fmt:both")],
            [InlineKeyboardButton(text="Только Session", callback_data="shop_fmt:session")],
            [InlineKeyboardButton(text="Только TData", callback_data="shop_fmt:tdata")],
        ]))
    else:
        await finish_purchase(message, state, "")

@router.callback_query(F.data.startswith("shop_ad_method:"))
async def purchase_ad_method_button(callback: CallbackQuery, state: FSMContext):
    ad_method = callback.data.split(":", 1)[1]
    data = await state.get_data()
    position = data.get("position")
    if not position or ad_method not in {"1.0", "2.0"}:
        await callback.answer("Метод рекламы недоступен.", show_alert=True)
        return
    await state.update_data(ad_method=ad_method)
    await callback.answer()
    await callback.message.edit_text(
        f"Метод рекламы {ad_method} выбран.\n\nВведите количество от 1 до {min(1000, position['available'])}:"
    )

@router.callback_query(F.data.startswith("shop_fmt:"))
async def purchase_format_button(callback: CallbackQuery, state: FSMContext):
    fmt = callback.data.split(":", 1)[1]
    await callback.message.edit_text("Формат выбран. Отправляю заявку владельцу на подтверждение оплаты...")
    await callback.answer()
    await finish_purchase(callback.message, state, fmt)

@router.message(PurchaseForm.format)
async def purchase_format(message: Message, state: FSMContext):
    fmt = message.text.strip().lower()
    if fmt not in {"both", "session", "tdata"}:
        await message.answer("Выберите формат кнопкой выше.")
        return
    await finish_purchase(message, state, fmt)

async def finish_purchase(message: Message, state: FSMContext, fmt: str):
    data = await state.get_data()
    position, quantity = data["position"], data["quantity"]
    ad_method = data.get("ad_method")
    request_position = dict(position)
    if ad_method:
        request_position["ad_method"] = ad_method
    buyer = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    try:
        request_id = create_purchase_request(message.from_user.id, message.from_user.full_name, buyer, request_position, quantity, fmt)
        if OWNER_ID:
            owner_text = (f"Заявка на оплату\nСотрудник: {message.from_user.full_name}"
                          f"\nТовар: {position['title']}\nКоличество: {quantity} шт."
                          f"\nМетод рекламы: {ad_method or 'не указан'}"
                          f"\nСумма: {float(position['price']) * quantity:.2f} USDT")
            buttons = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Подтвердить оплату", callback_data=f"purchase_approve:{request_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"purchase_reject:{request_id}"),
            ]])
            await message.bot.send_message(OWNER_ID, owner_text, reply_markup=buttons)
        await message.answer("Заявка отправлена владельцу. Покупка будет выполнена только после его подтверждения.")
    except Exception:
        await message.answer("Не удалось отправить заявку владельцу. Попробуйте позже.")
    await state.clear()

async def execute_approved_purchase(bot: Bot, request: dict):
    employee_id = int(request["employee_id"]); position = request["position"]
    quantity = int(request["quantity"]); fmt = request.get("format", "")
    if position.get("kind") == "subscription":
        paid_button = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Оплата отправлена", callback_data=f"subscription_paid:{request['id']}")
        ]])
        await bot.send_message(employee_id, "Владелец подтвердил заявку. Ожидайте ручной перевод 35 USDT на указанный BSC-кошелёк.")
        await bot.send_message(OWNER_ID, f"Переведите вручную 35 USDT в сети BSC на кошелёк:\n{position['wallet']}\n\nПосле перевода нажмите кнопку ниже.", reply_markup=paid_button)
        return
    try:
        reservation = reserve_purchase_limit(employee_id, quantity)
        if not reservation.get("success"):
            await bot.send_message(employee_id, reservation.get("message", "Превышен недельный лимит покупок.")); return
        reservation_id = reservation["reservation_id"]
        body = {"position_id": position["position_id"], "quantity": quantity, "buyer": request["buyer"], "request_id": str(request["id"])}
        if position.get("ad_method"):
            body["ad_method"] = position["ad_method"]
        if fmt: body["format"] = fmt
        headers = {"Authorization": f"Bearer {SHOP_API_KEY}"}
        await bot.send_message(employee_id, f"Оплата подтверждена владельцем. Оформляю покупку... Остаток лимита: {reservation.get('remaining', 0)} шт.")
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.post(f"{SHOP_API_URL}/purchase", json=body, timeout=90) as response: result = await response.json()
            if not result.get("success"):
                release_purchase_limit(reservation_id); await bot.send_message(employee_id, result.get("message", "Покупка не выполнена.")); return
            order = result["order"]
            for _ in range(20):
                if result.get("status") != "processing": break
                await asyncio.sleep(15)
                async with session.get(f"{SHOP_API_URL}/orders/{order['order_id']}") as response:
                    result = await response.json(); order = result.get("order", order)
            if result.get("status") != "completed":
                release_purchase_limit(reservation_id); await bot.send_message(employee_id, "Оплата прошла, но товар пока не готов. Обратитесь к владельцу."); return
            complete_purchase(reservation_id, employee_id, order.get("title", position["title"]), order.get("total", position["price"] * quantity), f"order_id={order['order_id']}")
            try:
                cloud_db.rpc("mark_purchase_request_paid", {"p_request_id": str(request["id"])}).execute()
            except Exception:
                logging.exception("Не удалось отметить заявку %s как paid", request["id"])
            delivered_files = []
            for file_info in order.get("files", []):
                file_url = "http://46.224.165.101" + file_info["url"]
                async with session.get(file_url) as response:
                    response.raise_for_status()
                    delivered_files.append((file_info["filename"], await response.read()))
            source_files = [
                {
                    "filename": filename,
                    "content_base64": base64.b64encode(file_bytes).decode("ascii"),
                }
                for filename, file_bytes in delivered_files
            ]
            automation_order = None
            automation_requested = bool(position.get("ad_method"))
            if automation_requested:
                # The bot already downloaded the current source files with the
                # shop credential. Store their bytes in the queue so the
                # Windows worker does not need a second shop authentication
                # step and never falls back to an old local file.
                try:
                    automation_order = enqueue_automation_order(
                        str(request["id"]), employee_id, position["ad_method"], quantity, source_files
                    )
                    try:
                        cloud_db.rpc("attach_automation_external_order", {
                            "p_purchase_request_id": str(request["id"]),
                            "p_external_order_id": str(order["order_id"]),
                        }).execute()
                    except Exception:
                        logging.exception("Не удалось записать внешний номер заказа %s", order["order_id"])
                except Exception as exc:
                    logging.exception("Не удалось добавить покупку в очередь автоматизации")
                    await bot.send_message(
                        OWNER_ID,
                        f"ВНИМАНИЕ: покупка №{order['order_id']} завершена, но в очередь VKAccountsManager не добавлена. Причина: {exc}",
                    )
            if OWNER_ID and source_files:
                # Keep an owner-side recovery copy immediately after every
                # completed purchase, including a purchase whose automation
                # queue entry could not be created. This does not alter
                # processing or delivery status.
                backup_order = {
                    **(automation_order or {}),
                    "employee_id": employee_id,
                    "buyer_name": request["employee_name"],
                    "ad_method": position.get("ad_method"),
                    "quantity": quantity,
                    "processing_status": "paid",
                    "delivery_status": "not_sent",
                    "external_order_id": order["order_id"],
                    "source_files": source_files,
                }
                sent_count, backup_failures = await send_owner_source_files(bot, [backup_order])
                if backup_failures:
                    await bot.send_message(
                        OWNER_ID,
                        f"ВНИМАНИЕ: резервная копия покупки №{order['order_id']} отправлена частично: "
                        f"{sent_count} файл(ов), ошибок: {len(backup_failures)}.",
                    )
            if delivered_files and not automation_requested:
                # Products without a VK Manager workflow are delivered as-is.
                for filename, file_bytes in delivered_files:
                    await bot.send_document(employee_id, BufferedInputFile(file_bytes, filename=filename))
            await bot.send_message(
                OWNER_ID,
                f"Покупка подтверждена и выполнена\nСотрудник: {request['employee_name']}\n"
                f"Товар: {order.get('title', position['title'])}\nКоличество: {quantity} шт.\n"
                f"Заказ: №{order['order_id']}\nОчередь VK Manager: {'добавлена' if automation_order else 'не используется'}",
            )
            if automation_order:
                now_kyiv = datetime.now(ZoneInfo("Europe/Kyiv"))
                if now_kyiv.hour < 15:
                    schedule_text = "Обработка начнётся после 15:00 по киевскому времени."
                else:
                    schedule_text = "Заказ ожидает ближайшей обработки Windows-агентом."
                await bot.send_message(
                    employee_id,
                    f"Покупка успешно оформлена. Заказ №{order['order_id']} добавлен в очередь. {schedule_text}"
                    " Итоговый файл будет отправлен после подтверждения обработки.",
                )
            elif automation_requested:
                await bot.send_message(
                    employee_id,
                    f"Покупка №{order['order_id']} завершена, но очередь автоматизации не создана. "
                    "Администратор уже получил уведомление и проверит заказ.",
                )
            else:
                await bot.send_message(employee_id, f"Покупка успешно завершена. Заказ №{order['order_id']}")
    except Exception:
        try: release_purchase_limit(reservation_id)
        except Exception: pass
        await bot.send_message(employee_id, "Не удалось связаться с магазином. Повторите попытку позже.")

@router.callback_query(F.data.startswith("purchase_approve:"))
async def purchase_approve(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID: await callback.answer("Недоступно", show_alert=True); return
    request = claim_purchase_request(callback.data.split(":", 1)[1])
    if not request.get("success"): await callback.answer(request.get("message", "Заявка уже обработана."), show_alert=True); return
    await callback.message.edit_text(callback.message.text + "\n\n✅ Оплата подтверждена. Выполняю...")
    await callback.answer("Оплата подтверждена")
    await execute_approved_purchase(callback.message.bot, request["request"])

@router.callback_query(F.data.startswith("purchase_reject:"))
async def purchase_reject(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID: await callback.answer("Недоступно", show_alert=True); return
    result = reject_purchase_request(callback.data.split(":", 1)[1])
    if not result.get("success"): await callback.answer(result.get("message", "Заявка уже обработана."), show_alert=True); return
    await callback.message.edit_text(callback.message.text + "\n\n❌ Оплата отклонена.")
    await callback.message.bot.send_message(result["employee_id"], "Владелец отклонил оплату покупки.")
    await callback.answer("Заявка отклонена")

@router.callback_query(F.data.startswith("subscription_paid:"))
async def subscription_paid(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    result = cloud_db.rpc("complete_manual_subscription", {"p_request_id": callback.data.split(":", 1)[1], "p_owner_id": OWNER_ID}).execute().data or {}
    if not result.get("success"):
        await callback.answer(result.get("message", "Заявка уже обработана."), show_alert=True)
        return
    await callback.message.edit_text(callback.message.text + "\n\n✅ Оплата отмечена как отправленная.")
    await callback.message.bot.send_message(result["employee_id"], "Оплата подписки отправлена владельцем вручную в сети BSC. Сумма: 35 USDT.")
    await callback.answer("Оплата отмечена")

def automation_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Состояние", callback_data="automation:status")],
        [InlineKeyboardButton(text="Очередь", callback_data="automation:queue")],
        [InlineKeyboardButton(text="Привязки", callback_data="automation:bindings")],
        [InlineKeyboardButton(text="Статистика", callback_data="automation:stats")],
        [InlineKeyboardButton(text="🧪 Тест воркера MQ19", callback_data="automation:test")],
        [InlineKeyboardButton(text="Пауза", callback_data="automation:pause"),
         InlineKeyboardButton(text="Возобновить", callback_data="automation:resume")],
    ])


def automation_test_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="MQ19 · 1.0", callback_data="automation_test:1.0"),
         InlineKeyboardButton(text="MQ19 · 2.0", callback_data="automation_test:2.0")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="automation_test:back")],
    ])


def red_item_deletion_mode_label(mode) -> str:
    if mode == "automatic":
        return "automatic — удалять автоматически"
    if mode == "confirm":
        return "confirm — ждать подтверждение"
    return "не получен из базы — безопасный режим confirm"


def automation_snapshot_text(snapshot: dict, section: str = "status") -> str:
    settings = snapshot.get("settings") or {}
    if section == "bindings":
        rows = snapshot.get("bindings") or []
        if not rows:
            return "Привязок пока нет."
        return "Привязки заданий:\n" + "\n".join(
            f"• {row['employee_id']} / {row['ad_method']}: {row.get('task_name') or 'не назначено'} "
            f"({'включено' if row.get('active') else 'отключено'})"
            for row in rows
        )
    if section == "queue":
        rows = snapshot.get("queue") or []
        if not rows:
            return "Очередь пуста."
        return "Очередь автоматизации:\n" + "\n".join(
            f"• {row['id']} — {row['employee_id']} / {row['ad_method']} — "
            f"{row['processing_status']} / {row['delivery_status']}"
            for row in rows[:30]
        )
    if section == "stats":
        stats = snapshot.get("statistics") or {}
        return (
            "Статистика автоматизации:\n"
            f"• Всего заказов: {stats.get('total', 0)}\n"
            f"• Завершено: {stats.get('completed', 0)}\n"
            f"• Ожидают: {stats.get('waiting', 0)}\n"
            f"• Выполняются: {stats.get('processing', 0)}\n"
            f"• Ошибки/проверка: {stats.get('errors', 0)}\n"
            f"• Файлов отправлено: {stats.get('sent', 0)}"
        )
    agents = snapshot.get("agents") or []
    agent_text = "нет heartbeat"
    if agents:
        agent = agents[0]
        agent_text = f"{agent.get('status')} / VK Manager: {agent.get('app_status')} / {agent.get('last_seen_at')}"
    queue = snapshot.get("queue") or []
    return (
        "Состояние автоматизации:\n"
        f"• Включена: {'да' if settings.get('enabled') else 'нет'}\n"
        f"• Расписание: {settings.get('processing_start')}–{settings.get('processing_end')} "
        f"({settings.get('timezone', 'Europe/Kyiv')})\n"
        f"• Удаление красных строк: {red_item_deletion_mode_label(settings.get('red_item_deletion_mode'))}\n"
        f"• Заказов вне финального состояния: {len(queue)}\n"
        f"• Windows-агент: {agent_text}"
    )


@router.callback_query(F.data.startswith("automation:"))
async def automation_menu_action(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    try:
        if action == "test":
            await callback.message.edit_text(
                "🧪 Тест воркера для MQ19\nВыберите привязку задания:",
                reply_markup=automation_test_keyboard(),
            )
            await callback.answer()
            return
        if action == "pause":
            result = cloud_db.rpc("set_automation_settings", {"p_owner_id": OWNER_ID, "p_enabled": False}).execute().data or {}
            if not result.get("success"):
                raise RuntimeError(result.get("message", "не удалось поставить паузу"))
        elif action == "resume":
            result = cloud_db.rpc("set_automation_settings", {"p_owner_id": OWNER_ID, "p_enabled": True}).execute().data or {}
            if not result.get("success"):
                raise RuntimeError(result.get("message", "не удалось возобновить автоматизацию"))
        snapshot = automation_snapshot()
        section = (
            "queue" if action == "queue" else
            "bindings" if action == "bindings" else
            "stats" if action == "stats" else
            "status"
        )
        await callback.message.edit_text(automation_snapshot_text(snapshot, section), reply_markup=automation_keyboard())
        await callback.answer("Обновлено")
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            await callback.answer("Состояние уже актуально")
        else:
            logging.exception("Ошибка Telegram при обновлении меню автоматизации")
            await callback.answer("Не удалось обновить меню.", show_alert=True)
    except Exception as exc:
        logging.exception("Ошибка меню автоматизации")
        await callback.answer(str(exc)[:180], show_alert=True)


@router.callback_query(F.data.startswith("automation_test:"))
async def automation_test_action(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    if action == "back":
        try:
            snapshot = automation_snapshot()
            await callback.message.edit_text(
                automation_snapshot_text(snapshot),
                reply_markup=automation_keyboard(),
            )
            await callback.answer()
        except Exception as exc:
            await callback.answer(str(exc)[:180], show_alert=True)
        return
    if action not in {"1.0", "2.0"}:
        await callback.answer("Неизвестный тестовый метод", show_alert=True)
        return
    try:
        order = create_automation_test_order(action)
        await callback.message.edit_text(
            "🧪 Тестовый заказ MQ19 добавлен в очередь.\n"
            f"Метод: {action}\n"
            f"ID задания: {order['id']}\n\n"
            "Оставьте воркер запущенным. После обработки результат придёт владельцу в этот чат.",
            reply_markup=automation_keyboard(),
        )
        await callback.answer("Тест добавлен в очередь")
    except Exception as exc:
        logging.exception("Не удалось создать тестовый заказ MQ19")
        await callback.answer(str(exc)[:180], show_alert=True)


@router.message(Command("automation_bind"))
async def automation_bind(message: Message):
    if message.from_user.id != OWNER_ID:
        return
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) < 4 or parts[2] not in {"1.0", "2.0"}:
        await message.answer("Формат: /automation_bind TELEGRAM_ID 1.0|2.0 Название задания")
        return
    try:
        employee_id = int(parts[1])
    except ValueError:
        await message.answer("Telegram ID должен быть числом.")
        return
    result = cloud_db.rpc("upsert_automation_binding", {
        "p_owner_id": OWNER_ID, "p_employee_id": employee_id,
        "p_ad_method": parts[2], "p_task_name": parts[3],
        "p_task_key": None, "p_active": True,
    }).execute().data or {}
    await message.answer("Привязка сохранена." if result.get("success") else result.get("message", "Не удалось сохранить привязку."))


@router.message(Command("automation_owner_files"))
async def automation_owner_files(message: Message):
    """Owner-only recovery export; it never reprocesses or changes orders."""
    if message.from_user.id != OWNER_ID:
        return
    include_completed = len((message.text or "").split()) > 1 and (message.text or "").split()[1].casefold() == "all"
    try:
        orders = owner_source_orders(include_completed=include_completed)
        orders = [order for order in orders if order.get("source_files")]
        if not orders:
            await message.answer("Сохранённых исходных файлов для отправки не найдено.")
            return
        sent_count, failures = await send_owner_source_files(message.bot, orders)
        scope = "всех заказов" if include_completed else "проблемных и невыданных заказов"
        text = f"Резервная выдача владельцу завершена: отправлено файлов — {sent_count} ({scope})."
        if failures:
            text += f" Не отправлено: {len(failures)}."
        await message.answer(text)
    except Exception as exc:
        logging.exception("Не удалось выполнить резервную выдачу владельцу")
        await message.answer(f"Не удалось отправить резервные файлы: {exc}")


@router.message(Command("automation_owner_accounts"))
async def automation_owner_accounts(message: Message):
    """Send one combined source file per buyer to the owner."""
    if message.from_user.id != OWNER_ID:
        return
    try:
        parts = (message.text or "").split()
        target_employee_id = None
        if len(parts) > 1:
            try:
                target_employee_id = int(parts[1])
            except ValueError:
                await message.answer("Формат: /automation_owner_accounts или /automation_owner_accounts TELEGRAM_ID")
                return
        orders = owner_source_orders(include_completed=True)
        if target_employee_id is not None:
            orders = [
                order for order in orders
                if int(order.get("employee_id") or 0) == target_employee_id
            ]
        if not orders:
            target_text = f" для Telegram ID {target_employee_id}" if target_employee_id else ""
            await message.answer(f"Сохранённых исходных файлов для объединения{target_text} не найдено.")
            return
        sent_users, sent_accounts, failures = await send_owner_combined_source_files(message.bot, orders)
        target_text = f" для Telegram ID {target_employee_id}" if target_employee_id else ""
        text = (
            f"Объединённая выдача владельцу{target_text} завершена.\n"
            f"Пользователей: {sent_users}\n"
            f"Аккаунтов по заказам: {sent_accounts}."
        )
        if failures:
            text += f" Не включено/не отправлено: {len(failures)} записей."
            text += "\n" + "\n".join(f"• {failure}" for failure in failures[:5])
        await message.answer(text)
    except Exception as exc:
        logging.exception("Не удалось выполнить объединённую выдачу владельцу")
        await message.answer(f"Не удалось отправить объединённые файлы: {exc}")


@router.message(Command("automation_unbind"))
async def automation_unbind(message: Message):
    if message.from_user.id != OWNER_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or parts[2] not in {"1.0", "2.0"}:
        await message.answer("Формат: /automation_unbind TELEGRAM_ID 1.0|2.0")
        return
    try:
        employee_id = int(parts[1])
    except ValueError:
        await message.answer("Telegram ID должен быть числом.")
        return
    result = cloud_db.rpc("delete_automation_binding", {
        "p_owner_id": OWNER_ID, "p_employee_id": employee_id, "p_ad_method": parts[2]
    }).execute().data or {}
    await message.answer("Привязка отключена." if result.get("success") else result.get("message", "Не удалось отключить привязку."))


@router.message(Command("automation_schedule"))
async def automation_schedule(message: Message):
    if message.from_user.id != OWNER_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer("Формат: /automation_schedule 15:00 23:59:59")
        return
    try:
        start = dt_time.fromisoformat(parts[1])
        end = dt_time.fromisoformat(parts[2])
    except ValueError:
        await message.answer("Время укажите в формате HH:MM или HH:MM:SS.")
        return
    result = cloud_db.rpc("set_automation_settings", {
        "p_owner_id": OWNER_ID,
        "p_processing_start": start.isoformat(),
        "p_processing_end": end.isoformat(),
    }).execute().data or {}
    await message.answer("Расписание сохранено." if result.get("success") else result.get("message", "Не удалось сохранить расписание."))


@router.message(F.text == "Мои расходы")
async def my_expenses(message: Message):
    rows = (
        cloud_db.table("purchases")
        .select("title,amount,quantity,created_at")
        .eq("employee_id", message.from_user.id)
        .eq("status", "completed")
        .order("created_at", desc=True)
        .limit(20)
        .execute()
        .data
    )
    if not rows:
        await message.answer("Покупок пока нет.")
        return
    total = sum(float(row["amount"]) for row in rows)
    text = [f"Ваши последние покупки (итого: {total:.2f}):"]
    text += [f"• {row['title']} — {int(row.get('quantity', 1))} шт. / {float(row['amount']):.2f} ({row['created_at'][:10]})" for row in rows]
    await message.answer("\n".join(text))

@router.message(F.text.in_({"Отчет владельца", "Общая статистика расходов"}))
async def owner_report(message: Message):
    if message.from_user.id != OWNER_ID:
        return
    employees = [
        employee
        for employee in cloud_db.table("employees").select("telegram_id,full_name,username").execute().data
        if int(employee["telegram_id"]) != OWNER_ID
    ]
    purchases = cloud_db.table("purchases").select("employee_id,amount,quantity").eq("status", "completed").execute().data
    automation_orders = server_rest_request(
        "GET",
        "automation_orders",
        params={
            "select": "employee_id,ad_method,quantity,processing_status,delivery_status,external_order_id",
            "processing_status": "eq.completed",
            "delivery_status": "eq.sent",
            "limit": "1000",
        },
    ) or []
    totals = {}
    quantities = {}
    method_quantities = {}
    for purchase in purchases:
        employee_id = purchase["employee_id"]
        totals[employee_id] = totals.get(employee_id, 0) + float(purchase["amount"])
        quantities[employee_id] = quantities.get(employee_id, 0) + int(purchase.get("quantity") or 1)
    for order in automation_orders:
        if str(order.get("external_order_id") or "").startswith("TEST-MQ19-"):
            continue
        method = order.get("ad_method")
        if method not in {"1.0", "2.0"}:
            continue
        employee_id = order["employee_id"]
        method_quantities.setdefault(employee_id, {"1.0": 0, "2.0": 0})[method] += int(order.get("quantity") or 0)
    rows = [
        (
            e["full_name"],
            e.get("username"),
            totals.get(e["telegram_id"], 0),
            quantities.get(e["telegram_id"], 0),
            method_quantities.get(e["telegram_id"], {"1.0": 0, "2.0": 0}),
        )
        for e in employees
    ]
    rows = [row for row in rows if row[2] or row[3] or any(row[4].values())]
    rows.sort(key=lambda row: row[2], reverse=True)
    if not rows:
        await message.answer("Сотрудников пока нет.")
        return
    total = sum(row[2] for row in rows)
    total_quantity = sum(row[3] for row in rows)
    total_method_quantities = {"1.0": 0, "2.0": 0}
    buttons = []
    for name, username, amount, quantity, employee_method_quantities in rows:
        label = f"@{username}" if username else name
        for method in ("1.0", "2.0"):
            total_method_quantities[method] += employee_method_quantities[method]
        buttons.append([
            InlineKeyboardButton(
                text=(
                    f"👤 {label}  ·  💰 {amount:.2f}  ·  📦 {quantity} шт.  ·  "
                    f"1.0: {employee_method_quantities['1.0']}  |  "
                    f"2.0: {employee_method_quantities['2.0']}"
                ),
                callback_data="owner_report:noop",
            )
        ])

    text = (
        "📊 ОТЧЁТ ПО СОТРУДНИКАМ\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 Расход: {total:.2f} USDT  |  📦 Всего: {total_quantity} шт.\n"
        f"📈 Методы: 1.0 — {total_method_quantities['1.0']} шт.  |  "
        f"2.0 — {total_method_quantities['2.0']} шт."
    )
    await message.answer(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data == "owner_report:noop")
async def owner_report_noop(callback: CallbackQuery):
    if callback.from_user.id == OWNER_ID:
        await callback.answer()

async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    try:
        ensure_owner_automation_bindings()
    except Exception:
        logging.exception("Не удалось подготовить привязку владельца к VK Manager")
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    delivery_task = asyncio.create_task(deliver_automation_results(bot))
    try:
        await dp.start_polling(bot)
    finally:
        delivery_task.cancel()
        await asyncio.gather(delivery_task, return_exceptions=True)

if __name__ == "__main__":
    asyncio.run(main())
