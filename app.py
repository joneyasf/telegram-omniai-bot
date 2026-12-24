#!/usr/bin/env python3
"""
بوت تيلجرام لشات جي بي تي — نسخة Webhook للاستضافة المجانية
--------------------------------------------------------------
مناسبة لاستضافة Render المجانية لأنها بتشتغل كـ Web Service:
تيلجرام بيبعت كل رسالة جديدة على رابطك، والبوت يرد على طول.
مش محتاج برنامج شغال طول الوقت.

الإعدادات من متغيرات البيئة فقط (مفيش أي مفاتيح في الكود):
    TELEGRAM_BOT_TOKEN   توكن البوت من BotFather (إلزامي)
    OMNIAI_API_KEY       مفتاح OmniAI API (إلزامي)
    WEBHOOK_SECRET       كلمة سر من اختيارك في رابط الـwebhook (إلزامي)
    OMNIAI_MODEL         اختياري، الافتراضي gpt-6.3-astra
    OMNIAI_BASE_URL      اختياري، الافتراضي https://sub.omniai.cc/v1

رابط الـwebhook بيكون:
    https://<اسم-الخدمة>.onrender.com/webhook/<WEBHOOK_SECRET>
"""

import hmac
import os
import sys
import time
from collections import defaultdict, deque

import requests
from flask import Flask, abort, jsonify, request

app = Flask(__name__)

# ---------------------------------------------------------------------------
# الإعدادات (من متغيرات البيئة)
# ---------------------------------------------------------------------------

def _clean(value):
    return value.strip().strip('"').strip("'").strip()

TELEGRAM_BOT_TOKEN = _clean(os.environ.get("TELEGRAM_BOT_TOKEN", ""))
OMNIAI_API_KEY = _clean(os.environ.get("OMNIAI_API_KEY", ""))
WEBHOOK_SECRET = _clean(os.environ.get("WEBHOOK_SECRET", ""))
OMNIAI_MODEL = os.environ.get("OMNIAI_MODEL", "gpt-6.3-astra").strip() or "gpt-6.3-astra"
OMNIAI_BASE_URL = os.environ.get("OMNIAI_BASE_URL", "https://sub.omniai.cc/v1").rstrip("/")

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
OMNIAI_API_URL = f"{OMNIAI_BASE_URL}/responses"

# User-Agent متصفح عشان Cloudflare قدام OmniAI ما يحجبش الطلبات
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SYSTEM_PROMPT = (
    "أنت مساعد ذكي ودود على تيلجرام. "
    "رد بنفس لغة المستخدم، وبشكل واضح ومختصر على قد ما تقدر، "
    "ومن غير إطالة ملهاش لازمة."
)

MAX_HISTORY_MESSAGES = 20      # آخر 20 رسالة (رايح جاي) لكل مستخدم
TELEGRAM_MESSAGE_LIMIT = 4096  # أقصى طول لرسالة تيلجرام الواحدة

# ذاكرة المحادثة في الذاكرة: user_id -> deque
# ملحوظة: الذاكرة دي بتتصفر لو الموقع عمل Reload أو إعادة تشغيل، وده عادي.
histories = defaultdict(lambda: deque(maxlen=MAX_HISTORY_MESSAGES))


# ---------------------------------------------------------------------------
# دوال تيلجرام
# ---------------------------------------------------------------------------

def telegram_call(method, payload=None, timeout=30):
    """نداء Telegram Bot API. بيرجع result أو None عند الخطأ."""
    try:
        response = requests.post(
            f"{TELEGRAM_API}/{method}",
            json=payload or {},
            timeout=timeout,
        )
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"[telegram] {method} failed: {exc}", file=sys.stderr)
        return None

    if not data.get("ok"):
        print(f"[telegram] {method} error: {data}", file=sys.stderr)
        return None
    return data.get("result")


def split_message(text, limit=TELEGRAM_MESSAGE_LIMIT):
    """تقسيم نص طويل لأجزاء لا تتعدى حد تيلجرام."""
    if len(text) <= limit:
        return [text]

    parts = []
    while text:
        if len(text) <= limit:
            parts.append(text)
            break
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return [p for p in parts if p]


def send_message(chat_id, text):
    result = None
    for part in split_message(text):
        result = telegram_call("sendMessage", {"chat_id": chat_id, "text": part})
    return result


def edit_message(chat_id, message_id, text):
    if message_id is None or not text:
        return
    telegram_call("editMessageText", {
        "chat_id": chat_id, "message_id": message_id,
        "text": text[:TELEGRAM_MESSAGE_LIMIT],
    })


def send_typing(chat_id):
    telegram_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})


