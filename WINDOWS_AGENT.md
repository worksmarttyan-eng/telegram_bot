pywinauto>=0.6.8,<1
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

