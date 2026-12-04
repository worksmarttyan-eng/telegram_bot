import asyncio
import os

import aiosqlite
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()
DB_PATH = os.getenv("DATABASE_PATH", "bot.sqlite3")
url = os.getenv("SUPABASE_URL")
key = os.getenv("SUPABASE_KEY")

if not url or not key:
    raise RuntimeError("В .env должны быть SUPABASE_URL и SUPABASE_KEY")

supabase = create_client(url, key)

async def main():
    async with aiosqlite.connect(DB_PATH) as db:
        employees = await (await db.execute("SELECT telegram_id, username, full_name, joined_at FROM employees")).fetchall()
        purchases = await (await db.execute("SELECT id, employee_id, title, amount, comment, status, created_at FROM purchases")).fetchall()

    if employees:
        supabase.table("employees").upsert([
            {"telegram_id": row[0], "username": row[1], "full_name": row[2], "joined_at": row[3]}
            for row in employees
        ]).execute()
    if purchases:
        supabase.table("purchases").upsert([
            {"id": row[0], "employee_id": row[1], "title": row[2], "amount": row[3], "comment": row[4], "status": row[5], "created_at": row[6]}
            for row in purchases
        ]).execute()
    print(f"Перенесено сотрудников: {len(employees)}")
    print(f"Перенесено покупок: {len(purchases)}")

if __name__ == "__main__":
    asyncio.run(main())