# ---------------------------------------------------------------------------
# دالة OmniAI (Responses API)
# ---------------------------------------------------------------------------

def ask_omniai(user_id, user_text, chat_id):
    """بث الرد من OmniAI وتحديث رسالة تيلجرام أول بأول عشان الرد يبان بسرعة."""
    import json as _json

    history = histories[user_id]
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_text})

    placeholder = send_message(chat_id, "⏳ بفكر...")
    message_id = (placeholder or {}).get("message_id")

    def fail(text):
        if message_id is not None:
            edit_message(chat_id, message_id, text)
        else:
            send_message(chat_id, text)

    reply = ""
    last_error = ""
    for attempt in range(4):
        try:
            response = requests.post(
                OMNIAI_API_URL,
                headers={
                    "Authorization": f"Bearer {OMNIAI_API_KEY}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    "User-Agent": BROWSER_USER_AGENT,
                },
                json={"model": OMNIAI_MODEL, "input": messages, "stream": True},
                timeout=55,
                stream=True,
            )
        except requests.RequestException as exc:
            print(f"[omniai] request failed: {exc}", file=sys.stderr)
            fail("معلش، حصلت مشكلة في الاتصال. جرّب تبعت رسالتك تاني كمان شوية.")
            return

        print(f"[omniai] attempt {attempt + 1} HTTP {response.status_code}",
              file=sys.stderr)

        if response.status_code != 200:
            body = response.text[:300]
            print(f"[omniai] error body: {body}", file=sys.stderr)
            status = response.status_code
            response.close()
            if status in (429, 500, 502, 503, 504) and attempt < 3:
                edit_message(chat_id, message_id, "⏳ الخدمة زحمة، بحاول تاني...")
                time.sleep(5 * (attempt + 1))
                continue
            if status in (401, 403):
                fail(f"في مشكلة في مفتاح OmniAI API (كود {status}). "
                     "اتأكد إن OMNIAI_API_KEY صح.")
            elif status == 429:
                fail("الخدمة زحمة دلوقتي. استنى دقيقة وابعت رسالتك تاني.")
            else:
                fail(f"معلش، خدمة الذكاء الاصطناعي ردت بخطأ (كود {status}). "
                     "جرّب تاني كمان شوية.")
            return

        # مهم: فك ترميز UTF-8 بنفسنا، لأن requests بيخمّن ترميز غلط للعربي
        response.encoding = "utf-8"
        reply = ""
        stream_error = ""
        last_edit = 0.0
        last_shown = ""
        try:
            for raw_bytes in response.iter_lines(decode_unicode=False):
                raw = (raw_bytes.decode("utf-8", "replace")
                       if isinstance(raw_bytes, (bytes, bytearray)) else raw_bytes)
                if not raw or not raw.startswith("data:"):
                    continue
                data = raw[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = _json.loads(data)
                except ValueError:
                    continue
                etype = event.get("type")
                if etype == "response.output_text.delta":
                    reply += event.get("delta") or ""
                    now = time.time()
                    shown = reply.strip()
                    if (shown and shown != last_shown
                            and now - last_edit >= 1.2
                            and len(shown) <= TELEGRAM_MESSAGE_LIMIT):
                        edit_message(chat_id, message_id, shown + " ▌")
                        last_shown = shown
                        last_edit = now
                elif etype in ("response.failed", "error"):
                    err = (event.get("response") or {}).get("error") or event.get("error") or {}
                    stream_error = str(err.get("code") or err.get("message") or etype)
                    print(f"[omniai] stream error: {stream_error}", file=sys.stderr)
                elif etype == "response.completed" and not reply.strip():
                    for item in (event.get("response") or {}).get("output") or []:
                        for block in item.get("content") or []:
                            if block.get("text"):
                                reply += block["text"]
        except requests.RequestException as exc:
            print(f"[omniai] stream failed: {exc}", file=sys.stderr)
            stream_error = "connection"
        finally:
            response.close()

        if reply.strip():
            break

        # الرد فاضي: غالبًا زحمة عند OmniAI (بيبعت response.failed جوه البث)
        last_error = stream_error
        if attempt < 3:
            edit_message(chat_id, message_id, "⏳ الخدمة زحمة، بحاول تاني...")
            time.sleep(5 * (attempt + 1))
            continue

    reply = reply.strip()
    if not reply:
        print(f"[omniai] empty reply, last_error={last_error}", file=sys.stderr)
        fail("الخدمة زحمة دلوقتي ومش بترد. استنى دقيقة وابعت رسالتك تاني.")
        return

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})

    parts = split_message(reply)
    if message_id is not None:
        edit_message(chat_id, message_id, parts[0])
        for part in parts[1:]:
            send_message(chat_id, part)
    else:
        send_message(chat_id, reply)

