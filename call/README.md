# Ek Awaaz Call

A live call between two people who don't share a language. A patient starts a call and sends the link to a
doctor. Each person speaks their own language, and the other hears the translation in the speaker's own
cloned voice. Pause after a sentence and the translation starts playing about 2 seconds later.

## Run it

```bash
pip install -r call/requirements.txt
uvicorn call.server:app --port 8000          # from the repo root; reads SARVAM_API_KEY from .env
```

Open http://localhost:8000, start a call, and open the invite link on a second device. Phones only allow the
microphone over HTTPS, so for a phone on the same Wi-Fi either deploy it, or tunnel it with
`cloudflared tunnel --url http://localhost:8000` (or ngrok) and use the https link it prints.

**Deploy:** any host that keeps a process running and supports WebSockets (Render, Railway, Fly.io). The
start command is `uvicorn call.server:app --host 0.0.0.0 --port $PORT`, and `SARVAM_API_KEY` is set as an
environment variable. Vercel serverless functions can't hold a call open, so the call server can't run there.
Rooms are held in memory, so run a single instance.

## How a turn works

```
browser mic ─► 16 kHz PCM over WebSocket ─► Sarvam streaming speech-to-text (Saaras v3)
                                              │  voice activity detection: END_SPEECH = turn over
                                              ▼
                           two-pass translation (Sarvam-Translate → Sarvam-105B), with critical facts
                                              ▼
           Sarvam streaming voice cloning (Bulbul stock voice until the clone sample exists)
                                              ▼
                     PCM chunks over WebSocket ─► other person's browser plays them as they arrive
```

- **Original voice:** while you talk, the other person hears your real voice quietly. It ducks under the
  translation.
- **Voice cloning:** the server collects your first ~4 seconds of speech (across sentences) as the sample.
  Until then a stock voice is used.
- **No feedback loop:** without earphones, your mic sends silence while your device plays audio. This keeps
  the translation from being picked up and translated back. Turning on 🎧 Earphones keeps the mic open.
- **Ordering:** the next sentence is translated while the previous one is still playing. Playback stays in order.

## Measured latency

From the moment the speaker stops talking to the first translated audio (`sim.py` and `browser_test.py`):

| Run | Hindi → Tamil | Tamil → Hindi |
|---|---|---|
| Simulated clients | 2.4 s, 1.7 s | 2.2 s |
| Two real browsers | 2.3 s | 2.1 s |

Typical split: speech recognised 0.2 s, translated 1.0–1.3 s, first sound 0.7–1.1 s.

For comparison, the single-request version (`/api/turn`) needs 2.5 s (median) on the server for the same kind of short
sentence ([eval/LATENCY.md](../eval/LATENCY.md)). That doesn't count the steps around it: pressing stop, uploading
the recording, and downloading the finished clip. On short sentences, the call is not faster per sentence.
It wins in three ways:
- **No buttons:** turn-taking happens automatically when you pause.
- **No upload wait:** speech-to-text has already processed the audio while you were talking.
- **Playback starts on the first chunk:** with the single-request version, the listener waits for the whole
  clip, which takes longer the longer the sentence.

The biggest remaining cost is translation. The two-pass pipeline is no more accurate than Sarvam-105B alone on
the benchmark ([eval/RESULTS.md](../eval/RESULTS.md)), and the extra pass adds about 0.7 s whenever the speaker
isn't speaking English.

## Tests

| Script | What it checks | Needs |
|---|---|---|
| `python call/sim.py` | Two simulated people over the real WebSocket protocol, both directions, with latency per turn | Server running |
| `python call/browser_test.py` | Two real Chromium instances with synthesized speech as fake microphones: start, join by link, transcripts on both sides, summary. Saves screenshots | Server running, Playwright |

## Files

| File | What it is |
|---|---|
| `server.py` | FastAPI app: rooms, the call WebSocket, the streaming speech pipeline |
| `static/call.html` | The whole client: start, join, in-call screen, summary |
| `static/mic-worklet.js` | Mic capture: downsamples to 16 kHz PCM in 100 ms chunks |
