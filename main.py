"""
Banu Mart - Tamil/English phone order bot
Twilio Voice (call + speech) + Twilio WhatsApp (owner) + Claude (understanding)

Flow:
1. Customer calls the virtual number -> picks Tamil/English -> speaks items.
2. Bot reads the order back, customer confirms -> saved + sent to owner's WhatsApp.
3. Owner replies in WhatsApp about out-of-stock items / alternatives.
4. Bot calls the customer back (same language), explains, gets decision,
   then tells the owner the customer's answer on WhatsApp.
"""
import json
import os
import re
import sqlite3

import anthropic
from fastapi import FastAPI, Form
from fastapi.responses import Response
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse
from twilio.twiml.voice_response import Gather, VoiceResponse

STORE = "Banu Mart"
BASE_URL = os.environ["BASE_URL"]                      # public https URL of this server
VOICE_NUMBER = os.environ["TWILIO_VOICE_NUMBER"]       # your virtual number, +91...
WA_FROM = os.environ["TWILIO_WHATSAPP_FROM"]           # whatsapp:+14155238886 (sandbox) or your sender
OWNER_WA = os.environ["OWNER_WHATSAPP"]                # whatsapp:+91XXXXXXXXXX
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

app = FastAPI()
llm = anthropic.Anthropic()
twilio = Client(os.environ["TWILIO_SID"], os.environ["TWILIO_TOKEN"])

db = sqlite3.connect("orders.db", check_same_thread=False)
db.execute(
    "create table if not exists orders(id integer primary key autoincrement,"
    " phone text, lang text, name text, items text, status text default 'pending',"
    " unavailable text, outcome text)"
)

CALLS = {}  # CallSid -> session (in memory; use Redis if you run several workers)

LANG = {
    "ta": {"stt": "ta-IN", "voice": "Google.ta-IN-Standard-A", "say": "ta-IN", "name": "Tamil"},
    "en": {"stt": "en-IN", "voice": "Google.en-IN-Standard-A", "say": "en-IN", "name": "English"},
}
MSG = {
    "ta": {
        "hello": "வணக்கம்! Banu Mart-க்கு வரவேற்கிறோம். என்ன பொருட்கள் வேண்டும்?",
        "again": "மன்னிக்கவும், சரியாகக் கேட்கவில்லை. தயவுசெய்து மீண்டும் சொல்லுங்கள்.",
        "bye": "நன்றி. அழைப்பை முடிக்கிறேன். மீண்டும் அழைக்கவும்.",
    },
    "en": {
        "hello": "Hello! Welcome to Banu Mart. What items would you like?",
        "again": "Sorry, I could not hear you. Please say that again.",
        "bye": "Thank you. Ending the call now. Please call again.",
    },
}

# ---------------------------------------------------------------- prompts
def order_prompt(lang):
    return f"""You are the phone order assistant of {STORE}, a supermarket in Tamil Nadu.
Speak ONLY in {LANG[lang]['name']} (for Tamil use Tamil script and simple spoken Tamil; product and brand names may stay in English).
This is a phone call: keep every reply to 1-2 short sentences.

Collect: the customer's name, then grocery items with quantity and unit (kg, g, litre, ml, packet, piece).
- "Gold Winner 1 litre 2" means 2 x 1 litre -> qty=2, unit="1 litre".
- Ask for the BRAND only when the item is rice. For every other item never ask for a brand (keep a brand only if the customer says it).
- When the customer has nothing more to add, read the whole order back (name, each item with quantity) and ask them to confirm.
- Set stage="done" only after the customer clearly confirms. If they correct something, update and read back again.

Reply ONLY with JSON, nothing else:
{{"reply": str, "stage": "collecting"|"confirming"|"done", "name": str|null,
 "items": [{{"item": str, "qty": number, "unit": str, "brand": str|null}}]}}
"items" must always contain the full current list."""