# ---------------------------------------------------------------------------
# تلخيص الملفات والمحاضرات (PDF / Word / نص)
# ---------------------------------------------------------------------------

def _omniai_text(prompt, max_attempts=4):
    """نداء OmniAI بدون بث، مع إعادة محاولة عند الزحمة. يرجع النص أو ''."""
    for attempt in range(max_attempts):
        try:
            response = requests.post(
                OMNIAI_API_URL,
                headers={
                    "Authorization": f"Bearer {OMNIAI_API_KEY}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": BROWSER_USER_AGENT,
                },
                json={"model": OMNIAI_MODEL,
                      "input": [{"role": "user", "content": prompt}]},
                timeout=55,
            )
        except requests.RequestException as exc:
            print(f"[omniai] doc request failed: {exc}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
            continue
        if response.status_code == 200:
            try:
                data = response.json()
                reply = (data.get("output_text") or "").strip()
                if not reply:
                    parts = []
                    for item in data.get("output") or []:
                        for block in item.get("content") or []:
                            if block.get("text"):
                                parts.append(block["text"])
                    reply = "".join(parts).strip()
                if reply:
                    return reply
            except ValueError:
                pass
        print(f"[omniai] doc HTTP {response.status_code}: {response.text[:200]}",
              file=sys.stderr)
        if response.status_code in (429, 500, 502, 503, 504):
            time.sleep(5 * (attempt + 1))
            continue
        break
    return ""


def _extract_text(file_bytes, file_name, mime_type):
    name = (file_name or "").lower()
    if name.endswith(".pdf") or mime_type == "application/pdf":
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(file_bytes))
        pages = []
        for page in reader.pages[:80]:
            try:
                pages.append(page.extract_text() or "")
            except Exception:
                continue
        return "\n".join(pages).strip()
    if name.endswith(".docx"):
        import io
        import re as _re
        import zipfile
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", "replace")
        xml = _re.sub(r"</w:p>", "\n", xml)
        xml = _re.sub(r"<[^>]+>", "", xml)
        return xml.strip()
    if name.endswith((".txt", ".md")) or (mime_type or "").startswith("text/"):
        for encoding in ("utf-8", "cp1256", "latin-1"):
            try:
                return file_bytes.decode(encoding).strip()
            except UnicodeDecodeError:
                continue
    return ""


def handle_document(message, chat_id, user_id):
    document = message.get("document") or {}
    file_id = document.get("file_id")
    file_name = document.get("file_name") or "ملف"
    mime_type = document.get("mime_type") or ""
    caption = (message.get("caption") or "").strip()
    size = document.get("file_size") or 0

    if size > 15 * 1024 * 1024:
        send_message(chat_id, "الملف كبير أوي (أكتر من 15 ميجا). ابعت نسخة أصغر أو قسمه أجزاء.")
        return

    placeholder = send_message(chat_id, f"📄 وصلني «{file_name}»، بقراه دلوقتي...")
    message_id = (placeholder or {}).get("message_id")

    def update(text):
        if message_id is not None:
            edit_message(chat_id, message_id, text)
        else:
            send_message(chat_id, text)

    info = telegram_call("getFile", {"file_id": file_id})
    file_path = (info or {}).get("file_path")
    if not file_path:
        update("معلش، ما عرفتش أنزّل الملف من تيلجرام. جرّب تبعته تاني.")
        return
    try:
        download = requests.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}",
            timeout=55)
        download.raise_for_status()
        file_bytes = download.content
    except requests.RequestException as exc:
        print(f"[bot] download failed: {exc}", file=sys.stderr)
        update("معلش، حصلت مشكلة وأنا بنزّل الملف. جرّب تاني.")
        return

    try:
        text = _extract_text(file_bytes, file_name, mime_type)
    except Exception as exc:
        print(f"[bot] extract failed: {exc}", file=sys.stderr)
        text = ""
    if len(text) < 50:
        update("ما عرفتش أقرأ نص من الملف ده. لو هو PDF صور (سكانر) مش هيتقرأ، "
               "جرّب PDF فيه نص أو ملف Word أو TXT.")
        return

    instruction = caption or "لخّص المحاضرة/الملف ده تلخيص واضح ومنظم"
    chunks = [text[i:i + 12000] for i in range(0, len(text), 12000)][:6]
    summaries = []
    for index, chunk in enumerate(chunks, 1):
        if len(chunks) > 1:
            update(f"📄 بقرأ الملف... الجزء {index} من {len(chunks)}")
        prompt = (
            f"{instruction}\n\n"
            "اعمل ملخص منظم بالعربي: العناوين الرئيسية، أهم النقاط، "
            "التعريفات والقوانين المهمة إن وجدت، وأسئلة محتملة على المحتوى في الآخر.\n\n"
            f"النص:\n{chunk}"
        )
        part = _omniai_text(prompt)
        if part:
            summaries.append(part)

    if not summaries:
        update("الخدمة زحمة دلوقتي ومش بترد. استنى دقيقة وابعت الملف تاني.")
        return

    if len(summaries) == 1:
        final = summaries[0]
    else:
        update("📄 بجمع الملخص النهائي...")
        combined = _omniai_text(
            f"{instruction}\n\nدي ملخصات أجزاء ملف واحد، ادمجها في ملخص نهائي واحد "
            "منظم بالعربي من غير تكرار، مع أهم النقاط والتعريفات وأسئلة محتملة:\n\n"
            + "\n\n---\n\n".join(summaries))
        final = combined or "\n\n".join(summaries)

    histories[user_id].append({"role": "user", "content": f"[ملف: {file_name}] {instruction}"})
    histories[user_id].append({"role": "assistant", "content": final[:3000]})

    parts = split_message(final)
    if message_id is not None:
        edit_message(chat_id, message_id, parts[0])
        for part in parts[1:]:
            send_message(chat_id, part)
    else:
        send_message(chat_id, final)


