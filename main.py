"""
Paid Telegram channel bot with Razorpay autopay (UPI AutoPay / e-mandate / card).

Flow:
  /start        -> bot creates a Razorpay subscription and sends the payment link
  payment done  -> Razorpay webhook -> bot sends the private join link
  join request  -> bot approves only users with an active plan
  autopay renew -> expiry extended automatically
  expiry passed -> /cron removes the user and tells them how to renew
"""
import os, hmac, hashlib, json, time
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, Request, HTTPException, Header

# ---------- settings (set these in Render > Environment) ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]                  # from @BotFather
RZP_KEY_ID = os.environ["RZP_KEY_ID"]                # Razorpay API key id
RZP_KEY_SECRET = os.environ["RZP_KEY_SECRET"]        # Razorpay API key secret
RZP_PLAN_ID = os.environ["RZP_PLAN_ID"]              # plan_xxx from Razorpay
RZP_WEBHOOK_SECRET = os.environ["RZP_WEBHOOK_SECRET"]  # you choose it
DATABASE_URL = os.environ["DATABASE_URL"]            # Supabase session pooler URI
PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")    # e.g. https://mybot.onrender.com
TG_SECRET = os.environ["TG_SECRET"]                  # any random text, letters/numbers
CRON_KEY = os.environ["CRON_KEY"]                    # any random text
GRACE_HOURS = int(os.environ.get("GRACE_HOURS", "24"))  # extra time after each cycle

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
RZP = "https://api.razorpay.com/v1"
IST = timezone(timedelta(hours=5, minutes=30))


# ---------- database ----------
def db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)


def init_db():
    with db() as c:
        c.execute("""create table if not exists members(
            tg_id bigint primary key,
            name text,
            sub_id text,
            status text default 'new',      -- new / pending / paid / active / expired
            expires_at timestamptz)""")
        c.execute("create table if not exists settings(k text primary key, v text)")


def get_member(uid):
    with db() as c:
        return c.execute("select * from members where tg_id=%s", (uid,)).fetchone()


def get_setting(k):
    with db() as c:
        r = c.execute("select v from settings where k=%s", (k,)).fetchone()
    return r["v"] if r else None


def set_setting(k, v):
    with db() as c:
        if v is None:
            c.execute("delete from settings where k=%s", (k,))
        else:
            c.execute("insert into settings(k,v) values(%s,%s) "
                      "on conflict(k) do update set v=excluded.v", (k, v))


def now():
    return datetime.now(timezone.utc)


def is_active(m):
    return bool(m and m["expires_at"] and m["expires_at"] > now())


def fmt(dt):
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


# ---------- Telegram + Razorpay helpers ----------
async def tg(method, **params):
    async with httpx.AsyncClient(timeout=20) as h:
        r = await h.post(f"{TG}/{method}", json=params)
        return r.json()


async def say(uid, text, button=None):
    params = {"chat_id": uid, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True}
    if button:
        params["reply_markup"] = {"inline_keyboard": [[{"text": button[0], "url": button[1]}]]}
    return await tg("sendMessage", **params)


async def rzp(method, path, payload=None):
    async with httpx.AsyncClient(timeout=20, auth=(RZP_KEY_ID, RZP_KEY_SECRET)) as h:
        r = await h.request(method, f"{RZP}{path}", json=payload)
        return r.json()


def channel_id():
    v = os.environ.get("CHANNEL_ID") or get_setting("channel_id")
    return int(v) if v else None


async def join_link():
    link = get_setting("join_link")
    if link:
        return link
    r = await tg("createChatInviteLink", chat_id=channel_id(),
                 creates_join_request=True, name="Paid members")
    link = r["result"]["invite_link"]
    set_setting("join_link", link)
    return link


# ---------- app ----------
@asynccontextmanager
async def lifespan(app):
    init_db()
    await tg("setWebhook", url=f"{PUBLIC_URL}/tg", secret_token=TG_SECRET,
             allowed_updates=["message", "chat_join_request", "my_chat_member"])
    yield

