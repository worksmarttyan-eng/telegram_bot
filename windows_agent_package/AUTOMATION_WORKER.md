# Очередь Windows-агента

Заявка записывается в очередь сразу после успешной покупки в любое время.
Агент забирает задания из `automation_orders` только в окне обработки
15:00–23:59 по Europe/Kyiv. Вне этого окна он продолжает работать и ждёт.
Первый запуск безопасный: он скачивает файл,
открывает нужную задачу и вставляет файл в VKAccountsManager, но не запускает
само задание автоматически.

В PowerShell задайте переменные окружения:

```powershell
$env:SUPABASE_URL = "https://<project>.supabase.co"
$env:SUPABASE_SERVICE_KEY = "<service-role-key>"
$env:TELEGRAM_BOT_TOKEN = "<bot-token>"
```

Установка и тест одного задания:

```powershell
py -3.13 -m pip install -r .\windows_agent_requirements.txt
py -3.13 .\automation_worker.py --once
```

После проверки интерфейса постоянный режим запускается без `--once`.
`--run-task` пока намеренно не используется: запуск задания будет включён
после подтверждения первого импорта на реальном окне программы.

Для старой заявки без сохранённой ссылки можно указать локальный файл вручную:

```powershell
py -3.13 .\automation_worker.py --force-order ID_ЗАКАЗА --file "C:\путь\к\файлу.txt"
```
