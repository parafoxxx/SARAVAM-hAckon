"""Ek Awaaz Call: a live phone-style call between two people who don't share a language.

Each participant's browser streams 16 kHz PCM from the mic over a WebSocket. For each speaker the
server keeps a Sarvam streaming speech-to-text session with voice activity detection: the
END_SPEECH signal marks the end of a turn. The finished sentence goes through Ek Awaaz's two-pass
translation and is streamed back as speech to the other person in the speaker's cloned voice.
While someone talks, their original voice is also relayed, quietly, so it feels like a call.

Binary frames, both directions: 1 kind byte + 16-bit little-endian mono PCM at 16 kHz.
  browser -> server  kind 0: mic audio
  server -> browser  kind 1: the other person's original voice
                     kind 2: translated speech for you
Everything else is JSON text frames (see the client in static/call.html).

Run: uvicorn call.server:app --port 8000   (from the repo root)
"""

import asyncio
import base64
import io
import os
import secrets
import sys
import time
import wave
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sarvamai import AsyncSarvamAI

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
import _sarvam as s  # noqa: E402

RATE = 16000
BYTES_PER_SEC = RATE * 2
PRE_ROLL = int(0.4 * BYTES_PER_SEC)  # audio kept from before VAD notices speech
MIN_REF = int(4 * BYTES_PER_SEC)  # voice needed before cloning starts
MAX_REF = int(12 * BYTES_PER_SEC)
MAX_UTTERANCE = 20 * BYTES_PER_SEC
STOCK_VOICES = {"male": "shubh", "female": "ritu"}


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
SYNC = s.client()
ASYNC = AsyncSarvamAI(api_subscription_key=os.environ["SARVAM_API_KEY"])


def to_wav(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


@dataclass
class Person:
    ws: WebSocket
    slot: str  # "a" (started the call) or "b" (joined by link)
    name: str
    lang: str
    voice: str  # "male" | "female": stock voice used until the clone sample exists
    room: "Room"
    audio_in: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=200))
    turns: asyncio.Queue = field(default_factory=asyncio.Queue)
    ring: deque = field(default_factory=deque)
    ring_bytes: int = 0
    utterance: bytearray = field(default_factory=bytearray)
    last_utterance: bytes = b""
    in_speech: bool = False
    speech_end_at: float = 0.0
    ref_audio: str | None = None  # base64 wav
    ref_text: str | None = None
    ref_parts: list = field(default_factory=list)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    speak_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one translation plays at a time
    tasks: list = field(default_factory=list)

    def public(self):
        return {"slot": self.slot, "name": self.name, "lang": self.lang, "cloned": self.ref_audio is not None}


@dataclass
class Room:
    id: str
    scenario: str
    people: dict = field(default_factory=dict)
    turns: list = field(default_factory=list)
    created: float = field(default_factory=time.time)

    def other(self, p):
        return self.people.get("b" if p.slot == "a" else "a")


ROOMS: dict[str, Room] = {}
app = FastAPI(title="Ek Awaaz Call")
STATIC = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def home():
    return FileResponse(STATIC / "call.html")


@app.get("/c/{room_id}")
def call_page(room_id: str):
    return FileResponse(STATIC / "call.html")


@app.post("/api/rooms")
def create_room(body: dict):
    scenario = body.get("scenario", "doctor")
    if scenario not in s.SCENARIOS:
        raise HTTPException(400, "Unknown scenario")
    for rid in [r for r, room in ROOMS.items() if not room.people and time.time() - room.created > 3600]:
        del ROOMS[rid]  # forget empty rooms after an hour
    room = Room(id=secrets.token_urlsafe(6), scenario=scenario)
    ROOMS[room.id] = room
    return {"room": room.id}


@app.get("/api/rooms/{room_id}")
def room_info(room_id: str):
    room = ROOMS.get(room_id)
    if not room:
        raise HTTPException(404, "This call link has expired")
    return {"scenario": room.scenario, "people": [p.public() for p in room.people.values()],
            "languages": list(s.LANG_CODES)}


