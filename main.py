"""
Supermarket Voice Order Bot (Tamil + English)

Flow
1. Customer calls your Twilio number -> picks language (1 Tamil, 2 English).
2. Customer speaks the order: "rice 1 kg, gold winner 1 litre 2".
3. Bot parses it (Gemini if GEMINI_API_KEY set, else simple parser),
   repeats it back, saves it, and sends a text report to the owner's WhatsApp.
4. Owner replies on WhatsApp:
      12 ok          -> everything available
      12 no 2,3      -> items 2 and 3 are NOT available
5. Bot calls the customer back and tells (in their language) what is
   available / not available.
"""
import json
import os
import re
import sqlite3

from flask import Flask, Response, request
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse
from twilio.twiml.voice_response import Gather, VoiceResponse

app = Flask(__name__)

BASE_URL = os.environ["BASE_URL"].rstrip("/")  # public https URL (e.g. ngrok)
OWNER_WHATSAPP = os.environ["OWNER_WHATSAPP"]  # e.g. whatsapp:+919876543210
TWILIO_WHATSAPP = os.environ["TWILIO_WHATSAPP"]  # e.g. whatsapp:+14155238886
TWILIO_VOICE_NUMBER = os.environ.get("TWILIO_VOICE_NUMBER", "")  # optional: only for phone calls
SHOP_NAME = os.environ.get("SHOP_NAME", "Our Supermarket")
DB = os.environ.get("DB_PATH", "orders.db")

twilio = Client(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])

LANG = {
    "ta": {"stt": "ta-IN", "tts": "ta-IN", "voice": "Google.ta-IN-Standard-A"},
    "en": {"stt": "en-IN", "tts": "en-IN", "voice": "Google.en-IN-Standard-A"},
}

# ---------- Spoken messages ----------
T = {
    "ta": {
        "ask": "தயவுசெய்து உங்கள் பொருட்களின் பெயர் மற்றும் அளவைச் சொல்லுங்கள். உதாரணமாக, அரிசி ஒரு கிலோ, எண்ணெய் ஒரு லிட்டர்.",
        "heard": "நீங்கள் சொன்னது:",
        "confirm": "சரியா என்றால் ஒன்றை அழுத்தவும். மீண்டும் சொல்ல இரண்டை அழுத்தவும்.",
        "saved": "நன்றி! உங்கள் ஆர்டர் கடைக்கு அனுப்பப்பட்டது. கடை உரிமையாளர் பார்த்தபின் உங்களை மீண்டும் அழைப்போம்.",
        "saved_wa": "நன்றி! உங்கள் ஆர்டர் கடைக்கு அனுப்பப்பட்டது. கடை பார்த்தபின் இங்கேயே பதில் அனுப்புவோம்.",
        "confirm_web": "சரியா என்றால் 'ஆம்' என்று சொல்லுங்கள். மீண்டும் சொல்ல 'இல்லை' என்று சொல்லுங்கள்.",
        "saved_web": "நன்றி! உங்கள் ஆர்டர் கடைக்கு அனுப்பப்பட்டது. கடை பார்த்தபின் இந்தப் பக்கத்திலேயே பதில் சொல்வோம். தயவுசெய்து இந்தப் பக்கத்தை மூடாதீர்கள்.",
        "noinput": "மன்னிக்கவும், எனக்குக் கேட்கவில்லை.",
        "hello": "வணக்கம்! {shop} கடைக்கு வரவேற்கிறோம்.",
        "cb_hello": "வணக்கம்! {shop} கடையிலிருந்து அழைக்கிறோம். உங்கள் ஆர்டர் எண் {id}.",
        "cb_ok": "உங்கள் அனைத்து பொருட்களும் கிடைக்கின்றன.",
        "cb_avail": "கிடைக்கும் பொருட்கள்:",
        "cb_na": "மன்னிக்கவும், இந்த பொருட்கள் இப்போது கையிருப்பில் இல்லை:",
        "cb_bye": "நன்றி! மீண்டும் வருக.",
    },
    "en": {
        "ask": "Please say the items and quantity. For example, rice one kilo, oil one litre.",
        "heard": "I heard:",
        "confirm": "Press 1 to confirm, or 2 to say it again.",
        "saved": "Thank you! Your order has been sent to the shop. We will call you back shortly.",
        "saved_wa": "Thank you! Your order was sent to the shop. We will reply here shortly.",
        "confirm_web": "Say yes to confirm, or no to say it again.",
        "saved_web": "Thank you! Your order was sent to the shop. We will tell you the answer on this page. Please do not close it.",
        "noinput": "Sorry, I could not hear you.",
        "hello": "Welcome to {shop}.",
        "cb_hello": "Hello! This is {shop}. Your order number is {id}.",
        "cb_ok": "All your items are available.",
        "cb_avail": "Available items:",
        "cb_na": "Sorry, these items are out of stock:",
        "cb_bye": "Thank you! Please visit again.",
    },
}


