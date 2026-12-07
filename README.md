# Агент-насмешник для рекламы

Запуск:
1. pip install -r requirements.txt
2. Скопируйте .env.example в .env, заполните значения (нужен пароль приложения, не основной пароль).
3. Linux/macOS: set -a; source .env; set +a; python agent.py
   Windows PowerShell: задайте переменные через $env:ИМЯ="значение", затем python agent.py

Режимы MODE: preview (только лог), draft (черновики в почте, по умолчанию), send (отправка).
Начните с preview, проверьте agent_log.csv, затем draft, и только потом send.
Папка черновиков у разных сервисов называется по-разному (Drafts, Черновики, [Gmail]/Drafts).
Агент отвечает только на категорию legit_ad и не трогает фишинг, банки, госорганы, no-reply.
