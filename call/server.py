"""Ek Awaaz Call: a live call between two people who don't share a language, built for doctor and patient.

Each participant's browser streams 16 kHz PCM from the mic over a WebSocket (a phone caller comes in
through Twilio instead, see phone.py). For each speaker the server keeps a Sarvam streaming
speech-to-text session with voice activity detection: the END_SPEECH signal marks the end of a turn.
The sentence goes through Ek Awaaz's two-pass translation, then a safety check (a literal read-back
plus a check for anything added, dropped or changed). Turns that pass are streamed to the listener as
speech in the speaker's cloned voice. Turns that fail, and a doctor's dose instructions, wait until the
speaker confirms the read-back on screen.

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
import json
import os
import secrets
import sys
import time
import urllib.parse
import wave
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sarvamai import AsyncSarvamAI

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _sarvam as s  # noqa: E402
import phone  # noqa: E402

RATE = 16000
BYTES_PER_SEC = RATE * 2
CHUNK = 3200  # 100 ms
PRE_ROLL = int(0.4 * BYTES_PER_SEC)  # audio kept from before VAD notices speech
MIN_REF = int(4 * BYTES_PER_SEC)  # voice needed before cloning starts
MAX_REF = int(12 * BYTES_PER_SEC)
MAX_UTTERANCE = 20 * BYTES_PER_SEC
STOCK_VOICES = {"male": "shubh", "female": "ritu"}
ECHO_TAIL = 0.4  # seconds a phone caller's mic stays muted after their audio ends
MAX_DIALS = 3  # outbound phone calls per room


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


def has_voice(lang):
    return lang in s.LANG_CODES


@dataclass
class Person:
    ws: WebSocket
    slot: str  # "a" (started the call) or "b" (joined)
    name: str
    lang: str
    voice: str  # "male" | "female": stock voice used until the clone sample exists
    role: str  # "patient" | "doctor" | "other"
    room: "Room"
    kind: str = "web"  # "web" | "phone"
    stream_sid: str = ""  # phone only
    call_sid: str = ""
    play_until: float = 0.0  # phone only: when the audio we sent ends playing
    mic_buf: bytearray = field(default_factory=bytearray)
    out_carry: bytes = b""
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
        return {"slot": self.slot, "name": self.name, "lang": self.lang, "cloned": self.ref_audio is not None,
                "role": self.role, "kind": self.kind, "voice_out": has_voice(self.lang)}

    async def send_json(self, msg):
        if self.kind != "web":
            return  # a phone has no screen
        try:
            async with self.send_lock:
                await self.ws.send_json(msg)
        except Exception:
            pass

    async def send_audio(self, kind, pcm):
        if not pcm:
            return
        try:
            if self.kind == "web":
                async with self.send_lock:
                    await self.ws.send_bytes(bytes([kind]) + pcm)
            elif kind == 2:  # phones get the translation only, not the other side's original voice
                pcm = self.out_carry + pcm
                cut = len(pcm) - len(pcm) % 4
                pcm, self.out_carry = pcm[:cut], pcm[cut:]
                ulaw = phone.pcm16k_to_ulaw8k(pcm)
                self.play_until = max(time.time(), self.play_until) + len(ulaw) / 8000
                async with self.send_lock:
                    await self.ws.send_json({"event": "media", "streamSid": self.stream_sid,
                                             "media": {"payload": base64.b64encode(ulaw).decode()}})
        except Exception:
            pass


@dataclass
class Room:
    id: str
    scenario: str
    people: dict = field(default_factory=dict)
    turns: list = field(default_factory=list)
    pending: dict = field(default_factory=dict)  # turn id -> held turn waiting for the speaker to confirm
    voices: dict = field(default_factory=dict)  # slot -> (ref wav base64, ref text), kept after people leave
    roles: dict = field(default_factory=dict)  # slot -> role, kept after people leave
    voice_consent: set = field(default_factory=set)  # slots that allow their voice for reminders
    confirm_doses: bool = True
    docs: dict | None = None
    dials: int = 0
    voice_note_cache: tuple = (None, b"")
    created: float = field(default_factory=time.time)

    def other(self, p):
        return self.people.get("b" if p.slot == "a" else "a")

    def live_turns(self):
        return [t for t in self.turns if t.get("status") != "cancelled"]


ROOMS: dict[str, Room] = {}
PHONE_TOKENS: dict[str, dict] = {}  # one-time token -> who is joining by phone
PHONE_PINS: dict[str, str] = {}  # 6-digit code typed on the phone -> token
REPEAT_PROMPTS: dict[str, str] = {}  # language -> "please say that again", translated once

app = FastAPI(title="Ek Awaaz Call")
STATIC = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def home():
    return FileResponse(STATIC / "call.html")


@app.get("/c/{room_id}")
def call_page(room_id: str):
    return FileResponse(STATIC / "call.html")


@app.get("/phone-sim")
def phone_sim_page():
    """A basic phone in the browser: joins through /phone/stream exactly as a Twilio call does."""
    return FileResponse(STATIC / "phone.html")


@app.get("/api/languages")
def languages():
    cfg = phone.config()
    return JSONResponse({
        "languages": [{"name": n, "voice": has_voice(n)} for n in s.ALL_LANG_CODES],
        "scenarios": list(s.SCENARIOS),
        "phone": {"enabled": cfg is not None, "number": cfg["TWILIO_PHONE_NUMBER"] if cfg else None},
        "face_to_face_url": os.environ.get("FACE_TO_FACE_URL"),
    })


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
    return {"scenario": room.scenario, "people": [p.public() for p in room.people.values()]}


def get_room(room_id):
    room = ROOMS.get(room_id)
    if not room:
        raise HTTPException(404, "This call has expired")
    return room


# ---------- documents: summary, prescription, clinical note, health record ----------

def room_langs(room):
    langs = {slot: p.lang for slot, p in room.people.items()}
    for t in room.live_turns():  # each turn names the speaker's language and the listener's
        langs.setdefault(t["slot"], t["src"])
        langs.setdefault("b" if t["slot"] == "a" else "a", t["tgt"])
    return langs


def patient_slot(room):
    for slot, role in room.roles.items():
        if role == "patient":
            return slot
    return "a"


async def make_documents(room):
    turns = room.live_turns()
    for t in turns:
        t["role"] = room.roles.get(t["slot"], "other").capitalize()
    langs = room_langs(room)
    patient_lang = langs.get(patient_slot(room)) or "Hindi"
    summary, prescription, note = await asyncio.gather(
        asyncio.to_thread(s.summarize, SYNC, turns, langs.get("a", "Hindi"), langs.get("b", "English"), room.scenario),
        asyncio.to_thread(s.extract_prescription, SYNC, turns, patient_lang),
        asyncio.to_thread(s.clinical_note, SYNC, turns, patient_lang),
        return_exceptions=True)
    for name, result in (("summary", summary), ("prescription", prescription), ("note", note)):
        if isinstance(result, Exception):
            print(f"[{room.id}] {name} failed: {type(result).__name__}: {result}")
    docs = {"summary": summary if isinstance(summary, str) else "Couldn't write the summary.",
            "prescription": prescription if isinstance(prescription, dict) else {"medicines": [], "warnings": [],
                                                                                   "follow_up": "", "patient_text": "",
                                                                                   "patient_lang": patient_lang},
            "note": note if isinstance(note, str) else "Couldn't write the note.",
            "patient_slot": patient_slot(room),
            "doctor_voice": any(room.roles.get(sl) == "doctor" and sl in room.voices for sl in room.voice_consent),
            "version": secrets.token_hex(4)}
    room.docs = docs
    return docs


@app.post("/api/rooms/{room_id}/documents")
async def room_documents(room_id: str):
    room = get_room(room_id)
    if not room.live_turns():
        return {"summary": "Nothing was said on this call.", "prescription": None, "note": ""}
    return room.docs or await make_documents(room)


@app.get("/api/rooms/{room_id}/voice-note")
async def voice_note(room_id: str):
    """The patient's instructions as audio they can keep and forward: in the doctor's own voice if the
    doctor agreed, otherwise a standard voice."""
    room = get_room(room_id)
    docs = room.docs or await make_documents(room)
    rx = docs["prescription"]
    text, lang = rx.get("patient_text"), rx.get("patient_lang")
    if not text:
        raise HTTPException(404, "No instructions were given on this call")
    if not has_voice(lang):
        raise HTTPException(400, f"Voice notes aren't available in {lang} yet")
    doctor = next((sl for sl in room.voice_consent if room.roles.get(sl) == "doctor" and sl in room.voices), None)

    def render():
        if doctor:
            ref_b64, ref_text = room.voices[doctor]
            audio_b64, _ = s.speak(SYNC, text, lang, base64.b64decode(ref_b64), ref_text)
            return audio_b64
        return SYNC.text_to_speech.convert(text=text[:1500], language_code=s.LANG_CODES[lang], model="bulbul:v3",
                                           speaker="ritu").audios[0]

    key = (docs["version"], doctor)
    if room.voice_note_cache[0] != key:  # playing it and then sharing it shouldn't pay for it twice
        room.voice_note_cache = (key, base64.b64decode(await asyncio.to_thread(render)))
    audio = room.voice_note_cache[1]
    return Response(audio, media_type="audio/wav",
                    headers={"Content-Disposition": 'attachment; filename="medicine-instructions.wav"'})


@app.get("/api/rooms/{room_id}/fhir")
async def fhir(room_id: str):
    room = get_room(room_id)
    docs = room.docs or await make_documents(room)
    langs = room_langs(room)
    people = [{"name": (room.people[sl].name if sl in room.people else role.capitalize()),
               "role": role, "lang": langs.get(sl, "")} for sl, role in room.roles.items()]
    bundle = s.fhir_bundle(room.id, people, docs["prescription"], docs["note"],
                           datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return Response(json.dumps(bundle, ensure_ascii=False, indent=2), media_type="application/fhir+json",
                    headers={"Content-Disposition": 'attachment; filename="consultation-fhir.json"'})


# ---------- sending ----------

async def broadcast(room, msg):
    await asyncio.gather(*(p.send_json(msg) for p in list(room.people.values())))


# ---------- per-speaker pipeline ----------

async def stt_loop(p):
    """Streams p's mic into Sarvam speech-to-text, reconnecting if the socket drops."""
    failures = 0
    medical = {"keyterms": json.dumps(s.MEDICAL_KEYTERMS)} if p.room.scenario == "doctor" else {}
    while True:
        try:
            # Saaras v4 hears drug names and doses better than v3 and takes medical keyterms.
            async with ASYNC.speech_to_text_streaming.connect(
                language_code=s.ALL_LANG_CODES[p.lang], model="saaras:v4", mode="transcribe",
                sample_rate=str(RATE), input_audio_codec="pcm_s16le",
                vad_signals="true", high_vad_sensitivity=os.environ.get("VAD_HIGH", "false"), **medical,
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
                await p.send_json({"type": "notice", "text": f"The speech service is {reason}. Retrying…"})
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
            other = room.other(p)
            if other:
                await other.send_audio(1, bytes(p.utterance))  # catch the listener up on the pre-roll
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
            await p.send_json({"type": "notice", "text": "That sentence could not be translated. Please say it again."})


async def remember_voice(p, utterance, text):
    """Short phrases are poor clone samples, so collect sentences until there is enough voice."""
    if p.ref_audio is not None or not utterance:
        return
    p.ref_parts.append((utterance, text))
    if sum(len(a) for a, _ in p.ref_parts) >= MIN_REF:
        gap = b"\0" * int(0.25 * BYTES_PER_SEC)
        pcm = gap.join(a for a, _ in p.ref_parts)[:MAX_REF]
        p.ref_audio = base64.b64encode(to_wav(pcm)).decode()
        p.ref_text = " ".join(t for _, t in p.ref_parts)
        p.ref_parts = []
        p.room.voices[p.slot] = (p.ref_audio, p.ref_text)
        await broadcast(p.room, {"type": "voice", "slot": p.slot, "cloned": True})


async def handle_turn(p, text, utterance, ended_at, heard_at):
    room = p.room
    listener = room.other(p)
    turn_id = secrets.token_hex(4)
    await remember_voice(p, utterance, text)
    await broadcast(room, {"type": "heard", "id": turn_id, "slot": p.slot, "original": text, "src": p.lang})
    if listener is None:
        await p.send_json({"type": "notice", "text": "The other person hasn't joined yet."})
        return

    tgt = listener.lang
    t0 = time.time()
    translated, facts, english, extras = await asyncio.to_thread(
        s.translate, SYNC, text, p.lang, tgt, room.live_turns(), room.scenario)
    english = english or (text if p.lang == "English" else "")

    # Safety check on anything with critical facts or numbers: read the translation back and look for
    # anything added, dropped or changed before the listener hears it.
    critical = bool(facts) or any(ch.isdigit() for ch in text + english)
    check = None
    if critical:
        try:
            check = await asyncio.to_thread(s.verify_turn, SYNC, text, p.lang, translated, tgt, english)
        except Exception as e:
            print(f"[{room.id}/{p.slot}] safety check failed: {type(e).__name__}: {e}")
    if p.role == "doctor" and room.scenario == "doctor":
        bare = s.unitless_doses(english)
        if bare:  # caught in code: the LLM check let "paracetamol 250" through in testing
            check = check or {"readback": "", "issues": [], "unclear": False}
            check["issues"] = [f"{n}: unit missing (mg? ml? tablets?)" for n in bare] + check["issues"]
    translated_at = time.time()
    unsure = bool(check and (check["issues"] or check["unclear"]))
    dose = (critical and p.role == "doctor" and room.confirm_doses
            and (facts or any(a.get("type") == "reminder" for a in extras.get("actions", []))))

    links = [s.action_link(a) for a in extras.get("actions", [])]
    turn = {"id": turn_id, "who": p.slot.upper(), "slot": p.slot, "src": p.lang, "tgt": tgt, "original": text,
            "translated": translated, "english": english, "facts": facts,
            "emergency": extras.get("emergency", False),
            "actions": [{"label": lbl, "url": url} for lbl, url in (x for x in links if x)],
            "checked": check is not None and not unsure, "status": "sent",
            "voice_out": has_voice(tgt)}
    room.turns.append(turn)
    room.docs = None  # the conversation changed, so documents need rewriting

    if unsure and p.kind == "phone":
        # A caller can't tap "confirm", so ask them to say it again rather than pass on a doubtful translation.
        turn["status"] = "cancelled"
        await broadcast(room, {"type": "cancelled", "id": turn_id, "reason": "unsure", **turn})
        asyncio.create_task(ask_to_repeat(p))
        return
    if unsure or dose:
        turn["status"] = "held"
        room.pending[turn_id] = {"speaker": p.slot, "ended_at": ended_at, "heard_at": heard_at, "t0": t0,
                                 "translated_at": translated_at}
        await broadcast(room, {"type": "turn", **turn})
        await p.send_json({"type": "confirm", "id": turn_id, "reason": "unsure" if unsure else "dose",
                           "readback": (check or {}).get("readback", ""), "issues": (check or {}).get("issues", []),
                           "unclear": bool(check and check["unclear"]), "facts": facts, "english": english})
        return
    await broadcast(room, {"type": "turn", **turn})
    # Speak in the background so the next sentence can be translated while this one plays.
    # speak_lock is first-come first-served, so sentences still play in order.
    asyncio.create_task(finish_turn(p, listener, turn, ended_at, heard_at, t0, translated_at))


async def confirm_turn(p, turn_id, ok):
    room = p.room
    held = room.pending.get(turn_id)
    if not held or held["speaker"] != p.slot:
        return
    del room.pending[turn_id]
    turn = next((t for t in room.turns if t["id"] == turn_id), None)
    if turn is None:
        return
    if not ok:
        turn["status"] = "cancelled"
        await broadcast(room, {"type": "cancelled", "id": turn_id, "reason": "speaker"})
        return
    turn["status"] = "sent"
    turn["confirmed"] = True
    await broadcast(room, {"type": "turn", **turn})
    listener = room.other(p)
    if listener:
        asyncio.create_task(finish_turn(p, listener, turn, None, held["heard_at"], held["t0"], time.time()))


async def finish_turn(p, listener, turn, ended_at, heard_at, t0, translated_at):
    turn_id = turn["id"]
    first_audio_at = await speak_to(listener, turn["translated"], turn["tgt"], turn_id, p)
    metrics = {"transcribe": (heard_at - ended_at) if ended_at else None, "translate": translated_at - t0,
               "voice": (first_audio_at - translated_at) if first_audio_at else None,
               "total": (first_audio_at - ended_at) if first_audio_at and ended_at else None}
    turn["metrics"] = metrics
    await broadcast(p.room, {"type": "metrics", "id": turn_id, **metrics})


async def ask_to_repeat(p):
    lang = p.lang
    if lang not in REPEAT_PROMPTS:
        english = "Sorry, I may have misheard that. Please say it again."
        REPEAT_PROMPTS[lang] = english if lang == "English" else (await asyncio.to_thread(
            SYNC.text.translate, input=english, source_language_code="en-IN",
            target_language_code=s.ALL_LANG_CODES[lang], model="sarvam-translate:v1")).translated_text
    await speak_to(p, REPEAT_PROMPTS[lang], lang, "repeat", None)


async def speak_to(listener, text, lang, turn_id, speaker=None):
    """Streams text as speech to listener, in the speaker's cloned voice when there is a sample.
    Returns when the first audio was sent (None if none was, e.g. a text-only language)."""
    if not has_voice(lang):
        await listener.send_json({"type": "tts", "id": turn_id, "on": False, "text_only": True})
        return None
    async with listener.speak_lock:
        cloned = bool(speaker and speaker.ref_audio)
        await listener.send_json({"type": "tts", "id": turn_id, "on": True, "cloned": cloned})
        first = None
        if cloned:
            try:
                first = await stream_clone(listener, speaker, text, lang)
            except Exception as e:
                print(f"[{listener.room.id}] cloned voice failed, using stock voice: {type(e).__name__}: {e}")
        if first is None:
            first = await stream_stock(listener, speaker.voice if speaker else "female", text, lang)
        await listener.send_json({"type": "tts", "id": turn_id, "on": False})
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
                await listener.send_audio(2, pcm)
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


async def stream_stock(listener, voice, text, lang):
    async with ASYNC.text_to_speech_streaming.connect(model="bulbul:v3", send_completion_event="true") as ws:
        await ws.configure(target_language_code=s.LANG_CODES[lang], speaker=STOCK_VOICES.get(voice, "ritu"),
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
        other = p.room.other(p)
        if other:
            asyncio.create_task(other.send_audio(1, pcm))
    try:
        p.audio_in.put_nowait(pcm)
    except asyncio.QueueFull:  # speech-to-text has stalled; drop rather than fall further behind
        pass


def default_role(room, slot):
    if room.scenario != "doctor":
        return "other"
    taken = set(room.roles.get(sl) for sl in room.people)
    return "patient" if "patient" not in taken else "doctor" if "doctor" not in taken else "other"


async def join(room, p):
    room.people[p.slot] = p
    room.roles[p.slot] = p.role
    p.tasks = [asyncio.create_task(stt_loop(p)), asyncio.create_task(turn_worker(p))]
    await p.send_json({"type": "joined", "slot": p.slot, "room": room.id, "scenario": room.scenario,
                       "people": [x.public() for x in room.people.values()],
                       "turns": [t for t in room.turns if t.get("status") != "cancelled"],
                       "confirm_doses": room.confirm_doses, "voice_consent": sorted(room.voice_consent)})
    other = room.other(p)
    if other:
        await other.send_json({"type": "peer", "person": p.public()})


async def leave(room, p):
    for t in p.tasks:
        t.cancel()
    if room.people.get(p.slot) is p:
        room.people.pop(p.slot, None)
    await broadcast(room, {"type": "peer_left", "slot": p.slot})
    # When the last web participant hangs up, end any phone leg too.
    if not any(x.kind == "web" for x in room.people.values()):
        for x in list(room.people.values()):
            if x.kind == "phone":
                await asyncio.to_thread(phone.hang_up, x.call_sid)


def free_slot(room):
    return "a" if "a" not in room.people else "b" if "b" not in room.people else None


# ---------- browser websocket ----------

@app.websocket("/ws/{room_id}")
async def call_socket(ws: WebSocket, room_id: str):
    await ws.accept()
    room = ROOMS.get(room_id)
    if room is None:
        await ws.send_json({"type": "error", "text": "This call link has expired. Start a new call."})
        return await ws.close()
    hello = await ws.receive_json()
    lang = hello.get("lang")
    if lang not in s.ALL_LANG_CODES:
        await ws.send_json({"type": "error", "text": "Pick a language first."})
        return await ws.close()
    slot = free_slot(room)
    if slot is None:
        await ws.send_json({"type": "error", "text": "This call already has two people."})
        return await ws.close()
    role = hello.get("role") if hello.get("role") in ("patient", "doctor", "other") else default_role(room, slot)
    p = Person(ws=ws, slot=slot, name=(hello.get("name") or role.capitalize())[:40], lang=lang,
               voice=hello.get("voice", "male"), role=role, room=room)
    await join(room, p)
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
                await on_control(p, json.loads(msg["text"]))
    except WebSocketDisconnect:
        pass
    finally:
        await leave(room, p)


async def on_control(p, msg):
    room = p.room
    kind = msg.get("type")
    if kind == "confirm":
        await confirm_turn(p, str(msg.get("id")), bool(msg.get("ok")))
    elif kind == "documents":
        if not room.live_turns():
            return await p.send_json({"type": "documents", "summary": "Nothing has been said yet.",
                                      "prescription": None, "note": ""})
        await broadcast(room, {"type": "documents_pending"})
        await broadcast(room, {"type": "documents", **(room.docs or await make_documents(room))})
    elif kind == "settings":
        if "confirm_doses" in msg and p.role == "doctor":
            room.confirm_doses = bool(msg["confirm_doses"])
        if "voice_consent" in msg:
            (room.voice_consent.add if msg["voice_consent"] else room.voice_consent.discard)(p.slot)
            room.docs = None
        await broadcast(room, {"type": "settings", "confirm_doses": room.confirm_doses,
                               "voice_consent": sorted(room.voice_consent)})
    elif kind in ("phone_invite", "dial"):
        await phone_invite(p, msg)
    elif kind == "phone_sim":
        await phone_sim_link(p, msg)


# ---------- phone participants (Twilio) ----------

def new_phone_token(room, msg):
    lang = msg.get("lang")
    if lang not in s.LANG_CODES:
        raise ValueError("Pick a language that has a voice: phone callers can only hear the translation.")
    token = secrets.token_urlsafe(16)
    PHONE_TOKENS[token] = {"room": room.id, "lang": lang, "name": (msg.get("name") or "Caller")[:40],
                           "role": msg.get("role") if msg.get("role") in ("patient", "doctor", "other") else
                           ("patient" if room.scenario == "doctor" else "other"),
                           "expires": time.time() + 1800}
    return token


async def phone_invite(p, msg):
    room = p.room
    if not phone.enabled():
        return await p.send_json({"type": "notice", "text": "Phone calls aren't set up on this server."})
    if free_slot(room) is None:
        return await p.send_json({"type": "notice", "text": "This call already has two people."})
    try:
        token = new_phone_token(room, msg)
    except ValueError as e:
        return await p.send_json({"type": "notice", "text": str(e)})
    if msg["type"] == "phone_invite":
        pin = next(c for c in (f"{secrets.randbelow(10 ** 6):06d}" for _ in range(50)) if c not in PHONE_PINS)
        PHONE_PINS[pin] = token
        return await p.send_json({"type": "phone_invite", "pin": pin, "number": phone.config()["TWILIO_PHONE_NUMBER"],
                                  "lang": msg["lang"]})
    number = str(msg.get("number") or "").replace(" ", "")
    if not phone.valid_number(number):
        return await p.send_json({"type": "notice", "text": "Enter the number with country code, e.g. +919876543210."})
    if room.dials >= MAX_DIALS:
        return await p.send_json({"type": "notice", "text": "This call has already dialled out 3 times."})
    room.dials += 1
    try:
        await asyncio.to_thread(phone.dial, number, token)
    except Exception as e:
        print(f"[{room.id}] dial failed: {type(e).__name__}: {e}")
        return await p.send_json({"type": "notice", "text": "Couldn't place the phone call. Check the number."})
    masked = number[:3] + "•" * (len(number) - 7) + number[-4:]
    await p.send_json({"type": "dialing", "number": masked})


async def phone_sim_link(p, msg):
    """A one-time link to the simulated basic phone. Works without Twilio, over the same stream protocol."""
    if free_slot(p.room) is None:
        return await p.send_json({"type": "notice", "text": "This call already has two people."})
    try:
        token = new_phone_token(p.room, msg)
    except ValueError as e:
        return await p.send_json({"type": "notice", "text": str(e)})
    await p.send_json({"type": "phone_sim", "url": f"/phone-sim?t={token}", "lang": msg["lang"]})


async def twilio_params(request: Request):
    """Parses and authenticates a Twilio webhook. Returns the form fields, or None if it isn't from Twilio."""
    if not phone.enabled():
        return None
    params = dict(urllib.parse.parse_qsl((await request.body()).decode()))
    url = phone.public_url(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    return params if phone.valid_signature(url, params, request.headers.get("X-Twilio-Signature", "")) else None


def xml(body):
    return Response(body, media_type="application/xml")


@app.post("/phone/incoming")
async def phone_incoming(request: Request):
    if await twilio_params(request) is None:
        raise HTTPException(403, "Not a Twilio request")
    return xml(phone.ask_for_code(int(request.query_params.get("attempt", 1))))


@app.post("/phone/code")
async def phone_code(request: Request):
    params = await twilio_params(request)
    if params is None:
        raise HTTPException(403, "Not a Twilio request")
    attempt = int(request.query_params.get("attempt", 1))
    token = PHONE_PINS.pop(params.get("Digits", ""), None)
    if not token or token not in PHONE_TOKENS:
        return xml(phone.wrong_code(attempt))
    return xml(phone.connect_stream(token))


@app.websocket("/phone/stream")
async def phone_stream(ws: WebSocket):
    """Twilio Media Stream: JSON messages carrying 8 kHz mu-law audio both ways."""
    await ws.accept()
    start = None
    while start is None:
        msg = json.loads(await ws.receive_text())
        if msg.get("event") == "start":
            start = msg["start"]
        elif msg.get("event") == "stop":
            return
    info = PHONE_TOKENS.pop((start.get("customParameters") or {}).get("token", ""), None)
    room = ROOMS.get(info["room"]) if info and info["expires"] > time.time() else None
    slot = free_slot(room) if room else None
    if slot is None:
        return await ws.close()
    p = Person(ws=ws, slot=slot, name=info["name"], lang=info["lang"], voice="female", role=info["role"],
               room=room, kind="phone", stream_sid=start["streamSid"], call_sid=start.get("callSid", ""))
    await join(room, p)
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            event = msg.get("event")
            if event == "media" and msg["media"].get("track", "inbound") == "inbound":
                p.mic_buf.extend(phone.ulaw8k_to_pcm16k(base64.b64decode(msg["media"]["payload"])))
                while len(p.mic_buf) >= CHUNK:
                    pcm = bytes(p.mic_buf[:CHUNK])
                    del p.mic_buf[:CHUNK]
                    # A handset hears its own speaker, so mute the caller while their translation plays.
                    on_mic(p, b"\0" * CHUNK if time.time() < p.play_until + ECHO_TAIL else pcm)
            elif event == "stop":
                break
    except WebSocketDisconnect:
        pass
    finally:
        await leave(room, p)
