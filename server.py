#!/usr/bin/env python3
"""
Локальный / production-бэкенд для заявок с сайта.
Принимает POST /api/lead и отправляет сообщение в Telegram.
Токен и chat_id берутся только из переменных окружения / файла .env.
"""

from __future__ import annotations

import os
import re
import time
import html
import logging
from collections import defaultdict, deque
from pathlib import Path

from flask import Flask, request, jsonify
from flask_cors import CORS

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

import urllib.request
import json

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("lead-server")

app = Flask(__name__)
# CORS нужен, если сайт открыт с другого origin, чем API
CORS(app, resources={r"/api/*": {"origins": os.getenv("CORS_ORIGINS", "*")}})

BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
PORT = int(os.getenv("PORT") or "3000")

# Простой rate-limit: не больше N заявок с одного IP за окно
RATE_LIMIT = int(os.getenv("RATE_LIMIT") or "8")
RATE_WINDOW_SEC = int(os.getenv("RATE_WINDOW_SEC") or "600")
_hits: dict[str, deque] = defaultdict(deque)

ALLOWED_INTERESTS = {
    "",
    "Подбор автомобиля под ключ",
    "Эксперт на день",
    "Консультация",
}

PHONE_RE = re.compile(r"^\d{11}$")
NAME_RE = re.compile(r"^[\w\s\-'.]{2,80}$", re.UNICODE)


def client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def rate_limited(ip: str) -> bool:
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW_SEC:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("8") and len(digits) == 11:
        digits = "7" + digits[1:]
    return digits


def validate_payload(data: dict) -> tuple[dict | None, str | None]:
    if not isinstance(data, dict):
        return None, "Некорректное тело запроса"

    # honeypot: скрытое поле, боты часто заполняют
    if (data.get("website") or data.get("company") or "").strip():
        return None, "rejected"

    name = (data.get("name") or "").strip()
    phone_raw = data.get("phone") or ""
    interest = (data.get("interest") or "").strip()

    if not NAME_RE.match(name):
        return None, "Укажите корректное имя (2–80 символов)"

    digits = normalize_phone(phone_raw)
    if not PHONE_RE.match(digits) or not digits.startswith("7"):
        return None, "Укажите корректный номер телефона"

    if interest not in ALLOWED_INTERESTS:
        return None, "Некорректная услуга"

    return {
        "name": name,
        "phone": digits,
        "phone_display": f"+{digits[0]} ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}",
        "interest": interest or "Не указана",
    }, None


def send_telegram(text: str) -> tuple[bool, str]:
    if not BOT_TOKEN or not CHAT_ID or "your_" in BOT_TOKEN or "your_" in CHAT_ID:
        return False, "Сервер не настроен: задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env"

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                log.warning("Telegram API error: %s", data)
                return False, "Telegram отклонил сообщение"
            return True, "ok"
    except Exception as e:
        log.exception("Telegram request failed")
        return False, "Не удалось связаться с Telegram"


@app.post("/api/lead")
def api_lead():
    ip = client_ip()
    if rate_limited(ip):
        return jsonify({"ok": False, "error": "Слишком много заявок. Попробуйте позже."}), 429

    data = request.get_json(silent=True)
    if data is None and request.form:
        data = request.form.to_dict()

    parsed, err = validate_payload(data or {})
    if err == "rejected":
        # тихо принимаем honeypot, чтобы не учить ботов
        return jsonify({"ok": True})
    if err or not parsed:
        return jsonify({"ok": False, "error": err or "Ошибка валидации"}), 400

    text = (
        "<b>Новая заявка с сайта</b>\n\n"
        f"<b>Имя:</b> {html.escape(parsed['name'])}\n"
        f"<b>Телефон:</b> {html.escape(parsed['phone_display'])}\n"
        f"<b>Услуга:</b> {html.escape(parsed['interest'])}"
    )

    ok, msg = send_telegram(text)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 502

    log.info("Lead sent: interest=%s ip=%s", parsed["interest"], ip)
    return jsonify({"ok": True})


@app.get("/api/health")
def health():
    configured = bool(BOT_TOKEN and CHAT_ID and "your_" not in BOT_TOKEN)
    return jsonify({"ok": True, "telegram_configured": configured})


if __name__ == "__main__":
    if not BOT_TOKEN or not CHAT_ID:
        log.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID не заданы. Создайте .env из .env.example")
    app.run(host="0.0.0.0", port=PORT, debug=False)