# ---------- DB ----------
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT, lang TEXT, raw TEXT, items TEXT,
            unavailable TEXT DEFAULT '[]', status TEXT DEFAULT 'pending')"""
        )


init_db()


# ---------- Parsing ----------
def parse_order(text, lang):
    """Return list of {"name","qty"} from spoken text (Tamil/English/mixed)."""
    key = os.environ.get("GEMINI_API_KEY")
    if key:
        try:
            import urllib.request

            model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
            prompt = (
                "Extract grocery items from this speech-to-text of a customer "
                "phone order (Tamil, English or mixed; may contain recognition "
                "errors). Brand names like 'Gold Winner' stay as is. "
                "A trailing bare number after a unit (e.g. 'gold winner 1 litre 2') "
                "means the count of that pack. Reply ONLY with a JSON list: "
                '[{"name": "<English name>", "qty": "<quantity with unit>"}]\n\n'
                f"Speech: {text}"
            )
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode(),
                headers={"Content-Type": "application/json", "x-goog-api-key": key},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
            raw = data["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(raw[raw.index("["): raw.rindex("]") + 1])
        except Exception as e:  # fall back below
            detail = ""
            try:
                detail = e.read().decode()[:400]  # Google's error text
            except Exception:
                pass
            app.logger.warning("Gemini parse failed: %s %s", e, detail)
    # Fallback: split on commas / 'and' / Tamil 'மற்றும்'
    parts = re.split(r",|\band\b|மற்றும்|\n", text)
    return [{"name": p.strip(), "qty": ""} for p in parts if p.strip()]


def fmt_items(items):
    return ", ".join(f"{i['name']} {i['qty']}".strip() for i in items)


# ---------- Voice: incoming call ----------
@app.post("/voice/incoming")
def incoming():
    r = VoiceResponse()
    g = Gather(num_digits=1, action="/voice/language", timeout=6)
    g.say(T["ta"]["hello"].format(shop=SHOP_NAME) + " தமிழுக்கு ஒன்றை அழுத்தவும்.",
          language="ta-IN", voice=LANG["ta"]["voice"])
    g.say(f"For English, press 2.", language="en-IN", voice=LANG["en"]["voice"])
    r.append(g)
    r.redirect("/voice/incoming")
    return Response(str(r), mimetype="text/xml")


@app.post("/voice/language")
def language():
    lang = "en" if request.form.get("Digits") == "2" else "ta"
    return ask_order(lang)


def ask_order(lang, prefix=""):
    r = VoiceResponse()
    g = Gather(input="speech", language=LANG[lang]["stt"], speech_timeout="auto",
               action=f"/voice/order?lang={lang}", method="POST")
    g.say(prefix + T[lang]["ask"], language=LANG[lang]["tts"], voice=LANG[lang]["voice"])
    r.append(g)
    r.say(T[lang]["noinput"], language=LANG[lang]["tts"], voice=LANG[lang]["voice"])
    r.redirect(f"/voice/retry?lang={lang}")
    return Response(str(r), mimetype="text/xml")


@app.post("/voice/retry")
def retry():
    return ask_order(request.args.get("lang", "ta"))


@app.post("/voice/order")
def order():
    lang = request.args.get("lang", "ta")
    speech = request.form.get("SpeechResult", "").strip()
    if not speech:
        return ask_order(lang, T[lang]["noinput"] + " ")
    items = parse_order(speech, lang)
    if not items:
        return ask_order(lang, T[lang]["noinput"] + " ")
    with db() as c:
        cur = c.execute(
            "INSERT INTO orders(phone,lang,raw,items,status) VALUES(?,?,?,?, 'draft')",
            (request.form.get("From", ""), lang, speech, json.dumps(items, ensure_ascii=False)),
        )
        oid = cur.lastrowid
    r = VoiceResponse()
    g = Gather(num_digits=1, action=f"/voice/confirm?lang={lang}&oid={oid}", timeout=6)
    g.say(f"{T[lang]['heard']} {fmt_items(items)}. {T[lang]['confirm']}",
          language=LANG[lang]["tts"], voice=LANG[lang]["voice"])
    r.append(g)
    r.redirect(f"/voice/retry?lang={lang}")
    return Response(str(r), mimetype="text/xml")


@app.post("/voice/confirm")
def confirm():
    lang = request.args.get("lang", "ta")
    oid = int(request.args["oid"])
    if request.form.get("Digits") != "1":
        return ask_order(lang)
    with db() as c:
        c.execute("UPDATE orders SET status='pending' WHERE id=?", (oid,))
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    notify_owner(o)
    r = VoiceResponse()
    r.say(T[lang]["saved"], language=LANG[lang]["tts"], voice=LANG[lang]["voice"])
    r.hangup()
    return Response(str(r), mimetype="text/xml")


def notify_owner(o):
    items = json.loads(o["items"])
    lines = [f"🛒 New order #{o['id']}", f"📞 {o['phone'].replace('web:', '🌐 web call ')}  ({'Tamil' if o['lang']=='ta' else 'English'})", ""]
    lines += [f"{n}. {i['name']} {i['qty']}".strip() for n, i in enumerate(items, 1)]
    lines += [
        "",
        "Reply:",
        f"{o['id']} ok  → all available",
        f"{o['id']} no 2,3  → items 2 and 3 NOT available",
    ]
    content_sid = os.environ.get("TWILIO_CONTENT_SID")
    try:
        twilio.messages.create(from_=TWILIO_WHATSAPP, to=OWNER_WHATSAPP, body="\n".join(lines))
    except Exception as e:
        if not content_sid:
            raise
        # Sandbox refused free text: send the template as a "new order" ping.
        # The owner then sends "orders" to read the list (replies need no template).
        app.logger.warning("Free-text send failed (%s); sending template ping", e)
        twilio.messages.create(from_=TWILIO_WHATSAPP, to=OWNER_WHATSAPP, content_sid=content_sid)


# ---------- WhatsApp: owner reply ----------
def result_text(lang, oid, items, na):
    """Message telling the customer what is available / not available."""
    t = T[lang]
    na_names = {i["name"] for i in na}
    avail = [i for i in items if i["name"] not in na_names]
    parts = [t["cb_hello"].format(shop=SHOP_NAME, id=oid)]
    if not na:
        parts.append(t["cb_ok"])
    else:
        if avail:
            parts.append(f"{t['cb_avail']} {fmt_items(avail)}.")
        parts.append(f"{t['cb_na']} {fmt_items(na)}.")
    parts.append(t["cb_bye"])
    return " ".join(parts)


def customer_order(resp):
    """A customer sent their grocery list as a WhatsApp text."""
    text = request.form.get("Body", "").strip()
    sender = request.form.get("From", "")
    lang = "ta" if re.search(r"[஀-௿]", text) else "en"
    items = parse_order(text, lang) if text else []
    if not items:
        resp.message(T[lang]["ask"])
        return Response(str(resp), mimetype="text/xml")
    with db() as c:
        cur = c.execute(
            "INSERT INTO orders(phone,lang,raw,items,status) VALUES(?,?,?,?, 'pending')",
            (sender, lang, text, json.dumps(items, ensure_ascii=False)),
        )
        o = c.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
    notify_owner(o)
    resp.message(f"{T[lang]['heard']} {fmt_items(items)}\n{T[lang]['saved_wa']}")
    return Response(str(resp), mimetype="text/xml")


@app.post("/whatsapp/incoming")
def whatsapp():
    resp = MessagingResponse()
    if request.form.get("From") != OWNER_WHATSAPP:
        return customer_order(resp)
    body = request.form.get("Body", "").strip().lower()
    if body in ("orders", "order", "list", "pending", "o"):
        with db() as c:
            rows = c.execute("SELECT * FROM orders WHERE status='pending' ORDER BY id DESC LIMIT 5").fetchall()
        blocks = []
        for r in rows:
            its = "\n".join(f"{n}. {i['name']} {i['qty']}".strip() for n, i in enumerate(json.loads(r["items"]), 1))
            blocks.append(f"Order #{r['id']} ({r['phone'].replace('web:', '')})\n{its}")
        msg = "\n\n".join(blocks) + f"\n\nReply: {rows[0]['id']} ok   or   {rows[0]['id']} no 2,3" if rows else "No pending orders."
        resp.message(msg)
        return Response(str(resp), mimetype="text/xml")
    m = re.match(r"#?(\d+)\s*(ok|no)\s*([\d,\s]*)", body)
    if not m:
        resp.message("Format: '12 ok' or '12 no 2,3'")
        return Response(str(resp), mimetype="text/xml")
    oid, verb, nums = int(m[1]), m[2], m[3]
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o:
            resp.message(f"Order #{oid} not found.")
            return Response(str(resp), mimetype="text/xml")
        items = json.loads(o["items"])
        na = []
        if verb == "no":
            idx = {int(x) for x in re.findall(r"\d+", nums)}
            na = [i for n, i in enumerate(items, 1) if n in idx]
            if not na:
                resp.message("Tell item numbers, e.g. '%d no 2,3'" % oid)
                return Response(str(resp), mimetype="text/xml")
        c.execute("UPDATE orders SET unavailable=?, status='calling' WHERE id=?",
                  (json.dumps(na, ensure_ascii=False), oid))
    if o["phone"].startswith("whatsapp:"):
        twilio.messages.create(from_=TWILIO_WHATSAPP, to=o["phone"],
                               body=result_text(o["lang"], oid, items, na))
        with db() as c:
            c.execute("UPDATE orders SET status='done' WHERE id=?", (oid,))
        resp.message(f"Reply sent to customer for order #{oid} ✅")
    elif o["phone"].startswith("web:"):
        with db() as c:
            c.execute("UPDATE orders SET status='ready' WHERE id=?", (oid,))
        resp.message(f"Answer for order #{oid} will be spoken on the customer's web call page ✅")
    else:
        twilio.calls.create(to=o["phone"], from_=TWILIO_VOICE_NUMBER, url=f"{BASE_URL}/voice/callback?oid={oid}")
        resp.message(f"Calling customer for order #{oid} ✅")
    return Response(str(resp), mimetype="text/xml")


# ---------- Voice: callback to customer ----------
@app.post("/voice/callback")
def callback():
    oid = int(request.args["oid"])
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        c.execute("UPDATE orders SET status='done' WHERE id=?", (oid,))
    lang = o["lang"]
    t = T[lang]
    items = json.loads(o["items"])
    na = json.loads(o["unavailable"])
    na_names = {i["name"] for i in na}
    avail = [i for i in items if i["name"] not in na_names]
    parts = [t["cb_hello"].format(shop=SHOP_NAME, id=oid)]
    if not na:
        parts.append(t["cb_ok"])
    else:
        if avail:
            parts.append(f"{t['cb_avail']} {fmt_items(avail)}.")
        parts.append(f"{t['cb_na']} {fmt_items(na)}.")
    parts.append(t["cb_bye"])
    r = VoiceResponse()
    r.say(" ".join(parts), language=LANG[lang]["tts"], voice=LANG[lang]["voice"])
    r.hangup()
    return Response(str(r), mimetype="text/xml")


# ---------- Free browser call (works in Chrome, no phone number needed) ----------
from flask import jsonify  # noqa: E402

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Call the shop</title>
<style>
  :root { --bg:#f6f7f4; --card:#fff; --ink:#1d2b22; --mute:#66756b; --green:#1f8f4e; --red:#c8382f; --line:#e1e5de; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#111a14; --card:#1a261e; --ink:#eaf1ec; --mute:#97a79c; --green:#35b56d; --red:#e0584f; --line:#2b3a30; }
  }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.5 system-ui, sans-serif; }
  main { max-width:480px; margin:0 auto; padding:20px 16px 40px; }
  h1 { font-size:22px; margin:8px 0 2px; }
  .sub { color:var(--mute); margin:0 0 18px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:14px; }
  label { display:block; font-size:14px; color:var(--mute); margin:10px 0 4px; }
  input { width:100%; padding:12px; font-size:16px; border:1px solid var(--line); border-radius:10px; background:var(--bg); color:var(--ink); }
  .langs { display:flex; gap:10px; }
  .langs button { flex:1; padding:12px; font-size:17px; border-radius:10px; border:2px solid var(--line); background:var(--bg); color:var(--ink); }
  .langs button.on { border-color:var(--green); font-weight:600; }
  .call { width:100%; padding:18px; font-size:20px; font-weight:600; border:0; border-radius:14px; background:var(--green); color:#fff; }
  .call.end { background:var(--red); }
  .status { text-align:center; font-size:18px; font-weight:600; min-height:28px; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:50%; background:var(--mute); margin-right:8px; }
  .dot.live { background:var(--green); animation:pulse 1s infinite; }
  @keyframes pulse { 50% { opacity:.3; } }
  .log p { margin:6px 0; padding:8px 12px; border-radius:12px; max-width:90%; }
  .log .bot { background:var(--bg); border:1px solid var(--line); }
  .log .you { background:var(--green); color:#fff; margin-left:auto; }
  .row { display:flex; gap:10px; margin-top:10px; }
  .row button { flex:1; padding:14px; font-size:17px; border-radius:10px; border:0; color:#fff; }
  #yesBtn { background:var(--green); } #noBtn { background:var(--mute); }
  ul { padding-left:20px; margin:6px 0; }
  .hide { display:none; }
  .note { font-size:13px; color:var(--mute); text-align:center; }
</style>
</head>
<body>
<main>
  <h1 id="title">Call the shop</h1>
  <p class="sub" id="sub">Speak your grocery order. Free, in your browser.</p>

  <div class="card" id="setup">
    <div class="langs">
      <button id="lta" class="on">தமிழ்</button>
      <button id="len">English</button>
    </div>
    <label for="name">Name / பெயர்</label>
    <input id="name" autocomplete="name">
    <label for="phone">Phone number / தொலைபேசி எண்</label>
    <input id="phone" type="tel" inputmode="tel" placeholder="+91" autocomplete="tel">
  </div>

  <button class="call" id="callBtn">📞 Call / அழைக்க</button>

  <div class="card hide" id="live">
    <div class="status"><span class="dot" id="dot"></span><span id="status"></span></div>
    <div class="log" id="log"></div>
    <div id="items"></div>
    <div class="row hide" id="choice">
      <button id="yesBtn">✔ Confirm / சரி</button>
      <button id="noBtn">✖ Again / மீண்டும்</button>
    </div>
  </div>
  <p class="note">Use Chrome and allow the microphone. Keep this page open until the shop replies.</p>
</main>

<script>
var lang = "ta", oid = null, rec = null, choice = null, poll = null, active = false;
var $ = function (id) { return document.getElementById(id); };
var UI = {
  ta: { call: "📞 அழைக்க", end: "⛔ முடிக்க", connect: "இணைக்கிறது…", listen: "கேட்கிறேன்… பேசுங்கள்", speak: "பேசுகிறது…",
        wait: "கடை பதிலுக்காக காத்திருக்கிறது…", noinput: "மன்னிக்கவும், எனக்குக் கேட்கவில்லை. மீண்டும் சொல்லுங்கள்.",
        again: "சரி, மீண்டும் உங்கள் ஆர்டரைச் சொல்லுங்கள்.", unsupported: "Chrome உலாவியில் திறக்கவும்.",
        done: "முடிந்தது", err: "பிழை. மீண்டும் முயற்சிக்கவும்.", sub: "உங்கள் ஆர்டரைப் பேசிச் சொல்லுங்கள். இலவசம்." },
  en: { call: "📞 Call", end: "⛔ End", connect: "Connecting…", listen: "Listening… please speak", speak: "Speaking…",
        wait: "Waiting for the shop to reply…", noinput: "Sorry, I could not hear you. Please say it again.",
        again: "Okay, please say your order again.", unsupported: "Please open this page in Chrome.",
        done: "Done", err: "Error. Please try again.", sub: "Speak your grocery order. Free, in your browser." }
};
var YES = /\b(yes|yeah|yep|ok|okay|correct|confirm|right)\b|ஆம்|ஆமாம்|ஆமா|சரி|ஓகே|உறுதி/i;
var NO = /\b(no|nope|wrong|again)\b|இல்லை|வேண்டாம்|தவறு/i;

function setLang(l) {
  lang = l;
  $("lta").className = l === "ta" ? "on" : "";
  $("len").className = l === "en" ? "on" : "";
  $("sub").textContent = UI[l].sub;
  if (!active) $("callBtn").textContent = UI[l].call;
}
$("lta").onclick = function () { setLang("ta"); };
$("len").onclick = function () { setLang("en"); };

function setStatus(t, live) { $("status").textContent = t; $("dot").className = "dot" + (live ? " live" : ""); }
function addLog(who, text) {
  var p = document.createElement("p"); p.className = who; p.textContent = text;
  $("log").appendChild(p); p.scrollIntoView({ block: "nearest" });
}
function showItems(items) {
  var h = "<ul>";
  items.forEach(function (i) { var li = document.createElement("li"); li.textContent = (i.name + " " + (i.qty || "")).trim(); h += li.outerHTML; });
  $("items").innerHTML = h + "</ul>";
}
function api(path, body) {
  var opt = body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {};
  return fetch(path, opt).then(function (r) { return r.json().catch(function () { return {}; }).then(function (d) { if (!r.ok) throw new Error(d.error || ("http " + r.status)); return d; }); });
}

function say(text) {
  addLog("bot", text);
  setStatus(UI[lang].speak, true);
  return new Promise(function (resolve) {
    if (!window.speechSynthesis) { resolve(); return; }
    speechSynthesis.cancel();
    var u = new SpeechSynthesisUtterance(text);
    u.lang = lang === "ta" ? "ta-IN" : "en-IN";
    var v = speechSynthesis.getVoices().filter(function (x) { return x.lang.replace("_", "-") === u.lang; })[0];
    if (v) u.voice = v;
    var finished = false;
    function fin() { if (!finished) { finished = true; resolve(); } }
    u.onend = fin; u.onerror = fin;
    setTimeout(fin, 25000);
    speechSynthesis.speak(u);
  });
}
function stopRec() { if (rec) { try { rec.abort(); } catch (e) {} rec = null; } }
function listen() {
  setStatus(UI[lang].listen, true);
  return new Promise(function (resolve, reject) {
    var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) { reject(new Error("nosr")); return; }
    var r = new SR(); rec = r;
    r.lang = lang === "ta" ? "ta-IN" : "en-IN";
    r.interimResults = false; r.maxAlternatives = 1;
    r.onresult = function (e) { resolve(e.results[0][0].transcript); };
    r.onerror = function (e) { if (e.error === "not-allowed" || e.error === "service-not-allowed") reject(new Error("mic")); else resolve(""); };
    r.onend = function () { resolve(""); };
    r.start();
  });
}
function waitChoice() {
  $("choice").className = "row";
  return new Promise(function (resolve) {
    var me = function (v) { if (choice === me) { choice = null; stopRec(); resolve(v); } };
    choice = me;
    listen().then(function (t) { me(YES.test(t) ? "yes" : NO.test(t) ? "no" : "unclear"); }).catch(function () { me("unclear"); });
  }).then(function (v) { $("choice").className = "row hide"; return v; });
}
$("yesBtn").onclick = function () { if (choice) choice("yes"); };
$("noBtn").onclick = function () { if (choice) choice("no"); };

async function takeOrder() {
  for (var tries = 0; tries < 4 && active; tries++) {
    var text = await listen();
    if (!active) return;
    if (!text) { await say(UI[lang].noinput); continue; }
    addLog("you", text);
    var o = await api("/api/order", { text: text, lang: lang, name: $("name").value, phone: $("phone").value });
    oid = o.oid; showItems(o.items);
    await say(o.say);
    var ans = await waitChoice();
    if (!active) return;
    if (ans === "yes") { await confirmOrder(); return; }
    $("items").innerHTML = "";
    await say(UI[lang].again);
  }
  if (active) endCall();
}
async function confirmOrder() {
  var c = await api("/api/confirm", { oid: oid });
  await say(c.say);
  setStatus(UI[lang].wait, true);
  poll = setInterval(async function () {
    try {
      var s = await api("/api/status?oid=" + oid);
      if (s.ready) { clearInterval(poll); poll = null; await say(s.text); setStatus(UI[lang].done, false); endCall(true); }
    } catch (e) {}
  }, 4000);
}
function endCall(keepLog) {
  active = false; choice = null; stopRec();
  if (window.speechSynthesis) speechSynthesis.cancel();
  if (poll) { clearInterval(poll); poll = null; }
  $("callBtn").className = "call"; $("callBtn").textContent = UI[lang].call;
  $("setup").className = "card";
  $("choice").className = "row hide";
  if (!keepLog) setStatus("", false);
}
$("callBtn").onclick = async function () {
  if (active) { endCall(); return; }
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { alert(UI[lang].unsupported); return; }
  active = true; oid = null;
  $("log").innerHTML = ""; $("items").innerHTML = ""; $("live").className = "card";
  $("callBtn").className = "call end"; $("callBtn").textContent = UI[lang].end;
  $("setup").className = "card hide";
  setStatus(UI[lang].connect, true);
  try {
    var s = await api("/api/start?lang=" + lang);
    await say(s.say);
    await takeOrder();
  } catch (e) {
    if (active) { setStatus(e.message === "mic" ? "Microphone blocked. Please allow the microphone." : UI[lang].err + " (" + e.message + ")", false); }
    endCall(true);
  }
};
if (window.speechSynthesis) speechSynthesis.getVoices();
setLang("ta");
</script>
</body>
</html>
"""


