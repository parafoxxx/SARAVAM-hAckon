"""End-to-end test of the phone path without a Twilio account: this script plays Twilio's part.

A doctor joins in the browser protocol and asks for a dial-in code. The script then does what Twilio
does when a patient calls the number and types that code: signed webhooks to /phone/incoming and
/phone/code, then a Media Stream WebSocket carrying 8 kHz mu-law audio both ways. The patient speaks
Hindi down the "phone line", the doctor replies in English, and the patient must hear the reply.

Start a server with test Twilio settings (nothing is sent to Twilio by this test):
  TWILIO_ACCOUNT_SID=ACtest TWILIO_AUTH_TOKEN=test-token TWILIO_PHONE_NUMBER=+15550001111 \
  PUBLIC_URL=http://localhost:8598 uvicorn call.server:app --port 8598
then:
  python call/phone_sim.py --url http://localhost:8598 --token test-token
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phone  # noqa: E402
from sim import synth, load_env  # noqa: E402

PATIENT = "नमस्ते डॉक्टर, मुझे कल से खांसी और गले में दर्द है।"
DOCTOR = "Please drink warm water and take rest today."
FRAME = 160  # 20 ms of 8 kHz mu-law, as Twilio sends it
SILENT = phone.pcm16k_to_ulaw8k(b"\0" * 640)


def post(url, path, params, token=None):
    """POSTs a webhook the way Twilio does, signed with the auth token (or unsigned if token is None)."""
    body = urllib.parse.urlencode(params).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if token:
        data = url + path + "".join(k + v for k, v in sorted(params.items()))
        headers["X-Twilio-Signature"] = base64.b64encode(
            hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url + path, data=body, headers=headers)) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


async def run(url, token):
    load_env()
    start = time.time()

    def log(text):
        print(f"{time.time() - start:6.2f}s {text}")

    checks = {}
    patient_pcm, doctor_pcm = synth(PATIENT, "Hindi"), synth(DOCTOR, "English")
    room = json.loads(urllib.request.urlopen(urllib.request.Request(
        f"{url}/api/rooms", data=b'{"scenario": "doctor"}', headers={"Content-Type": "application/json"})).read())["room"]
    ws_url = url.replace("http", "ws", 1)
    async with websockets.connect(f"{ws_url}/ws/{room}", max_size=None) as doc:
        await doc.send(json.dumps({"lang": "English", "name": "Dr Meena", "voice": "female", "role": "doctor"}))
        doc_in = asyncio.Queue()
        doc_audio = {"original": 0, "translated": 0}

        async def doc_listen():
            async for m in doc:
                if isinstance(m, bytes):
                    doc_audio["original" if m[0] == 1 else "translated"] += len(m) - 1
                else:
                    await doc_in.put(json.loads(m))

        async def expect(kind, timeout=60, where=lambda m: True):
            async with asyncio.timeout(timeout):
                while True:
                    m = await doc_in.get()
                    if m["type"] == kind and where(m):
                        return m

        doc_mic = asyncio.Queue()

        async def doc_speak():
            while True:
                chunk = b"\0" * 3200 if doc_mic.empty() else doc_mic.get_nowait()
                await doc.send(b"\0" + chunk)
                await asyncio.sleep(0.1)

        tasks = [asyncio.create_task(doc_listen()), asyncio.create_task(doc_speak())]
        await expect("joined")

        # 1. The doctor asks for a dial-in code.
        await doc.send(json.dumps({"type": "phone_invite", "lang": "Hindi", "role": "patient"}))
        invite = await expect("phone_invite")
        log(f"doctor's screen: call {invite['number']} and type {invite['pin']}")

        # 2. Twilio's webhooks. Unsigned requests must be refused.
        call = {"CallSid": "CAtest0001", "From": "+919800000000", "To": invite["number"]}
        status, _ = post(url, "/phone/incoming", call)
        checks["unsigned webhook refused"] = status == 403
        status, xml = post(url, "/phone/incoming", call, token)
        checks["asks for the code"] = status == 200 and "<Gather" in xml and 'numDigits="6"' in xml
        status, xml = post(url, "/phone/code?attempt=1", {**call, "Digits": "000000" if invite["pin"] != "000000" else "111111"}, token)
        checks["wrong code is retried"] = "<Redirect" in xml and "attempt=2" in xml
        status, xml = post(url, "/phone/code?attempt=2", {**call, "Digits": invite["pin"]}, token)
        stream = re.search(r'<Stream url="([^"]+)"', xml)
        param = re.search(r'<Parameter name="token" value="([^"]+)"', xml)
        checks["right code connects a media stream"] = bool(stream and param)
        log(f"TwiML: stream {stream and stream.group(1)}")
        status, xml = post(url, "/phone/code?attempt=1", {**call, "Digits": invite["pin"]}, token)
        checks["code works only once"] = "<Stream" not in xml

        # 3. The Media Stream: the patient's phone line.
        heard = bytearray()
        async with websockets.connect(f"{ws_url}/phone/stream", max_size=None) as line:
            await line.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
            await line.send(json.dumps({"event": "start", "sequenceNumber": "1", "streamSid": "MZtest0001",
                                        "start": {"streamSid": "MZtest0001", "callSid": "CAtest0001",
                                                  "tracks": ["inbound"], "customParameters": {"token": param.group(1)},
                                                  "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1}}}))
            peer = await expect("peer")
            checks["caller joins as a phone patient"] = peer["person"]["kind"] == "phone" and peer["person"]["role"] == "patient"
            log(f"doctor sees: {peer['person']['name']} ({peer['person']['kind']}, {peer['person']['role']}, {peer['person']['lang']})")

            say = bytearray(phone.pcm16k_to_ulaw8k(patient_pcm))
            seq = 1

            async def line_out():
                nonlocal seq
                while True:  # Twilio sends 20 ms frames continuously; silence when the caller is quiet
                    frame = bytes(say[:FRAME]) if say else SILENT
                    del say[:FRAME]
                    seq += 1
                    await line.send(json.dumps({"event": "media", "sequenceNumber": str(seq), "streamSid": "MZtest0001",
                                                "media": {"track": "inbound", "payload": base64.b64encode(frame).decode()}}))
                    await asyncio.sleep(0.02)

            async def line_in():
                async for m in line:
                    msg = json.loads(m)
                    if msg.get("event") == "media" and msg.get("streamSid") == "MZtest0001":
                        heard.extend(base64.b64decode(msg["media"]["payload"]))

            line_tasks = [asyncio.create_task(line_out()), asyncio.create_task(line_in())]
            log(f"patient speaks Hindi down the line ({len(patient_pcm) / 32000:.1f}s)")
            caller = peer["person"]["slot"]
            turn = await expect("turn", 45, lambda m: m["slot"] == caller and m.get("status") == "sent")
            log(f"doctor reads: {turn['translated']}  (said: {turn['original']})")
            checks["doctor gets the caller's words in English"] = bool(turn["translated"]) and turn["tgt"] == "English"
            await expect("metrics", 30, lambda m: m["id"] == turn["id"])
            await asyncio.sleep(2)
            checks["doctor hears the caller's voice and the translation"] = doc_audio["original"] > 0 and doc_audio["translated"] > 0

            heard.clear()
            log(f"doctor replies in English ({len(doctor_pcm) / 32000:.1f}s)")
            for i in range(0, len(doctor_pcm), 3200):
                doc_mic.put_nowait(doctor_pcm[i:i + 3200])
            reply = await expect("turn", 45, lambda m: m["slot"] != caller and m.get("status") == "sent")
            log(f"patient's phone plays: {reply['translated']}")
            await expect("metrics", 30, lambda m: m["id"] == reply["id"])
            await asyncio.sleep(1.5)
            log(f"phone line received {len(heard) / 8000:.1f}s of mu-law audio")
            checks["caller hears the reply in Hindi"] = reply["tgt"] == "Hindi" and len(heard) > 8000

            await line.send(json.dumps({"event": "stop", "streamSid": "MZtest0001", "stop": {"callSid": "CAtest0001"}}))
            left = await expect("peer_left", 10)
            checks["hang-up is noticed"] = left["slot"] == caller
            for t in line_tasks:
                t.cancel()
        for t in tasks:
            t.cancel()

    print()
    for name, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    ok = all(checks.values())
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8598")
    p.add_argument("--token", default="test-token", help="the TWILIO_AUTH_TOKEN the server was started with")
    args = p.parse_args()
    sys.exit(asyncio.run(run(args.url.rstrip("/"), args.token)))
