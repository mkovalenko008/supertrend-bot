#!/usr/bin/env python3
"""Запускается на своём компьютере: кладёт токен и ID чата в GitHub Secrets и шлёт тест."""
import getpass, json, re, subprocess, sys, time, urllib.request
REPO = "mkovalenko008/supertrend-bot"

clip = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout.strip() if sys.platform == "darwin" else ""
if re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", clip):
    token = clip; print("Токен взят из буфера обмена.")
else:
    token = getpass.getpass("Токен от @BotFather (ввод скрыт): ").strip()
if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", token):
    sys.exit("Это не похоже на токен. Запустите ещё раз.")
def tg(method):
    try:
        return json.load(urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", timeout=40))["result"]
    except Exception as e:
        sys.exit(f"Ошибка Telegram ({type(e).__name__} {getattr(e, 'code', '')}).")

name = tg("getMe")["username"]
print(f"Откройте https://t.me/{name} (@{name}) и отправьте ему /start. Жду до 2 минут...", flush=True)
chats, end = [], time.time() + 120
while not chats and time.time() < end:
    chats = [u["message"]["chat"] for u in tg("getUpdates?timeout=20")
             if "message" in u and u["message"]["chat"]["type"] == "private"]
if not chats:
    sys.exit(f"Сообщение для @{name} так и не пришло. Запустите команду ещё раз.")
for name, value in (("TELEGRAM_TOKEN", token), ("TELEGRAM_CHAT_ID", str(chats[-1]["id"]))):
    subprocess.run(["gh", "secret", "set", name, "-R", REPO], input=value, text=True, check=True)
subprocess.run(["gh", "workflow", "run", "bot.yml", "-R", REPO, "-f", "mode=test"], check=True)
print("Секреты сохранены, тестовое сообщение придёт в Telegram в течение пары минут.")
