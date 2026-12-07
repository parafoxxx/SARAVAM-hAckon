"""Headless end-to-end test of the call server: two simulated people, no microphone needed.

Both simulated browsers stream audio continuously (silence when quiet), like the real client.
Person A (patient) says a few synthesized sentences, then person B (doctor) replies. Checks that
each side receives the other's original voice, the translation text and the translated speech,
and prints the latency of every turn. The doctor's dose sentence must come back for confirmation
first (the safety check); the simulated doctor approves it. Then asks for the documents: summary,
prescription, clinical note, the FHIR health record and the voice note.

Run the server first (uvicorn call.server:app --port 8000), then:
  python call/sim.py [--url http://localhost:8000] [--a Hindi] [--b Tamil]
"""

import argparse
import asyncio
import base64
import io
import json
import sys
import time
import urllib.request
import wave
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
sys.path.insert(0, str(ROOT / "eval"))
import _sarvam as s  # noqa: E402
from run_eval import load_env  # noqa: E402

SENTENCES = {
    "Hindi": ["नमस्ते डॉक्टर साहब, मेरे बेटे को कल रात से बहुत तेज़ बुखार है और वह कुछ खा नहीं रहा है।",
              "उसे पेनिसिलिन से एलर्जी है।"],
    "English": ["Hello doctor, my son has had a high fever since last night and he is not eating anything.",
                "He is allergic to penicillin."],
    "Tamil": ["அவனுக்கு உணவுக்குப் பிறகு ஒரு நாளைக்கு மூன்று முறை பாராசிட்டமால் 250 மி.கி கொடுங்கள்."],
}
CHUNK = 3200  # 100 ms of 16 kHz 16-bit mono
SILENCE = b"\0" * CHUNK


def synth(text, lang):
    res = s.client().text_to_speech.convert(text=text, language_code=s.LANG_CODES[lang], model="bulbul:v3",
                                            speech_sample_rate=16000)
    w = wave.open(io.BytesIO(base64.b64decode(res.audios[0])))
    return w.readframes(w.getnframes())


