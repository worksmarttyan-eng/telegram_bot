# Первый запуск Windows-агента

Это безопасный диагностический этап. Он не загружает файл в VKAccountsManager,
не запускает задания и не удаляет строки.

В PowerShell на Windows:

```powershell
cd "C:\путь\к\папке"
py -m pip install -r windows_agent_requirements.txt
py .\windows_agent.py --test-file .\windows_agent_test.txt
```

Команда проверит, что программа запущена, и выведет элементы интерфейса,
которые доступны для автоматизации. Реальные пароли, cookies и VK-токены
агенту не нужны.


Для безопасной проверки красных строк установите обновлённые зависимости и запустите:

```powershell
py -3.13 -m pip install -r .\windows_agent_requirements.txt
py -3.13 .\red_rows_probe.py
```

Команда сохранит `red_rows_probe.png`, выведет координаты найденных красных
строк и не будет нажимать на элементы программы.