def callback_prompt(lang, order):
    return f"""You are the phone assistant of {STORE}, calling a customer back about their order.
Speak ONLY in {LANG[lang]['name']} (Tamil script for Tamil), 1-2 short sentences per reply.
Order: {json.dumps(order, ensure_ascii=False)}

Tell the customer (by name) that these items are not available now: {order['unavailable']['items']}.
Shop's note about what IS available / alternatives: {order['unavailable']['alternatives']}.
Ask what they want: take the available items only, swap to an alternative, or cancel the order.
When the customer has clearly decided, say a short thank-you and set stage="done".
The first user message "(call connected)" only means the customer picked up: start speaking.

Reply ONLY with JSON:
{{"reply": str, "stage": "talking"|"done", "outcome": str|null}}
"outcome" is a short ENGLISH summary of the customer's decision for the shop owner (only when done)."""


OWNER_PROMPT = """You read WhatsApp messages from a supermarket owner (English, Tamil or Tanglish) about pending customer orders.
Work out which order the message is about (an order number like 12 or #12; if none is given, use the most recent pending order)
and which items are NOT available, and any alternatives the owner mentions as available.
Reply ONLY with JSON:
{"order_id": int|null, "all_available": bool, "unavailable": [str], "alternatives": [str]}"""


# ---------------------------------------------------------------- helpers
def llm_json(system, messages):
    r = llm.messages.create(model=MODEL, max_tokens=700, system=system, messages=messages)
    text = r.content[0].text
    return json.loads(re.search(r"\{.*\}", text, re.S).group(0))


def xml(resp):
    return Response(str(resp), media_type="application/xml")


def listen(text, lang):
    """Speak `text`, then listen for the customer's speech."""
    L = LANG[lang]
    vr = VoiceResponse()
    g = Gather(input="speech", language=L["stt"], action=f"{BASE_URL}/voice/turn",
               method="POST", speech_timeout="auto", timeout=6)
    g.say(text, voice=L["voice"], language=L["say"])
    vr.append(g)
    vr.redirect(f"{BASE_URL}/voice/turn", method="POST")  # no speech heard
    return vr


def speak_and_hangup(text, lang):
    L = LANG[lang]
    vr = VoiceResponse()
    vr.say(text, voice=L["voice"], language=L["say"])
    vr.hangup()
    return vr


def to_wa(text, to=OWNER_WA):
    twilio.messages.create(from_=WA_FROM, to=to, body=text)


def fmt_items(items):
    lines = []
    for i, it in enumerate(items, 1):
        brand = f" ({it['brand']})" if it.get("brand") else ""
        lines.append(f"{i}. {it['item']}{brand} - {it['qty']} x {it['unit']}")
    return "\n".join(lines)


def load_order(order_id):
    r = db.execute("select id,phone,lang,name,items,status,unavailable from orders where id=?",
                   (order_id,)).fetchone()
    if not r:
        return None
    return {"id": r[0], "phone": r[1], "lang": r[2], "name": r[3],
            "items": json.loads(r[4]), "status": r[5],
            "unavailable": json.loads(r[6]) if r[6] else None}


# ---------------------------------------------------------------- customer calls
@app.post("/voice/incoming")
def incoming():
    vr = VoiceResponse()
    g = Gather(input="dtmf", num_digits=1, action=f"{BASE_URL}/voice/lang", timeout=6)
    g.say("வணக்கம்! Banu Mart-க்கு வரவேற்கிறோம். தமிழுக்கு ஒன்றை அழுத்தவும்.",
          voice=LANG["ta"]["voice"], language="ta-IN")
    g.say("Welcome to Banu Mart. For English, press two.",
          voice=LANG["en"]["voice"], language="en-IN")
    vr.append(g)
    vr.redirect(f"{BASE_URL}/voice/incoming", method="POST")
    return xml(vr)


@app.post("/voice/lang")
def choose_language(CallSid: str = Form(...), From: str = Form(...), Digits: str = Form("1")):
    lang = "en" if Digits == "2" else "ta"
    CALLS[CallSid] = {"kind": "new", "lang": lang, "phone": From, "history": [], "miss": 0}
    return xml(listen(MSG[lang]["hello"], lang))