@app.get("/")
def home():
    return Response(PAGE, mimetype="text/html")


@app.get("/api/start")
def api_start():
    lang = "en" if request.args.get("lang") == "en" else "ta"
    return jsonify(say=T[lang]["hello"].format(shop=SHOP_NAME) + " " + T[lang]["ask"])


@app.post("/api/order")
def api_order():
    d = request.get_json(force=True)
    lang = "en" if d.get("lang") == "en" else "ta"
    text = (d.get("text") or "").strip()
    items = parse_order(text, lang) if text else []
    if not items:
        return jsonify(error="empty"), 400
    who = " ".join(x for x in [(d.get("name") or "").strip(), (d.get("phone") or "").strip()] if x) or "unknown"
    with db() as c:
        cur = c.execute(
            "INSERT INTO orders(phone,lang,raw,items,status) VALUES(?,?,?,?, 'draft')",
            ("web:" + who, lang, text, json.dumps(items, ensure_ascii=False)),
        )
        oid = cur.lastrowid
    say = f"{T[lang]['heard']} {fmt_items(items)}. {T[lang]['confirm_web']}"
    return jsonify(oid=oid, items=items, say=say)


@app.post("/api/confirm")
def api_confirm():
    oid = int(request.get_json(force=True)["oid"])
    with db() as c:
        c.execute("UPDATE orders SET status='pending' WHERE id=? AND status='draft'", (oid,))
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not o:
        return jsonify(error="not found"), 404
    try:
        notify_owner(o)
    except Exception as e:
        app.logger.exception("WhatsApp send failed")
        return jsonify(error="WhatsApp: " + str(e)[:200]), 500
    return jsonify(say=T[o["lang"]]["saved_web"])


