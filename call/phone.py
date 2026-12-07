"""Phone calls for Ek Awaaz Call, through Twilio: a patient with any phone, even a basic one, can be part
of a translated call.

Two ways in:
  - the doctor's screen dials the patient (Twilio REST API, POST /Calls), or
  - the patient dials the Twilio number and types the 6-digit call code shown on the doctor's screen.
Either way Twilio opens a Media Stream: a WebSocket carrying the caller's audio as 8 kHz mu-law, and
taking audio back in the same format. call/server.py treats the caller as one more person in the room.

Configure with TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER and PUBLIC_URL (the https
address Twilio can reach, e.g. https://ek-awaaz-call.onrender.com). Without them the phone features stay
hidden. No Twilio SDK: plain HTTPS and the documented Media Streams messages.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import urllib.parse
import urllib.request
from array import array
from xml.sax.saxutils import escape, quoteattr


def config():
    keys = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER", "PUBLIC_URL")
    values = {k: os.environ.get(k, "").strip() for k in keys}
    return values if all(values.values()) else None


def enabled():
    return config() is not None


# ---------- G.711 mu-law <-> 16-bit PCM, and 8 kHz <-> 16 kHz ----------

def _ulaw_to_linear(u):
    u = ~u & 0xFF
    t = ((u & 0x0F) << 3) + 0x84
    t <<= (u & 0x70) >> 4
    return (0x84 - t) if (u & 0x80) else (t - 0x84)


_DECODE = array("h", (_ulaw_to_linear(i) for i in range(256)))


def _linear_to_ulaw(s):
    sign = 0x80 if s < 0 else 0
    if s < 0:
        s = -s
    s = min(s, 32635) + 0x84
    exponent, mask = 7, 0x4000
    while exponent > 0 and not s & mask:
        exponent -= 1
        mask >>= 1
    mantissa = (s >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


_ENCODE = bytes(_linear_to_ulaw(i - 32768) for i in range(65536))


def ulaw8k_to_pcm16k(data):
    """mu-law 8 kHz bytes -> 16-bit little-endian PCM at 16 kHz (linear interpolation)."""
    x = [_DECODE[b] for b in data]
    out = array("h")
    for i, a in enumerate(x):
        b = x[i + 1] if i + 1 < len(x) else a
        out.extend((a, (a + b) // 2))
    return out.tobytes()


def pcm16k_to_ulaw8k(pcm):
    """16-bit little-endian PCM at 16 kHz -> mu-law 8 kHz (average each pair of samples)."""
    x = array("h")
    x.frombytes(pcm[: len(pcm) - len(pcm) % 4])
    return bytes(_ENCODE[((x[i] + x[i + 1]) >> 1) + 32768] for i in range(0, len(x), 2))


# ---------- Twilio webhooks ----------

def valid_signature(url, params, signature):
    """Twilio's X-Twilio-Signature: base64 HMAC-SHA1 of the URL plus the sorted POST parameters."""
    cfg = config()
    if not cfg or not signature:
        return False
    data = url + "".join(k + v for k, v in sorted(params.items()))
    digest = hmac.new(cfg["TWILIO_AUTH_TOKEN"].encode(), data.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)


def public_url(path):
    return config()["PUBLIC_URL"].rstrip("/") + path


def stream_url():
    base = config()["PUBLIC_URL"].rstrip("/")
    return re.sub(r"^http", "ws", base) + "/phone/stream"


def say(text, hindi=None):
    """English prompt, optionally followed by the Hindi one (Twilio's Hindi voice)."""
    out = f"<Say>{escape(text)}</Say>"
    if hindi:
        out += f'<Say language="hi-IN" voice="Polly.Aditi">{escape(hindi)}</Say>'
    return out


def twiml(body):
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>'


def connect_stream(token, greeting=True):
    hello = say("Connecting your translated call. You can start speaking now.",
                "आपकी अनुवादित कॉल जोड़ी जा रही है।") if greeting else ""
    return twiml(f"{hello}<Connect><Stream url={quoteattr(stream_url())}>"
                 f"<Parameter name=\"token\" value={quoteattr(token)} /></Stream></Connect>")


def ask_for_code(attempt=1):
    action = quoteattr(public_url(f"/phone/code?attempt={attempt}"))
    return twiml(f'<Gather input="dtmf" numDigits="6" timeout="12" action={action}>'
                 + say("Welcome to Ek Awaaz. Please type the six digit call code from the doctor's screen.",
                       "एक आवाज़ में आपका स्वागत है। कृपया डॉक्टर की स्क्रीन पर दिखा छह अंकों का कोड डालें।")
                 + "</Gather>" + say("We did not receive a code. Goodbye.", "कोड नहीं मिला। धन्यवाद।"))


def wrong_code(attempt):
    if attempt >= 3:
        return twiml(say("That code was not found. Please check it and call again.",
                         "यह कोड नहीं मिला। कृपया जाँच कर दोबारा कॉल करें।") + "<Hangup/>")
    return twiml(say("That code was not found.", "यह कोड नहीं मिला।")
                 + f"<Redirect method=\"POST\">{escape(public_url(f'/phone/incoming?attempt={attempt + 1}'))}</Redirect>")


def dial(number, token):
    """Starts an outbound call from the Twilio number to `number`, straight into the call. Returns the call SID."""
    cfg = config()
    body = urllib.parse.urlencode({"To": number, "From": cfg["TWILIO_PHONE_NUMBER"],
                                   "Twiml": connect_stream(token)}).encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{cfg['TWILIO_ACCOUNT_SID']}/Calls.json", data=body,
        headers={"Authorization": "Basic " + base64.b64encode(
            f"{cfg['TWILIO_ACCOUNT_SID']}:{cfg['TWILIO_AUTH_TOKEN']}".encode()).decode()})
    with urllib.request.urlopen(req, timeout=15) as res:
        return json.loads(res.read())["sid"]


def hang_up(call_sid):
    cfg = config()
    if not cfg or not call_sid:
        return
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{cfg['TWILIO_ACCOUNT_SID']}/Calls/{call_sid}.json",
        data=b"Status=completed",
        headers={"Authorization": "Basic " + base64.b64encode(
            f"{cfg['TWILIO_ACCOUNT_SID']}:{cfg['TWILIO_AUTH_TOKEN']}".encode()).decode()})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


def valid_number(number):
    """E.164, e.g. +919876543210."""
    return bool(re.fullmatch(r"\+[1-9]\d{7,14}", number or ""))
