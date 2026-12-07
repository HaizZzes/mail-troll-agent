#!/usr/bin/env python3
"""Агент: читает входящие, находит легальную рекламу и готовит ироничные ответы.
Режимы MODE: draft (по умолчанию, сохраняет черновик в IMAP), preview (только лог), send (отправка по SMTP).
"""
import os, re, json, time, base64, html, imaplib, smtplib, email, logging, csv
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import parseaddr, formatdate, make_msgid
from datetime import datetime
from openai import OpenAI

IMAP_HOST = os.environ["IMAP_HOST"]
SMTP_HOST = os.environ["SMTP_HOST"]
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
USER = os.environ["MAIL_USER"]
PASSWORD = os.environ["MAIL_APP_PASSWORD"]
MODE = os.getenv("MODE", "draft")
DRAFTS_FOLDER = os.getenv("DRAFTS_FOLDER", "")
MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "5"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "300"))
LOG_FILE = os.getenv("LOG_FILE", "agent_log.csv")
STATE_FILE = os.getenv("STATE_FILE", "processed.json")

client = OpenAI(api_key=os.environ["LLM_API_KEY"], base_url=os.getenv("LLM_BASE_URL") or None)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

BLOCK_SENDER = re.compile(r"(no-?reply|noreply|donotreply|mailer-daemon|postmaster)", re.I)
BLOCK_TOPIC = re.compile(
    r"\b(?:банк|налог|судеб|суд(?:а|у|ом|е|ы|ов)?\b|госуслуг|фнс|пристав|штраф|счет|счёт|оплат|договор|"
    r"иск(?:а|у|ом|е|и|ов)?\b|повестк|пароль|код подтвержден)", re.I)

CLASSIFY_PROMPT = """Классифицируй письмо. Верни JSON: {"category": "personal|legit_ad|phishing|official|other", "reason": "..."}.
legit_ad: массовая реклама или навязчивое предложение от реальной компании.
phishing: мошенничество, выманивание данных, подозрительные ссылки.
official: банки, госорганы, суды, налоговая, уведомления о платежах, безопасность аккаунта.
personal: письмо от человека, рабочая переписка. Сомневаешься — выбирай other."""

REPLY_PROMPT = """Ты отвечаешь на навязчивую рекламу остроумно и коротко.
Напиши ответ до 60 слов на русском: ирония и сарказм по поводу самого предложения.
Запрещено: оскорбления людей, угрозы, мат, личные данные, ссылки, согласие на что-либо, подпись с контактами.
Подпись только: «С уважением, автоответчик». Верни только текст письма."""

def load_state():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {"done": [], "day": "", "count": 0}

def save_state(s):
    json.dump(s, open(STATE_FILE, "w"))

def dec(v):
    return str(make_header(decode_header(v or "")))

def imap_utf7(s):
    out, buf = [], ""
    def flush():
        nonlocal buf
        if buf:
            b = base64.b64encode(buf.encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            out.append("&" + b + "-")
            buf = ""
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf += ch
    flush()
    return "".join(out)

def find_drafts(imap):
    if DRAFTS_FOLDER:
        return imap_utf7(DRAFTS_FOLDER)
    _, lines = imap.list()
    for raw in lines or []:
        s = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<fl>[^)]*)\) (?:"[^"]*"|NIL) (?P<n>.+)$', s)
        if m and "\\Drafts" in m.group("fl"):
            return m.group("n").strip().strip('"')
    return "Drafts"

def strip_html(h):
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", h)
    h = re.sub(r"<[^>]+>", " ", h)
    return re.sub(r"[ \t]+", " ", html.unescape(h)).strip()

def part_text(p):
    raw = p.get_payload(decode=True)
    return raw.decode(p.get_content_charset() or "utf-8", "ignore") if raw else ""

def body_text(msg):
    parts = list(msg.walk()) if msg.is_multipart() else [msg]
    for p in parts:
        if p.get_content_type() == "text/plain" and part_text(p).strip():
            return part_text(p)
    for p in parts:
        if p.get_content_type() == "text/html":
            return strip_html(part_text(p))
    return ""

def llm(system, user, json_mode=False):
    kw = {"response_format": {"type": "json_object"}} if json_mode else {}
    r = client.chat.completions.create(model=MODEL, temperature=0.9 if not json_mode else 0,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user[:6000]}], **kw)
    return r.choices[0].message.content.strip()

def log(row):
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new: w.writerow(["time", "from", "subject", "category", "action", "reply"])
        w.writerow(row)

def build_reply(orig, sender, subject, text):
    m = EmailMessage()
    m["From"], m["To"] = USER, sender
    m["Subject"] = subject if subject.lower().startswith("re:") else "Re: " + subject
    m["Date"], m["Message-ID"] = formatdate(localtime=True), make_msgid()
    if orig["Message-ID"]:
        m["In-Reply-To"] = m["References"] = orig["Message-ID"]
    m.set_content(text)
    return m

def process():
    st = load_state()
    today = datetime.now().strftime("%Y-%m-%d")
    if st["day"] != today:
        st["day"], st["count"] = today, 0
    imap = imaplib.IMAP4_SSL(IMAP_HOST)
    imap.login(USER, PASSWORD)
    imap.select("INBOX")
    drafts = find_drafts(imap) if MODE == "draft" else None
    _, data = imap.search(None, "UNSEEN")
    for num in data[0].split():
        _, d = imap.fetch(num, "(BODY.PEEK[])")
        msg = email.message_from_bytes(d[0][1])
        mid = msg["Message-ID"] or num.decode()
        if mid in st["done"]:
            continue
        sender = parseaddr(msg["From"])[1]
        subject = dec(msg["Subject"])
        text = body_text(msg)
        if sender.lower() == USER.lower() or BLOCK_SENDER.search(sender) or BLOCK_TOPIC.search(subject):
            st["done"].append(mid)
            log([datetime.now(), sender, subject, "blocked", "skip", ""]); continue
        try:
            res = json.loads(llm(CLASSIFY_PROMPT, f"От: {sender}\nТема: {subject}\n\n{text}", True))
        except Exception as e:
            logging.warning("classify error, retry next cycle: %s", e); continue
        st["done"].append(mid)
        cat = res.get("category", "other")
        if cat != "legit_ad":
            log([datetime.now(), sender, subject, cat, "skip", ""]); continue
        if st["count"] >= DAILY_LIMIT:
            log([datetime.now(), sender, subject, cat, "limit", ""]); continue
        reply = llm(REPLY_PROMPT, f"Тема: {subject}\n\n{text}")
        if reply.strip().upper() == "SKIP":
            log([datetime.now(), sender, subject, cat, "skip", ""]); continue
        out = build_reply(msg, sender, subject, reply)
        if MODE == "send":
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as s:
                s.login(USER, PASSWORD); s.send_message(out)
        elif MODE == "draft":
            imap.append('"%s"' % drafts, "\\Draft", imaplib.Time2Internaldate(time.time()), out.as_bytes())
        st["count"] += 1
        log([datetime.now(), sender, subject, cat, MODE, reply])
        logging.info("%s -> %s", MODE, sender)
    st["done"] = st["done"][-2000:]
    save_state(st)
    imap.logout()

if __name__ == "__main__":
    while True:
        try:
            process()
        except Exception as e:
            logging.exception("cycle error: %s", e)
        time.sleep(POLL_SECONDS)
