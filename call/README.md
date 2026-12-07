# Ek Awaaz Call

A live call between a patient and a doctor who don't share a language. Each person speaks their own
language, and the other hears the translation in the speaker's own cloned voice. Pause after a sentence
and the translation starts playing about 2 seconds later. A patient without a smartphone can join from any
phone, even a basic one.

## What it does

| | |
|---|---|
| **Live translated call** | Browser to browser, 22 Indian languages. 12 are spoken; the other 10 (Urdu, Nepali, Konkani, Maithili, Santali, Manipuri, Bodo, Dogri, Kashmiri, Sindhi) are translated on screen because there's no voice for them yet. |
| **Safety check before it's spoken** | Any sentence with a medicine, dose, number or critical fact is translated back into the speaker's language and compared with what they said. If something was added, dropped or changed, the speaker sees it and decides: send it, or say it again. |
| **Dose confirmation** | When the doctor gives a dose, it's held until the doctor has read the read-back and tapped Send. The doctor can turn this off. A dose without a unit ("paracetamol 250") is flagged in code, because in testing the LLM check let it through. |
| **"Say that again" instead of guessing** | If the speech looks misheard, the turn isn't passed on. Phone callers can't tap a button, so they're asked out loud to repeat. |
| **Medical vocabulary** | Speech-to-text runs on Saaras v4 with 50 medical keyterms (drug names, units) in doctor calls. |
| **Records after the call** | A summary in both languages; the medicines as cards; a clinical note for the doctor in English; a FHIR R4 document for ABDM-style health records. |
| **Medicine reminders** | Calendar reminders at the times the doctor said, the list on WhatsApp, and a voice note of the instructions in the patient's language. With the doctor's consent, it's in the doctor's own voice. |
| **Phone calls** | Through Twilio: the doctor's screen calls the patient's phone, or the patient dials in and types a 6-digit code. |
| **Simulated basic phone** | Works with no Twilio account: "📱 Simulated phone" on the call screen gives a one-time link to a basic phone in the browser. It joins through the same Media Stream route and audio format (8 kHz μ-law) as a real phone call, and hears only the translation. |

Prescriptions are never written by the LLM alone. Doses are extracted into fields, any unit the
conversation never contained is replaced with "(unit not said)", and the patient's instructions are built
from those fields and machine-translated. In testing, an LLM asked to write them added "250 mg" where the
doctor had said only "250".

## Run it

```bash
pip install -r call/requirements.txt
uvicorn call.server:app --port 8000          # from the repo root; reads SARVAM_API_KEY from .env
```

Open http://localhost:8000, start a call, and open the invite link on a second device. Phones only allow the
microphone over HTTPS, so for a phone on the same Wi-Fi either deploy it, or tunnel it with
`cloudflared tunnel --url http://localhost:8000` (or ngrok) and use the https link it prints.

**Deploy:** [render.yaml](../render.yaml) deploys it on Render (New → Blueprint). Any host that keeps a
process running and supports WebSockets works. Vercel serverless functions can't hold a call open. Rooms are
held in memory, so run a single instance.

## Phone calls (Twilio)

The phone features stay hidden until these four environment variables are set:

| Variable | Value |
|---|---|
| `TWILIO_ACCOUNT_SID` | From the Twilio console |
| `TWILIO_AUTH_TOKEN` | From the Twilio console; also used to check that webhooks really come from Twilio |
| `TWILIO_PHONE_NUMBER` | The Twilio number, e.g. `+15551234567` |
| `PUBLIC_URL` | Where Twilio can reach this server, e.g. `https://ek-awaaz-call.onrender.com` |

In the Twilio console, set the number's **A call comes in** webhook to `POST {PUBLIC_URL}/phone/incoming`.
A trial account can only call numbers you've verified in the console. For Indian numbers, Twilio needs the
Indian calling permissions turned on (Voice → Settings → Geo permissions).

