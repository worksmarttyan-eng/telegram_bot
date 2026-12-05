import asyncio
import base64
import logging
import os
import uuid
import json
from typing import Optional
from datetime import datetime, timezone

import aiosqlite
import aiohttp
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
DB_PATH = os.getenv("DATABASE_PATH", "bot.sqlite3")
SHOP_API_URL = os.getenv("SHOP_API_URL", "http://46.224.165.101/api/shop/v1")
SHOP_API_KEY = os.getenv("SHOP_API_KEY", "")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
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

def enqueue_automation_order(purchase_request_id: str, employee_id: int, ad_method: str, quantity: int, source_files: list[dict]):
    if ad_method not in {"1.0", "2.0"}:
        return None
    result = cloud_db.rpc("enqueue_automation_order", {
        "p_purchase_request_id": purchase_request_id,
        "p_employee_id": employee_id,
        "p_ad_method": ad_method,
        "p_quantity": quantity,
        "p_source_files": source_files,
    }).execute()
    data = result.data or {}
    if not data.get("success"):
        raise RuntimeError(data.get("message", "automation order was not created"))
    return data.get("order")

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
            delivered_files = []
            for file_info in order.get("files", []):
                file_url = "http://46.224.165.101" + file_info["url"]
                async with session.get(file_url) as response:
                    response.raise_for_status()
                    delivered_files.append((file_info["filename"], await response.read()))
            automation_order = None
            if position.get("ad_method"):
                # The bot already downloaded the current source files with the
                # shop credential. Store their bytes in the queue so the
                # Windows worker does not need a second shop authentication
                # step and never falls back to an old local file.
                source_files = [
                    {
                        "filename": filename,
                        "content_base64": base64.b64encode(file_bytes).decode("ascii"),
                    }
                    for filename, file_bytes in delivered_files
                ]
                try:
                    automation_order = enqueue_automation_order(
                        str(request["id"]), employee_id, position["ad_method"], quantity, source_files
                    )
                except Exception as exc:
                    logging.exception("Не удалось добавить покупку в очередь автоматизации")
                    await bot.send_message(
                        OWNER_ID,
                        f"ВНИМАНИЕ: покупка №{order['order_id']} завершена, но в очередь VKAccountsManager не добавлена. Причина: {exc}",
                    )
            if delivered_files:
                for filename, file_bytes in delivered_files:
                    await bot.send_document(employee_id, BufferedInputFile(file_bytes, filename=filename))
                await bot.send_message(OWNER_ID, f"Покупка подтверждена и выполнена\nСотрудник: {request['employee_name']}\nТовар: {order.get('title', position['title'])}\nКоличество: {quantity} шт.\nЗаказ: №{order['order_id']}")
                for filename, file_bytes in delivered_files:
                    await bot.send_document(OWNER_ID, BufferedInputFile(file_bytes, filename=filename))
            await bot.send_message(employee_id, f"Покупка успешно завершена. Заказ №{order['order_id']}")
            if automation_order:
                await bot.send_message(employee_id, "Файл также добавлен в очередь обработки VKAccountsManager. Обработка начнётся по расписанию.")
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

@router.message(F.text == "Мои расходы")
async def my_expenses(message: Message):
    rows = cloud_db.table("purchases").select("title,amount,quantity,created_at").eq("employee_id", message.from_user.id).order("created_at", desc=True).limit(20).execute().data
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
    employees = cloud_db.table("employees").select("telegram_id,full_name,username").execute().data
    purchases = cloud_db.table("purchases").select("employee_id,amount").execute().data
    totals = {}
    counts = {}
    for purchase in purchases:
        employee_id = purchase["employee_id"]
        totals[employee_id] = totals.get(employee_id, 0) + float(purchase["amount"])
        counts[employee_id] = counts.get(employee_id, 0) + 1
    rows = [(e["full_name"], e.get("username"), totals.get(e["telegram_id"], 0), counts.get(e["telegram_id"], 0)) for e in employees]
    rows.sort(key=lambda row: row[2], reverse=True)
    if not rows:
        await message.answer("Сотрудников пока нет.")
        return
    total = sum(row[2] for row in rows)
    text = [f"Отчет по сотрудникам\nОбщий расход: {total:.2f}\n"]
    for name, username, amount, count in rows:
        label = f"@{username}" if username else name
        text.append(f"• {label}: {amount:.2f} — покупок: {count}")
    await message.answer("\n".join(text))

async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