@app.get("/api/status")
def api_status():
    oid = int(request.args["oid"])
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o or o["status"] != "ready":
            return jsonify(ready=False)
        c.execute("UPDATE orders SET status='done' WHERE id=?", (oid,))
    text = result_text(o["lang"], oid, json.loads(o["items"]), json.loads(o["unavailable"]))
    return jsonify(ready=True, text=text)


# ---------- Owner page: answer orders in the browser (no WhatsApp reply needed) ----------
import html as _html
from urllib.parse import quote as _quote

OWNER_KEY = os.environ.get("OWNER_KEY", "")


def _owner_ok():
    return (not OWNER_KEY) or request.values.get("key") == OWNER_KEY


def finish_order(oid, na_nums):
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o:
            return False
        items = json.loads(o["items"])
        na = [i for n, i in enumerate(items, 1) if n in na_nums]
        c.execute("UPDATE orders SET unavailable=?, status='calling' WHERE id=?",
                  (json.dumps(na, ensure_ascii=False), oid))
    status = "calling"
    if o["phone"].startswith("whatsapp:"):
        twilio.messages.create(from_=TWILIO_WHATSAPP, to=o["phone"],
                               body=result_text(o["lang"], oid, items, na))
        status = "done"
    elif o["phone"].startswith("web:"):
        status = "ready"  # the customer's web page picks this up within ~4 seconds
    else:
        twilio.calls.create(to=o["phone"], from_=TWILIO_VOICE_NUMBER,
                            url=f"{BASE_URL}/voice/callback?oid={oid}")
    with db() as c:
        c.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
    return True


