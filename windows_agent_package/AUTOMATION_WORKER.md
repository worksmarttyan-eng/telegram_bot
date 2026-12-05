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
$env:OWNER_ID = "<owner-telegram-id>"
```

После успешной выдачи результата агент отправляет файл сотруднику и отдельное
уведомление владельцу. `OWNER_ID` можно заменить на `TELEGRAM_OWNER_ID`.

Установка и тест одного задания:

```powershell
py -3.13 -m pip install -r .\windows_agent_requirements.txt
py -3.13 .\automation_worker.py --once
```

После проверки интерфейса постоянный режим запускается без `--once`.
`--run-task` включает полный цикл: запуск задания, копирование результата из
буфера VKAccountsManager, сохранение TXT и отправку результата сотруднику.

Для старой заявки без сохранённой ссылки можно указать локальный файл вручную:

```powershell
py -3.13 .\automation_worker.py --force-order ID_ЗАКАЗА --file "C:\путь\к\файлу.txt"
```

Для полного теста добавьте `--run-task`:

```powershell
py -3.13 .\automation_worker.py --force-order ID_ЗАКАЗА --file "C:\путь\к\файлу.txt" --run-task
```

Если конкретный Windows-диалог не позволяет агенту выбрать файл
автоматически, используйте ручную помощь. Агент откроет правильное меню и
будет ждать, пока вы выберете файл и нажмёте «Открыть»:

```powershell
py -3.13 .\automation_worker.py --force-order ID_ЗАКАЗА --file "C:\путь\к\файлу.txt" --manual-file --run-task
```