app = FastAPI(lifespan=lifespan)


# ---------- website pages (needed for Razorpay website verification) ----------
from fastapi.responses import HTMLResponse

BIZ = os.environ.get("BUSINESS_NAME", "Nifty Ki Call")
OWNER = os.environ.get("CONTACT_NAME", "")
EMAIL = os.environ.get("CONTACT_EMAIL", "")
PHONE = os.environ.get("CONTACT_PHONE", "")
ADDRESS = os.environ.get("CONTACT_ADDRESS", "")
PRICE = os.environ.get("PRICE_TEXT", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "")


def page(title, body):
    nav = " · ".join(f'<a href="/{p}">{t}</a>' for p, t in [
        ("", "Home"), ("terms", "Terms & Conditions"), ("privacy", "Privacy Policy"),
        ("refunds", "Cancellation & Refunds"), ("shipping", "Shipping Policy"), ("contact", "Contact Us")])
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} – {BIZ}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:auto;padding:24px;line-height:1.6;color:#222}}
nav{{font-size:14px;margin-bottom:24px}}a{{color:#0a58ca}}h1{{font-size:26px}}
.btn{{display:inline-block;background:#0a58ca;color:#fff;padding:12px 20px;border-radius:8px;text-decoration:none}}
footer{{margin-top:40px;font-size:13px;color:#666}}</style></head><body>
<nav>{nav}</nav><h1>{title}</h1>{body}
<footer>© {datetime.now().year} {BIZ}. {ADDRESS}</footer></body></html>""")


@app.get("/")
def home():
    bot = f'<p><a class="btn" href="https://t.me/{BOT_USERNAME}">Subscribe on Telegram</a></p>' if BOT_USERNAME else ""
    price = f"<p><b>Price:</b> {PRICE}</p>" if PRICE else ""
    return page(BIZ, f"""<p>{BIZ} is a monthly membership that gives access to a private Telegram
channel with market content and updates.</p>{price}
<p>Payment is collected securely through Razorpay with optional autopay (UPI AutoPay, card or e-mandate).
Access is delivered instantly on Telegram after payment, and you can cancel anytime.</p>{bot}
<p><small>Trading in securities and derivatives involves risk. Past performance does not guarantee future results.</small></p>""")


@app.get("/terms")
def terms():
    return page("Terms & Conditions", f"""
<p>These terms apply to the {BIZ} membership operated by {OWNER}.</p>
<ul>
<li>The membership gives access to a private Telegram channel for the period you have paid for.</li>
<li>Access is personal. Sharing the channel or its content with others may lead to removal without refund.</li>
<li>Subscriptions renew automatically through autopay until you cancel. You can cancel anytime by sending /cancel to our Telegram bot.</li>
<li>If a renewal payment fails, access ends when your paid period ends.</li>
<li>Content is for information and education. Trading involves risk of loss and you are responsible for your own decisions.</li>
<li>We may update these terms; the latest version is always on this page.</li>
<li>These terms are governed by the laws of India, with courts in Jaipur, Rajasthan having jurisdiction.</li>
</ul>""")


@app.get("/privacy")
def privacy():
    return page("Privacy Policy", f"""
<p>We collect only what is needed to run the membership:</p>
<ul>
<li>Your Telegram user ID and name, to give and remove channel access.</li>
<li>Payment details are handled by Razorpay. We do not store card, UPI or bank details.</li>
<li>Your email or phone number if you give it during payment, to send payment updates.</li>
</ul>
<p>We do not sell or share your data with anyone except our payment processor (Razorpay) and as required by law.
To have your data deleted, contact us at {EMAIL}.</p>""")


@app.get("/refunds")
def refunds():
    return page("Cancellation & Refunds", f"""
<ul>
<li>You can cancel autopay anytime by sending /cancel to our Telegram bot or emailing {EMAIL}. No further payments will be taken.</li>
<li>After cancelling, you keep access until the end of the period you have already paid for.</li>
<li>As this is a digital service delivered instantly, payments are generally not refundable once access is given.</li>
<li>If you were charged twice or charged after cancelling, email us within 7 days and we will refund the extra amount to the original payment method within 5–7 working days.</li>
</ul>""")


@app.get("/shipping")
def shipping():
    return page("Shipping Policy", """
<p>This is a digital service. Nothing is shipped physically.</p>
<p>Access is delivered instantly: right after payment, our Telegram bot sends you a link to join the private channel.
If you don't receive it within 30 minutes, contact us.</p>""")


@app.get("/contact")
def contact():
    return page("Contact Us", f"""
<p><b>Name:</b> {OWNER}<br><b>Email:</b> <a href="mailto:{EMAIL}">{EMAIL}</a><br>
<b>Phone:</b> {PHONE}<br><b>Address:</b> {ADDRESS}</p>
<p>We usually reply within 24 hours.</p>""")


# ---------- Telegram updates ----------
@app.post("/tg")
async def telegram(req: Request, x_telegram_bot_api_secret_token: str = Header(None)):
    if x_telegram_bot_api_secret_token != TG_SECRET:
        raise HTTPException(403)
    u = await req.json()

    # Bot was made admin of your channel -> remember the channel automatically
    if "my_chat_member" in u:
        cm = u["my_chat_member"]
        chat = cm["chat"]
        if chat["type"] in ("channel", "supergroup") and \
                cm["new_chat_member"]["status"] == "administrator":
            set_setting("channel_id", str(chat["id"]))
            set_setting("join_link", None)
            await say(cm["from"]["id"], f"✅ Bot connected to <b>{chat.get('title', '')}</b>.")
        return {"ok": True}

    # Someone tapped the join link -> approve only paid users
    if "chat_join_request" in u:
        jr = u["chat_join_request"]
        uid = jr["from"]["id"]
        m = get_member(uid)
        if is_active(m):
            await tg("approveChatJoinRequest", chat_id=jr["chat"]["id"], user_id=uid)
            with db() as c:
                c.execute("update members set status='active' where tg_id=%s", (uid,))
        else:
            await tg("declineChatJoinRequest", chat_id=jr["chat"]["id"], user_id=uid)
            await say(uid, "You don't have an active plan. Send /start to subscribe.")
        return {"ok": True}

    msg = u.get("message")
    if not msg or "text" not in msg or msg["chat"]["type"] != "private":
        return {"ok": True}
    uid = msg["from"]["id"]
    name = msg["from"].get("first_name", "")
    text = msg["text"].strip().lower()

    if text.startswith("/start"):
        await cmd_start(uid, name)
    elif text.startswith("/status"):
        m = get_member(uid)
        if is_active(m):
            await say(uid, f"✅ Active till <b>{fmt(m['expires_at'])}</b> (renews by autopay).")
        else:
            await say(uid, "No active plan. Send /start to subscribe.")
    elif text.startswith("/cancel"):
        m = get_member(uid)
        if m and m["sub_id"]:
            await rzp("POST", f"/subscriptions/{m['sub_id']}/cancel",
                      {"cancel_at_cycle_end": 0})
            extra = f" You keep access till {fmt(m['expires_at'])}." if is_active(m) else ""
            await say(uid, "Autopay cancelled. No more charges." + extra)
        else:
            await say(uid, "You don't have a subscription.")
    else:
        await say(uid, "/start – subscribe\n/status – check your plan\n/cancel – stop autopay")
    return {"ok": True}


async def cmd_start(uid, name):
    if not channel_id():
        await say(uid, "Bot is not set up yet. Add it as admin to the channel first.")
        return
    m = get_member(uid)
    if is_active(m):
        await say(uid, f"✅ You're already subscribed till {fmt(m['expires_at'])}.",
                  ("Join channel", await join_link()))
        return

    # Reuse an unpaid link if the user already has one
    if m and m["sub_id"] and m["status"] == "pending":
        sub = await rzp("GET", f"/subscriptions/{m['sub_id']}")
        if sub.get("status") == "created" and sub.get("short_url"):
            await say(uid, "Complete your payment to get access 👇", ("Pay & set autopay", sub["short_url"]))
            return

    sub = await rzp("POST", "/subscriptions", {
        "plan_id": RZP_PLAN_ID,
        "total_count": 60,              # up to 60 billing cycles
        "customer_notify": 1,
        "notes": {"tg_id": str(uid), "name": name},
    })
    if "short_url" not in sub:
        await say(uid, "Payment link could not be created. Please try again later.")
        print("Razorpay error:", sub)
        return
    with db() as c:
        c.execute("""insert into members(tg_id, name, sub_id, status) values(%s,%s,%s,'pending')
                     on conflict(tg_id) do update set name=excluded.name,
                     sub_id=excluded.sub_id, status='pending'""", (uid, name, sub["id"]))
    await say(uid, "Tap below to pay and set up autopay. You'll get the channel link right after payment 👇",
              ("Pay & set autopay", sub["short_url"]))


# ---------- Razorpay webhook ----------
@app.post("/rzp")
async def razorpay(req: Request):
    body = await req.body()
    sig = req.headers.get("x-razorpay-signature", "")
    expected = hmac.new(RZP_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(400, "bad signature")

    ev = json.loads(body)
    event = ev.get("event", "")
    sub = ev.get("payload", {}).get("subscription", {}).get("entity")
    if not sub:
        return {"ok": True}
    notes = sub.get("notes") or {}
    if not isinstance(notes, dict) or not notes.get("tg_id"):
        return {"ok": True}
    uid = int(notes["tg_id"])

    if event == "subscription.charged" and sub.get("current_end"):
        new_exp = datetime.fromtimestamp(sub["current_end"], tz=timezone.utc) + timedelta(hours=GRACE_HOURS)
        old = get_member(uid)
        with db() as c:
            c.execute("""insert into members(tg_id, sub_id, status, expires_at) values(%s,%s,'paid',%s)
                         on conflict(tg_id) do update set sub_id=excluded.sub_id,
                         expires_at=greatest(coalesce(members.expires_at, excluded.expires_at), excluded.expires_at),
                         status=case when members.status='active' then 'active' else 'paid' end""",
                      (uid, sub["id"], new_exp))
        if old and old["status"] == "active":
            await say(uid, f"🔁 Renewed! Access till <b>{fmt(new_exp)}</b>.")
        else:
            await say(uid, f"🎉 Payment received! Access till <b>{fmt(new_exp)}</b>.\n"
                           "Tap below and send a join request – it's approved automatically.",
                      ("Join channel", await join_link()))

    elif event == "subscription.halted":
        m = get_member(uid)
        when = f" Access ends {fmt(m['expires_at'])}." if is_active(m) else ""
        await say(uid, "⚠️ Autopay payment failed." + when + " Send /start to subscribe again.")

    return {"ok": True}


# ---------- expiry check (call every 10 min from cron-job.org) ----------
@app.get("/cron")
async def cron(key: str = ""):
    if key != CRON_KEY:
        raise HTTPException(403)
    with db() as c:
        rows = c.execute("""select tg_id, status from members
                            where status in ('paid','active') and expires_at < now()""").fetchall()
    removed = 0
    for r in rows:
        uid = r["tg_id"]
        if r["status"] == "active":
            await tg("banChatMember", chat_id=channel_id(), user_id=uid)
            await tg("unbanChatMember", chat_id=channel_id(), user_id=uid, only_if_banned=True)
            removed += 1
        with db() as c:
            c.execute("update members set status='expired' where tg_id=%s", (uid,))
        await say(uid, "Your plan has expired and you've been removed. Send /start to join again.")
        time.sleep(0.05)
    return {"ok": True, "removed": removed}