@app.post("/voice/callback")
def callback_start(order_id: int, CallSid: str = Form(...)):
    """Twilio hits this when the customer picks up our outbound call."""
    order = load_order(order_id)
    lang = order["lang"]
    s = {"kind": "callback", "lang": lang, "order": order, "miss": 0,
         "history": [{"role": "user", "content": "(call connected)"}]}
    CALLS[CallSid] = s
    out = llm_json(callback_prompt(lang, order), s["history"])
    s["history"].append({"role": "assistant", "content": json.dumps(out, ensure_ascii=False)})
    return xml(listen(out["reply"], lang))


@app.post("/voice/turn")
def turn(CallSid: str = Form(...), SpeechResult: str = Form("")):
    s = CALLS.get(CallSid)
    if not s:
        return xml(speak_and_hangup("Sorry, please call again.", "en"))
    lang = s["lang"]

    if not SpeechResult:
        s["miss"] += 1
        if s["miss"] >= 3:
            return xml(speak_and_hangup(MSG[lang]["bye"], lang))
        return xml(listen(MSG[lang]["again"], lang))
    s["miss"] = 0

    s["history"].append({"role": "user", "content": SpeechResult})
    system = order_prompt(lang) if s["kind"] == "new" else callback_prompt(lang, s["order"])
    out = llm_json(system, s["history"])
    s["history"].append({"role": "assistant", "content": json.dumps(out, ensure_ascii=False)})

    if out["stage"] != "done":
        return xml(listen(out["reply"], lang))

    if s["kind"] == "new":  # order confirmed -> save + report to owner
        cur = db.execute("insert into orders(phone,lang,name,items) values(?,?,?,?)",
                         (s["phone"], lang, out["name"], json.dumps(out["items"], ensure_ascii=False)))
        db.commit()
        oid = cur.lastrowid
        to_wa(f"🛒 New order #{oid}\nName: {out['name']}\nPhone: {s['phone']}\n"
              f"Language: {LANG[lang]['name']}\n\n{fmt_items(out['items'])}\n\n"
              f"Reply with unavailable items, e.g. \"{oid} sugar illa, gold winner illa\". "
              f"If everything is available reply \"{oid} all available\".")
    else:  # callback finished -> tell owner the customer's decision
        oid = s["order"]["id"]
        db.execute("update orders set status='closed', outcome=? where id=?", (out["outcome"], oid))
        db.commit()
        to_wa(f"📞 Order #{oid} - customer decision:\n{out['outcome']}")

    return xml(speak_and_hangup(out["reply"], lang))


# ---------------------------------------------------------------- owner WhatsApp
@app.post("/whatsapp/incoming")
def owner_message(From: str = Form(...), Body: str = Form("")):
    reply = MessagingResponse()
    if From != OWNER_WA:  # only the owner can drive the bot
        return xml(reply)

    pending = [load_order(r[0]) for r in db.execute(
        "select id from orders where status='pending' order by id desc limit 5")]
    out = llm_json(OWNER_PROMPT, [{"role": "user", "content":
                   f"Pending orders: {json.dumps(pending, ensure_ascii=False)}\nOwner message: {Body}"}])

    order = load_order(out["order_id"]) if out.get("order_id") else None
    if not order or order["status"] != "pending":
        reply.message("Order not found or already handled. Please include the order number.")
        return xml(reply)

    if out["all_available"] or not out["unavailable"]:
        db.execute("update orders set status='confirmed' where id=?", (order["id"],))
        db.commit()
        reply.message(f"Order #{order['id']} marked as available. Customer was not called.")
        return xml(reply)

    info = {"items": out["unavailable"], "alternatives": out["alternatives"]}
    db.execute("update orders set status='callback', unavailable=? where id=?",
               (json.dumps(info, ensure_ascii=False), order["id"]))
    db.commit()
    twilio.calls.create(to=order["phone"], from_=VOICE_NUMBER,
                        url=f"{BASE_URL}/voice/callback?order_id={order['id']}", method="POST")
    reply.message(f"Calling {order['name']} now about: {', '.join(out['unavailable'])}. "
                  "I will message you their decision.")
    return xml(reply)
