# 🗣️ Ek Awaaz

**Speak your language. They hear theirs, in your own voice.**

A live two-way interpreter for people who don't share a language: a migrant worker and a doctor, a tenant and a landlord, a nurse and a patient's family. Each person speaks in their own language, and the other hears the translation **in the speaker's cloned voice**. No setup: your first message becomes your voice sample.

## Features

- 🧬 **Your own voice, in their language**: cross-lingual voice cloning from your first sentence, with no setup
- ✨ **Auto-detect language**: just speak, and Saaras works out which language it is
- 🚨 **Critical-fact alerts**: medicines, doses, amounts, dates and warnings pulled out as alert chips
- 🎭 **Scenario modes**: Doctor, Police, Renting, Bank, Market. Domain-aware interpreting and summaries
- 🇬🇧 **English line under every message** so a third person (or a judge) can follow both sides
- 📱 **Face-to-face table mode**: one phone flat on the table, the other half flipped toward the person opposite
- 📝 **Bilingual summary** → 📲 send on WhatsApp or ⬇️ download the transcript

### Why two translation passes?
In testing, a Tamil doctor's "give it *after food*" lost the "after food" in Sarvam-105B alone, and Sarvam-Translate
alone turned "boy" into "girl". Ek Awaaz has Sarvam-Translate produce a faithful English reference, then Sarvam-105B
lists every detail of the original and writes the final translation using the conversation context. The pair got
both details right in every trial.

## How it works

| Step | Sarvam API |
|---|---|
| Speech → text | Saaras v3 (speech-to-text) |
| Language auto-detection | Saaras v3 |
| Faithful English reference | Sarvam-Translate |
| Context-aware translation and critical-fact extraction (keeps gender, numbers, tone; resolves "he/she" from earlier turns) | Sarvam-105B, with Sarvam-Translate as fallback |
| Text → speech in the speaker's own voice, cross-lingual | Voice Cloning, with Bulbul v3 as fallback |
| Summary of the conversation in both languages | Sarvam-105B |

Supports 12 languages: Hindi, Tamil, Telugu, Kannada, Malayalam, Bengali, Marathi, Gujarati, Punjabi, Odia, Assamese, English.

## 📞 Live call (new)

[call/](call/) turns Ek Awaaz into a phone-style call: a patient starts a call and sends the link to a
doctor, both just talk, and each hears the other in their own language about 2 seconds after a pause.
It uses streaming speech-to-text, translation and streaming voice cloning. On top of that, it's built for
clinical use:

- 🛡️ **Safety check before it's spoken:** sentences with doses or numbers are translated back and compared
  with what was said; the speaker confirms or says it again. A doctor's doses wait for the doctor's OK.
- 🤔 **"Please say that again" instead of guessing** when the speech looks misheard.
- ☎️ **Any phone:** the doctor's screen can call a patient's basic phone, or the patient dials in with a
  code (Twilio).
- 💊 **After the call:** medicine cards, calendar reminders, a voice note in the patient's language (in the
  doctor's own voice, with consent), a clinical note for the doctor, and a FHIR R4 record for ABDM.
- 🌐 **22 languages:** 12 spoken, 10 more as on-screen text.

See [call/README.md](call/README.md).

## 📊 Evaluation

[eval/](eval/) measures whether critical facts survive translation: doses, negations, before/after food,
conditions, gender. It covers 32 clinical sentences into 5 languages, comparing the two-pass pipeline with each
model alone. Ek Awaaz's pipeline preserved 99.8% of critical facts and changed none. Sarvam-Translate on its
own changed 7, including giving a male patient female pronouns and turning "bring him back immediately"
into "bring the fever down". See [eval/RESULTS.md](eval/RESULTS.md) and [eval/LATENCY.md](eval/LATENCY.md).

## Project layout

| Path | What it is |
|---|---|
| `index.html` | Web frontend (Vercel). Records the mic in the browser and converts it to 16 kHz WAV |
| `api/turn.py` | Serverless function: one turn (speech → text → translation → cloned speech) |
| `api/summary.py` | Serverless function: bilingual conversation summary |
| `api/_sarvam.py` | Shared Sarvam pipeline |
| `app.py` | The same app as a Streamlit version (backup / local demo) |

## Deploy on Vercel

1. On vercel.com → **Add New → Project**, import this GitHub repo. Framework preset: **Other**, with no build command.
2. Under **Environment Variables** add `SARVAM_API_KEY` = your key.
3. Deploy. The HTTPS link works with the mic on phones too.

## Run the Streamlit version locally

```bash
pip install -r requirements.txt streamlit
echo SARVAM_API_KEY=your_key_here > .env
streamlit run app.py
```

`.env` is git-ignored, so the key never reaches the repo.