async def run(url, lang_a, lang_b):
    load_env()
    script = [("a", synth(t, lang_a)) for t in SENTENCES.get(lang_a, SENTENCES["English"])]
    script += [("b", synth(t, lang_b)) for t in SENTENCES.get(lang_b, SENTENCES["English"])[:1]]
    req = urllib.request.Request(f"{url}/api/rooms", data=b'{"scenario": "doctor"}',
                                 headers={"Content-Type": "application/json"})
    room = json.loads(urllib.request.urlopen(req).read())["room"]
    ws_url = url.replace("http", "ws", 1) + f"/ws/{room}"
    print(f"room {room}: A speaks {lang_a}, B speaks {lang_b}")

    got = {w: {"original": 0, "translated": 0, "turns": 0, "confirms": 0} for w in "ab"}
    docs = asyncio.get_running_loop().create_future()
    start = time.time()

    def log(text):
        print(f"{time.time() - start:6.2f}s {text}")

    async with websockets.connect(ws_url, max_size=None) as a, websockets.connect(ws_url, max_size=None) as b:
        await a.send(json.dumps({"lang": lang_a, "name": "Ravi", "voice": "male", "role": "patient"}))
        await b.send(json.dumps({"lang": lang_b, "name": "Dr Meena", "voice": "female", "role": "doctor"}))
        sockets = {"a": a, "b": b}
        queues = {"a": asyncio.Queue(), "b": asyncio.Queue()}

        async def listen(who):
            async for m in sockets[who]:
                if isinstance(m, bytes):
                    got[who]["original" if m[0] == 1 else "translated"] += len(m) - 1
                    continue
                msg = json.loads(m)
                t = msg["type"]
                if t == "turn" and msg["slot"] != who and msg.get("status") == "sent":
                    got[who]["turns"] += 1
                    log(f"{who.upper()} reads: {msg['translated']}  (said: {msg['original']})  facts={msg['facts']}"
                        f"  checked={msg.get('checked')} confirmed={msg.get('confirmed', False)}")
                elif t == "turn" and msg["slot"] != who and msg.get("status") == "held":
                    log(f"{who.upper()} sees a held turn (being checked)")
                elif t == "confirm":
                    got[who]["confirms"] += 1
                    log(f"{who.upper()} asked to confirm ({msg['reason']}): readback={msg['readback']!r} "
                        f"issues={msg['issues']} facts={msg['facts']}")
                    await sockets[who].send(json.dumps({"type": "confirm", "id": msg["id"], "ok": True}))
                elif t == "cancelled":
                    log(f"{who.upper()} cancelled: {msg}")
                elif t == "documents" and who == "a" and not docs.done():
                    docs.set_result(msg)
                elif t == "metrics" and who == "a":
                    log("   latency: " + ", ".join(f"{k} {v:.2f}s" for k, v in msg.items() if isinstance(v, float)))
                elif t in ("voice", "notice", "error"):
                    log(f"{who.upper()} {msg}")
                elif t == "tts" and msg["on"]:
                    log(f"{who.upper()} hears translation ({'cloned voice' if msg['cloned'] else 'stock voice'})")

        async def mic(who):
            while True:
                chunk = SILENCE if queues[who].empty() else queues[who].get_nowait()
                await sockets[who].send(b"\0" + chunk)
                await asyncio.sleep(0.1)

        tasks = [asyncio.create_task(f(w)) for w in "ab" for f in (listen, mic)]
        for who, pcm in script:
            log(f"{who.upper()} starts speaking ({len(pcm) / 32000:.1f}s)")
            for i in range(0, len(pcm), CHUNK):
                queues[who].put_nowait(pcm[i:i + CHUNK])
            await asyncio.sleep(len(pcm) / 32000 + 7)  # speech, then time for the translation to play
        log("asking for the documents")
        await a.send(json.dumps({"type": "documents"}))
        d = await asyncio.wait_for(docs, 120)
        log("documents ready")
        for t in tasks:
            t.cancel()

    print("\n--- summary ---\n" + d["summary"])
    rx = d["prescription"] or {}
    print("\n--- prescription ---\n" + json.dumps({k: rx.get(k) for k in ("medicines", "warnings", "follow_up")},
                                                ensure_ascii=False, indent=1))
    print(f"patient text ({rx.get('patient_lang')}): {rx.get('patient_text')}")
    print("\n--- clinical note ---\n" + d["note"])
    fhir = json.loads(urllib.request.urlopen(f"{url}/api/rooms/{room}/fhir").read())
    kinds = [e["resource"]["resourceType"] for e in fhir["entry"]]
    print(f"\nFHIR {fhir['resourceType']} ({fhir['type']}): {kinds}")
    note = urllib.request.urlopen(f"{url}/api/rooms/{room}/voice-note").read()
    print(f"voice note: {len(note) / 32000:.1f}s of audio")
    rx_ok = any("paracetamol" in m["name"].lower() for m in rx.get("medicines", []))

    for who, other in (("b", "A"), ("a", "B")):
        g = got[who]
        print(f"{who.upper()} received {g['original'] / 32000:.1f}s of {other}'s original voice, "
              f"{g['translated'] / 32000:.1f}s of translated speech, {g['turns']} translated turns.")
    print(f"doctor confirmed {got['b']['confirms']} dose turn(s); prescription has paracetamol: {rx_ok}")
    ok = (all(got[w]["turns"] and got[w]["translated"] and got[w]["original"] for w in "ab")
          and got["b"]["confirms"] >= 1 and rx_ok and fhir["type"] == "document" and len(note) > 32000)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--a", default="Hindi")
    p.add_argument("--b", default="Tamil")
    args = p.parse_args()
    sys.exit(asyncio.run(run(args.url, args.a, args.b)))