@app.get("/owner")
def owner_page():
    if not _owner_ok():
        return "Wrong key", 403
    esc = _html.escape
    key = request.args.get("key", "")
    with db() as c:
        rows = c.execute("SELECT * FROM orders WHERE status='pending' ORDER BY id DESC LIMIT 20").fetchall()
    h = ["<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
         "<title>Orders</title><style>body{font:17px system-ui;margin:12px;background:#f6f7f4}"
         "form{background:#fff;border:1px solid #ddd;border-radius:12px;padding:12px;margin:10px 0}"
         "label{display:block;padding:6px 0}button{width:100%;padding:14px;font-size:18px;background:#1f8f4e;"
         "color:#fff;border:0;border-radius:10px;margin-top:8px}</style>"
         f"<h2>Pending orders</h2><p><a href='/owner?key={_quote(key)}'>Refresh</a></p>"]
    if not rows:
        h.append("<p>No pending orders.</p>")
    for r in rows:
        h.append(f"<form method=post action='/owner/reply'><b>Order #{r['id']}</b> "
                 f"{esc(r['phone'].replace('web:', ''))}"
                 f"<input type=hidden name=oid value='{r['id']}'>"
                 f"<input type=hidden name=key value='{esc(key)}'>")
        for n, i in enumerate(json.loads(r["items"]), 1):
            name = esc(f"{i.get('name', '')} {i.get('qty', '')}".strip())
            h.append(f"<label><input type=checkbox name=na value='{n}'> {n}. {name}</label>")
        h.append("<small>Tick = NOT available. Leave empty if everything is available.</small>"
                 "<button>Send reply to customer</button></form>")
    return Response("".join(h), mimetype="text/html")


@app.post("/owner/reply")
def owner_reply():
    if not _owner_ok():
        return "Wrong key", 403
    oid = int(request.form["oid"])
    na = {int(x) for x in request.form.getlist("na")}
    ok = finish_order(oid, na)
    key = _quote(request.form.get("key", ""))
    msg = f"Order #{oid} replied ✅" if ok else f"Order #{oid} not found"
    return Response("<meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<p style='font:20px system-ui;margin:20px'>{msg}</p>"
                    f"<p style='font:18px system-ui;margin:20px'><a href='/owner?key={key}'>Back to orders</a></p>",
                    mimetype="text/html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