How it works: Twilio sends the caller's audio over a Media Stream (8 kHz μ-law over a WebSocket). The server
converts it to 16 kHz PCM, and the caller is one more person in the room. The caller hears only the
translation, not the other person's original voice. While a translation plays to the handset, the caller's
mic is muted so the phone's own speaker isn't translated back. No Twilio SDK is used: plain HTTPS and the
documented Media Streams messages ([phone.py](phone.py)).

## How a turn works

```
mic (browser, or phone via Twilio) ─► 16 kHz PCM ─► Sarvam streaming speech-to-text (Saaras v4, medical keyterms)
                                                      │  voice activity detection: END_SPEECH = turn over
                                                      ▼
                                 translation (Sarvam-Translate → Sarvam-105B), with critical facts
                                                      ▼
                 dose or number? ─► safety check: back-translation + comparison (+ unit check in code)
                                     │ problem, or a doctor's dose ─► held until the speaker confirms
                                                      ▼
                Sarvam streaming voice cloning (Bulbul stock voice until the clone sample exists)
                                                      ▼
                            PCM chunks ─► the listener's browser or phone plays them as they arrive
```

- **Original voice:** while you talk, the other person hears your real voice quietly. It ducks under the
  translation.
- **Voice cloning:** the server collects your first ~4 seconds of speech (across sentences) as the sample.
  Until then a stock voice is used.
- **No feedback loop:** without earphones, your mic sends silence while your device plays audio. Turning on
  🎧 Earphones keeps the mic open.

## Measured latency

From the moment the speaker stops talking to the first translated audio (`sim.py` and `browser_test.py`):

| Run | Hindi → Tamil | Tamil → Hindi |
|---|---|---|
| Simulated clients | 2.4 s, 1.7 s | 2.2 s |
| Two real browsers | 2.3 s | 2.1 s |

Typical split: speech recognised 0.2 s, translated 1.0–1.3 s, first sound 0.7–1.1 s. The safety check adds
about 1–1.5 s, and only on sentences with numbers or critical facts (3.6–3.9 s measured). A dose the doctor
confirms waits for the tap, so it has no latency figure.

For comparison, the single-request version (`/api/turn`) needs 2.5 s (median) on the server for a short
sentence ([eval/LATENCY.md](../eval/LATENCY.md)), plus pressing stop, uploading and downloading the clip.

## Tests

| Script | What it checks | Needs |
|---|---|---|
| `python call/sim.py` | Two simulated people over the real WebSocket protocol, both directions. The doctor's dose must come back for confirmation first. Then the summary, prescription, clinical note, FHIR record and voice note | Server running |
| `python call/phone_sim.py` | Plays Twilio's part: signed webhooks (unsigned refused, wrong code retried, code single-use), then a μ-law Media Stream. A Hindi caller talks to an English-speaking doctor in the browser, both directions | Server started with test Twilio settings (see the script) |
| `python call/phone_browser_test.py` | The simulated phone in a real browser, on a server with no Twilio settings: Hindi from the "phone" reaches the doctor in English, and the doctor's English reply reaches the phone | Server running, Playwright |
| `python call/browser_test.py` | Two real Chromium instances with synthesized speech as fake microphones: start, join, the doctor's dose confirm card, every records tab. Saves screenshots | Server running, Playwright |

All four pass. They use real Sarvam API calls (a few cents each) and no Twilio account.

## Files

| File | What it is |
|---|---|
| `server.py` | FastAPI app: rooms, the call WebSocket, the speech pipeline, the safety check, records, phone routes |
| `phone.py` | Twilio: μ-law codec, webhook signatures, TwiML, dial-out |
| `static/call.html` | The whole client: start, join, call screen, confirm card, records |
| `static/phone.html` | The simulated basic phone |
| `static/mic-worklet.js` | Mic capture: downsamples to 16 kHz PCM in 100 ms chunks |
| `../api/_sarvam.py` | Shared with the other apps: translation, safety check, prescription, note, FHIR |