async def summarize_room(room):
    """Bilingual summary. Languages come from the turns, so it still works after both have hung up."""
    langs = {}
    for t in room.turns:  # each turn names the speaker's language and the listener's
        langs.setdefault(t["slot"], t["src"])
        langs.setdefault("b" if t["slot"] == "a" else "a", t["tgt"])
    return await asyncio.to_thread(s.summarize, SYNC, room.turns, langs["a"], langs["b"], room.scenario)


@app.post("/api/rooms/{room_id}/summary")
async def room_summary(room_id: str):
    room = ROOMS.get(room_id)
    if not room:
        raise HTTPException(404, "This call has expired")
    if not room.turns:
        return {"summary": "Nothing was said on this call."}
    return {"summary": await summarize_room(room)}


@app.get("/api/languages")
def languages():
    return JSONResponse({"languages": list(s.LANG_CODES), "scenarios": list(s.SCENARIOS),
                         "face_to_face_url": os.environ.get("FACE_TO_FACE_URL")})


# ---------- sending ----------

async def send_json(p, msg):
    if p is None:
        return
    try:
        async with p.send_lock:
            await p.ws.send_json(msg)
    except Exception:
        pass


async def send_audio(p, kind, pcm):
    if p is None or not pcm:
        return
    try:
        async with p.send_lock:
            await p.ws.send_bytes(bytes([kind]) + pcm)
    except Exception:
        pass


async def broadcast(room, msg):
    await asyncio.gather(*(send_json(p, msg) for p in list(room.people.values())))


# ---------- per-speaker pipeline ----------

async def stt_loop(p):
    """Streams p's mic into Sarvam speech-to-text, reconnecting if the socket drops."""
    failures = 0
    while True:
        try:
            async with ASYNC.speech_to_text_streaming.connect(
                language_code=s.LANG_CODES[p.lang], model="saaras:v3", mode="transcribe",
                sample_rate=str(RATE), input_audio_codec="pcm_s16le",
                vad_signals="true", high_vad_sensitivity=os.environ.get("VAD_HIGH", "false"),
            ) as stt:
                sender = asyncio.create_task(stt_send(p, stt))
                try:
                    async for msg in stt:
                        await on_stt_message(p, msg)
                finally:
                    sender.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            failures += 1
            print(f"[{p.room.id}/{p.slot}] speech-to-text reconnecting: {type(e).__name__}: {e}")
            if failures == 3:
                err = str(e).lower()
                reason = "out of API credits" if any(w in err for w in ("402", "quota", "credit")) else "not reachable"
                await send_json(p, {"type": "notice", "text": f"The speech service is {reason}. Retrying…"})
            await asyncio.sleep(min(30, 2 ** failures))
            continue
        failures = 0


async def stt_send(p, stt):
    while True:
        pcm = await p.audio_in.get()
        await stt.transcribe(audio=base64.b64encode(pcm).decode(), encoding="audio/wav", sample_rate=RATE)


async def on_stt_message(p, msg):
    room = p.room
    if msg.type == "events":
        signal = getattr(msg.data, "signal_type", None)
        if signal == "START_SPEECH" and not p.in_speech:
            p.in_speech = True
            p.utterance = bytearray(b"".join(p.ring))
            await send_audio(room.other(p), 1, bytes(p.utterance))  # catch the listener up on the pre-roll
            await broadcast(room, {"type": "speaking", "slot": p.slot, "on": True})
        elif signal == "END_SPEECH" and p.in_speech:
            p.in_speech = False
            p.speech_end_at = time.time()
            p.last_utterance = bytes(p.utterance)
            await broadcast(room, {"type": "speaking", "slot": p.slot, "on": False})
    elif msg.type == "data":
        text = (getattr(msg.data, "transcript", "") or "").strip()
        if text:
            await p.turns.put((text, p.last_utterance, p.speech_end_at or time.time(), time.time()))
    elif msg.type == "error":
        print(f"[{room.id}/{p.slot}] speech-to-text error: {msg.data}")


async def turn_worker(p):
    while True:
        text, utterance, ended_at, heard_at = await p.turns.get()
        try:
            await handle_turn(p, text, utterance, ended_at, heard_at)
        except Exception as e:
            print(f"[{p.room.id}/{p.slot}] turn failed: {type(e).__name__}: {e}")
            await send_json(p, {"type": "notice", "text": "That sentence could not be translated. Please say it again."})