# ---------------------------------------------------------------------------
# معالجة الرسائل
# ---------------------------------------------------------------------------

WELCOME_TEXT = (
    "أهلًا بيك 👋 أنا بوت شات جي بي تي على تيلجرام.\n"
    "ابعت لي أي سؤال أو رسالة وهرد عليك على طول، "
    "وفاكر آخر كلامنا عشان المحادثة تبقى متصلة.\n"
    "وتقدر تبعت لي ملف محاضرة PDF أو Word أو TXT وألخصهولك، "
    "واكتب معاه طلبك لو عايز حاجة معينة.\n\n"
    "الأوامر:\n"
    "/start — رسالة الترحيب دي\n"
    "/reset — مسح ذاكرة المحادثة والبدء من جديد"
)


def handle_message(message):
    chat_id = message.get("chat", {}).get("id")
    user_id = message.get("from", {}).get("id", chat_id)
    text = (message.get("text") or "").strip()

    if chat_id is None:
        return

    if message.get("document"):
        send_typing(chat_id)
        handle_document(message, chat_id, user_id)
        return

    if not text:
        send_message(chat_id, "ابعت لي سؤالك كتابة 📝 أو ابعت ملف محاضرة PDF/Word/TXT وألخصهولك.")
        return

    command = text.split()[0].split("@")[0].lower()

    if command == "/start":
        send_message(chat_id, WELCOME_TEXT)
        return

    if command == "/reset":
        histories.pop(user_id, None)
        send_message(chat_id, "تم مسح ذاكرة المحادثة ✅ نبدأ من جديد، ابعت سؤالك.")
        return

    send_typing(chat_id)
    ask_omniai(user_id, text, chat_id)


# ---------------------------------------------------------------------------
# صفحات الويب
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    """صفحة بسيطة للتأكد إن الموقع شغال."""
    missing = [
        name for name, value in [
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("OMNIAI_API_KEY", OMNIAI_API_KEY),
            ("WEBHOOK_SECRET", WEBHOOK_SECRET),
        ] if not value
    ]
    if missing:
        return (
            "الموقع شغال، بس لسه ناقص إعدادات: " + ", ".join(missing)
            + " — شوف ملف README لطريقة تظبيطها في متغيرات البيئة على Render.",
            200,
            {"Content-Type": "text/plain; charset=utf-8"},
        )
    return (
        "البوت شغال ✅ ابعت رسالة للبوت على تيلجرام وجرّب.",
        200,
        {"Content-Type": "text/plain; charset=utf-8"},
    )


@app.route("/webhook/<secret>", methods=["POST"])
def webhook(secret):
    """استقبال تحديثات تيلجرام. الكلمة السرية في الرابط بتمنع أي حد غريب."""
    if not WEBHOOK_SECRET or not hmac.compare_digest(secret, WEBHOOK_SECRET):
        abort(404)

    update = request.get_json(silent=True) or {}
    message = update.get("message") or update.get("edited_message")
    if message:
        try:
            handle_message(message)
        except Exception as exc:  # ما نرجعش خطأ لتيلجرام عشان ما يعيدش الإرسال
            print(f"[bot] error handling update: {exc}", file=sys.stderr)
    return jsonify({"ok": True})


if __name__ == "__main__":
    # للتجربة المحلية بس؛ على Render بيشتغل بـ gunicorn flask_app:app
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