async def handle_turn(p, text, utterance, ended_at, heard_at):
    room = p.room
    listener = room.other(p)
    turn_id = secrets.token_hex(4)
    if p.ref_audio is None and utterance:
        # Short phrases are poor clone samples, so collect sentences until there is enough voice.
        p.ref_parts.append((utterance, text))
        if sum(len(a) for a, _ in p.ref_parts) >= MIN_REF:
            gap = b"\0" * int(0.25 * BYTES_PER_SEC)
            pcm = gap.join(a for a, _ in p.ref_parts)[:MAX_REF]
            p.ref_audio = base64.b64encode(to_wav(pcm)).decode()
            p.ref_text = " ".join(t for _, t in p.ref_parts)
            p.ref_parts = []
            await broadcast(room, {"type": "voice", "slot": p.slot, "cloned": True})
    await broadcast(room, {"type": "heard", "id": turn_id, "slot": p.slot, "original": text, "src": p.lang})
    if listener is None:
        await send_json(p, {"type": "notice", "text": "The other person hasn't joined yet."})
        return

    tgt = listener.lang
    t0 = time.time()
    translated, facts, english, extras = await asyncio.to_thread(
        s.translate, SYNC, text, p.lang, tgt, room.turns, room.scenario)
    translated_at = time.time()
    links = [s.action_link(a) for a in extras.get("actions", [])]
    turn = {"id": turn_id, "who": p.slot.upper(), "slot": p.slot, "src": p.lang, "tgt": tgt, "original": text,
            "translated": translated, "english": english or (text if p.lang == "English" else ""),
            "facts": facts, "emergency": extras.get("emergency", False),
            "actions": [{"label": lbl, "url": url} for lbl, url in (x for x in links if x)]}
    room.turns.append(turn)
    await broadcast(room, {"type": "turn", **turn})
    # Speak in the background so the next sentence can be translated while this one plays.
    # speak_lock is first-come first-served, so sentences still play in order.
    asyncio.create_task(finish_turn(p, listener, turn, ended_at, heard_at, t0, translated_at))


async def finish_turn(p, listener, turn, ended_at, heard_at, t0, translated_at):
    turn_id = turn["id"]
    first_audio_at = await speak_to(listener, p, turn["translated"], turn["tgt"], turn_id)
    metrics = {"transcribe": heard_at - ended_at, "translate": translated_at - t0,
               "voice": (first_audio_at - translated_at) if first_audio_at else None,
               "total": (first_audio_at - ended_at) if first_audio_at else None}
    turn["metrics"] = metrics
    await broadcast(p.room, {"type": "metrics", "id": turn_id, **metrics})


async def speak_to(listener, speaker, text, lang, turn_id):
    """Streams text as speech to listener, in the speaker's cloned voice when there is a sample.
    Returns when the first audio was sent (None if none was)."""
    async with listener.speak_lock:
        await send_json(listener, {"type": "tts", "id": turn_id, "on": True, "cloned": speaker.ref_audio is not None})
        first = None
        if speaker.ref_audio:
            try:
                first = await stream_clone(listener, speaker, text, lang)
            except Exception as e:
                print(f"[{listener.room.id}] cloned voice failed, using stock voice: {type(e).__name__}: {e}")
        if first is None:
            first = await stream_stock(listener, speaker, text, lang)
        await send_json(listener, {"type": "tts", "id": turn_id, "on": False})
        return first


async def pump_audio(ws, listener):
    first, carry = None, b""
    async with asyncio.timeout(60):
        while True:
            msg = await ws.recv()
            data = getattr(msg, "data", None)
            audio = getattr(data, "audio", None)
            if audio:
                pcm = carry + base64.b64decode(audio)
                cut = len(pcm) - len(pcm) % 2
                pcm, carry = pcm[:cut], pcm[cut:]
                first = first or time.time()
                await send_audio(listener, 2, pcm)
            elif getattr(data, "event_type", None) == "final":
                return first
            elif msg.type == "error":
                raise RuntimeError(getattr(data, "message", None) or str(data))


async def stream_clone(listener, speaker, text, lang):
    async with ASYNC.voice_cloning_streaming.connect(send_completion_event="true") as ws:
        await ws._send({"type": "config", "data": {
            "target_language_code": s.LANG_CODES[lang], "ref_audio": speaker.ref_audio,
            "ref_text": (speaker.ref_text or "")[:500], "output_audio_codec": "linear16",
            "speech_sample_rate": RATE}})
        await ws._send({"type": "text", "data": {"text": text[:1000]}})
        await ws._send({"type": "flush"})
        return await pump_audio(ws, listener)


async def stream_stock(listener, speaker, text, lang):
    async with ASYNC.text_to_speech_streaming.connect(model="bulbul:v3", send_completion_event="true") as ws:
        await ws.configure(target_language_code=s.LANG_CODES[lang], speaker=STOCK_VOICES.get(speaker.voice, "shubh"),
                           output_audio_codec="linear16", speech_sample_rate=RATE)
        await ws.convert(text[:1500])
        await ws.flush()
        return await pump_audio(ws, listener)


def on_mic(p, pcm):
    """Queue mic audio for speech-to-text, keep the pre-roll ring, relay live speech to the listener."""
    p.ring.append(pcm)
    p.ring_bytes += len(pcm)
    while p.ring_bytes > PRE_ROLL and len(p.ring) > 1:
        p.ring_bytes -= len(p.ring.popleft())
    if p.in_speech:
        if len(p.utterance) < MAX_UTTERANCE:
            p.utterance.extend(pcm)
        asyncio.create_task(send_audio(p.room.other(p), 1, pcm))
    try:
        p.audio_in.put_nowait(pcm)
    except asyncio.QueueFull:  # speech-to-text has stalled; drop rather than fall further behind
        pass


# ---------- websocket ----------

@app.websocket("/ws/{room_id}")
async def call_socket(ws: WebSocket, room_id: str):
    await ws.accept()
    room = ROOMS.get(room_id)
    if room is None:
        await ws.send_json({"type": "error", "text": "This call link has expired. Start a new call."})
        return await ws.close()
    hello = await ws.receive_json()
    lang = hello.get("lang")
    if lang not in s.LANG_CODES:
        await ws.send_json({"type": "error", "text": "Pick a language first."})
        return await ws.close()
    slot = "a" if "a" not in room.people else "b" if "b" not in room.people else None
    if slot is None:
        await ws.send_json({"type": "error", "text": "This call already has two people."})
        return await ws.close()

    p = Person(ws=ws, slot=slot, name=(hello.get("name") or ("Patient" if slot == "a" else "Doctor"))[:40],
               lang=lang, voice=hello.get("voice", "male"), room=room)
    room.people[slot] = p
    p.tasks = [asyncio.create_task(stt_loop(p)), asyncio.create_task(turn_worker(p))]
    await send_json(p, {"type": "joined", "slot": slot, "room": room.id, "scenario": room.scenario,
                        "people": [x.public() for x in room.people.values()], "turns": room.turns})
    other = room.other(p)
    if other:
        await send_json(other, {"type": "peer", "person": p.public()})
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                data = msg["bytes"]
                if data[0] == 0 and len(data) > 1:
                    on_mic(p, data[1:])
            elif msg.get("text"):
                await on_control(p, msg["text"])
    except WebSocketDisconnect:
        pass
    finally:
        for t in p.tasks:
            t.cancel()
        room.people.pop(slot, None)
        await broadcast(room, {"type": "peer_left", "slot": slot})


async def on_control(p, raw):
    import json

    msg = json.loads(raw)
    room = p.room
    if msg.get("type") == "summary":
        if not room.turns:
            return await send_json(p, {"type": "summary", "text": "Nothing has been said yet."})
        await broadcast(room, {"type": "summary_pending"})
        await broadcast(room, {"type": "summary", "text": await summarize_room(room)})
    elif msg.get("type") == "lang" and msg.get("lang") in s.LANG_CODES:
        p.lang = msg["lang"]
        for t in p.tasks[:1]:
            t.cancel()  # restart speech-to-text in the new language
        p.tasks[0] = asyncio.create_task(stt_loop(p))
        await broadcast(room, {"type": "peer", "person": p.public()})
