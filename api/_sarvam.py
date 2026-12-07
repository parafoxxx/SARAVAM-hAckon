"""Shared Sarvam pipeline for the Vercel functions. Files starting with _ are not exposed as routes."""

import base64
import json
import os
import re

from sarvamai import SarvamAI

LANG_CODES = {
    "Hindi": "hi-IN", "Tamil": "ta-IN", "Telugu": "te-IN", "Kannada": "kn-IN",
    "Malayalam": "ml-IN", "Bengali": "bn-IN", "Marathi": "mr-IN", "Gujarati": "gu-IN",
    "Punjabi": "pa-IN", "Odia": "od-IN", "Assamese": "as-IN", "English": "en-IN",
}

# Languages Sarvam can recognise and translate but not yet speak: the listener reads these instead of hearing them.
# LANG_CODES above stays the voice-capable list that the single-turn apps show.
TEXT_ONLY_LANGS = {
    "Urdu": "ur-IN", "Nepali": "ne-IN", "Konkani": "kok-IN", "Maithili": "mai-IN", "Santali": "sat-IN",
    "Manipuri": "mni-IN", "Bodo": "brx-IN", "Dogri": "doi-IN", "Kashmiri": "ks-IN", "Sindhi": "sd-IN",
}
ALL_LANG_CODES = {**LANG_CODES, **TEXT_ONLY_LANGS}
CODE_LANGS = {v: k for k, v in ALL_LANG_CODES.items()}

# Biases speech recognition (Saaras v4 keyterms, max 50) toward drug names and units that it otherwise mishears.
MEDICAL_KEYTERMS = [
    "paracetamol", "ibuprofen", "aspirin", "amoxicillin", "azithromycin", "ciprofloxacin", "doxycycline",
    "metronidazole", "cetirizine", "levocetirizine", "montelukast", "salbutamol", "omeprazole", "pantoprazole",
    "ranitidine", "domperidone", "ondansetron", "ORS", "zinc", "metformin", "glimepiride", "insulin",
    "amlodipine", "telmisartan", "losartan", "atenolol", "atorvastatin", "clopidogrel", "warfarin",
    "levothyroxine", "prednisolone", "iron", "folic acid", "calcium", "vitamin D", "albendazole",
    "dolo", "crocin", "mg", "ml", "mcg", "units", "tablet", "capsule", "syrup", "drops", "injection",
    "blood pressure", "sugar", "HbA1c",
]

# Deterministic dose checks. In testing, speech recognition turned a spoken "mg" into noise, the
# translation said "paracetamol 250", the LLM check passed it, and the prescription writer filled in
# "250 mg" on its own: a unit nobody said. So units are checked in code, not left to a prompt.
_UNITS = {
    **dict.fromkeys(("mg", "mgs", "milligram", "milligrams"), "mg"),
    **dict.fromkeys(("mcg", "µg", "microgram", "micrograms"), "mcg"),
    **dict.fromkeys(("g", "gm", "gram", "grams"), "g"),
    **dict.fromkeys(("ml", "millilitre", "milliliter", "millilitres", "milliliters"), "ml"),
    **dict.fromkeys(("unit", "units", "iu"), "unit"),
    **dict.fromkeys(("tablet", "tablets", "tab", "tabs", "pill", "pills"), "tablet"),
    **dict.fromkeys(("capsule", "capsules", "cap", "caps"), "capsule"),
    **dict.fromkeys(("drop", "drops"), "drop"),
    **dict.fromkeys(("spoon", "spoons", "teaspoon", "teaspoons", "tsp"), "spoon"),
    **dict.fromkeys(("puff", "puffs"), "puff"),
    **dict.fromkeys(("sachet", "sachets"), "sachet"),
    "%": "%",
}
_NOT_A_DOSE = {"times", "time", "x", "day", "days", "week", "weeks", "hour", "hours", "hr", "hrs", "month", "months",
               "year", "years", "minute", "minutes", "am", "pm", "kg", "degree", "degrees", "st", "nd", "rd", "th"}
_NOT_DRUGS = {"mg", "ml", "mcg", "units", "tablet", "capsule", "syrup", "drops", "injection", "blood pressure", "sugar",
              "HbA1c"}
_DRUG = re.compile(r"\b(" + "|".join(re.escape(d) for d in MEDICAL_KEYTERMS if d not in _NOT_DRUGS)
                   + r"|syrup|tablets?|\w+(?:mol|cillin|mycin|floxacin|zole|prazole|pril|sartan|olol|statin|dipine|formin|vir))\b",
                   re.I)
_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)\s*(%|[a-zµ]+)?")


def _amounts(text):
    """[(number, normalised unit or None)] for each number in English text."""
    return [(m.group(1), _UNITS.get(m.group(2) or "")) for m in _AMOUNT.finditer((text or "").lower())]


def unitless_doses(english):
    """Numbers said alongside a medicine with no unit after them, e.g. 'paracetamol 250 three times a day'."""
    if not _DRUG.search(english or ""):
        return []
    bare = []
    for m in _AMOUNT.finditer(english.lower()):
        word = m.group(2) or ""
        before = english.lower()[:m.start()].split()[-1:]
        if word in _UNITS or word in _NOT_A_DOSE or (before and before[0] in ("at", "for", "every", "till", "until", "on")):
            continue
        bare.append(m.group(1))
    return bare


def _unit_was_said(dose, said):
    """Replaces a unit the conversation never gave for that number with '(unit not said)'."""
    found = _amounts(dose)
    if not found:
        return dose
    number, unit = found[0]
    if unit and (number, unit) not in said and (number, None) in said:
        return f"{number} (unit not said)"
    return dose

SCENARIOS = {
    "general": "an everyday conversation",
    "doctor": "a doctor-patient consultation. Medicine names, doses, timings, symptoms and allergies must be exact",
    "police": "a citizen getting help at a police station. Names, places, times and incident details must be exact",
    "rent": "a tenant and landlord discussing renting a home. Rent, deposit, dates and conditions must be exact",
    "bank": "a customer at a bank. Amounts, account details, documents and deadlines must be exact",
    "market": "a customer and a shopkeeper. Items, quantities and prices must be exact",
}


def client():
    return SarvamAI(api_subscription_key=os.environ["SARVAM_API_KEY"])


def transcribe(c, audio_bytes, lang):
    """Returns (transcript, language name). lang "Auto" lets Saaras detect the language."""
    res = c.speech_to_text.transcribe(
        file=("speech.wav", audio_bytes, "audio/wav"),
        model="saaras:v3",
        language_code=LANG_CODES.get(lang, "unknown"),
    )
    detected = lang if lang in LANG_CODES else CODE_LANGS.get(res.language_code or "", "Hindi")
    return res.transcript, detected


def _parse_json(raw):
    start, end = raw.find("{"), raw.rfind("}")
    return json.loads(raw[start:end + 1])


def english_reference(c, text, src):
    """Sarvam-Translate's English rendering: very faithful on instructions, used to anchor 105B."""
    if src == "English":
        return text
    try:
        res = c.text.translate(input=text, source_language_code=ALL_LANG_CODES[src],
                               target_language_code="en-IN", model="sarvam-translate:v1")
        return res.translated_text
    except Exception:
        return ""


def translate(c, text, src, tgt, history, scenario="general", reference=True):
    """Interpretation in two passes: Sarvam-Translate gives a faithful English reference, then
    Sarvam-105B writes the final translation using it plus the conversation context (for gender
    and pronouns). In testing each model alone dropped details the pair keeps.

    reference=False skips the first pass (single-pass baseline for the eval in eval/).
    Returns (translation, key_facts, english, extras) where key_facts are short critical details in tgt."""
    english = english_reference(c, text, src) if reference else ""
    if tgt == "English" and english and not history:
        return english, [], english, NO_EXTRAS
    context = "\n".join(f"Person {t['who']} ({t['src']}): {t['original']}" for t in history[-6:])
    ref_rule = (
        "An English reference translation is provided to help you get the meaning exactly right: every "
        "instruction, number, timing and condition in it must appear in your translation. "
    ) if english else ""
    system = (
        f"You are a live interpreter in {SCENARIOS.get(scenario, SCENARIOS['general'])}. "
        f"Translate the latest {src} message into {tgt} faithfully, the way a native speaker would say it "
        f"aloud. The message is a raw speech transcript and may lack punctuation. {ref_rule}Never add or "
        "drop anything. Use the earlier conversation to get gender and who 'he', 'she', 'it' refer to right.\n"
        f"Work from the original message first{' (the reference can miss things too)' if english else ''}: "
        "before translating, list in English every separate detail it contains, including conditions like "
        "before/after food.\n"
        "Also list the critical facts in the message that must not be misunderstood (medicines, doses, "
        "amounts, prices, dates, times, places, warnings), each as a very short phrase in "
        f"{tgt}. Use an empty list if there are none.\n"
        "Also decide:\n"
        "- command: ONLY if the speaker is talking to the app itself by name, 'Ek Awaaz' (e.g. 'Ek Awaaz, "
        "summary banao'), one of \"summarize\", \"share\" (send on WhatsApp), \"reset\" (new conversation), "
        "\"table_mode\"; otherwise null.\n"
        "- emergency: true only if the message describes an emergency happening now (unconscious, chest "
        "pain, can't breathe, heavy bleeding, accident, fire, assault); else false.\n"
        "- actions: up to 3 one-tap actions the message implies, else []. Use "
        '{"type": "reminder", "title": "<short>", "details": "<what and when>"} for medicines, appointments '
        'or deadlines; {"type": "map", "label": "<short>", "query": "<place or address, in English>"} when a place is '
        'named; {"type": "call", "label": "<short>", "number": "<digits>"} only when a phone number is said. '
        f"Write title, details and label in {tgt}.\n"
        'Reply with JSON only: {"details": ["..."], "translation": "...", "key_facts": ["..."], '
        '"command": null, "emergency": false, "actions": []}\n\n'
        f"Earlier conversation:\n{context or '(none)'}"
    )
    user = f"{src} message: {text}" + (f"\nEnglish reference: {english}" if english else "")
    try:
        res = c.chat.completions(
            model="sarvam-105b-conversations",
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        raw = (res.choices[0].message.content or "").strip()
        try:
            data = _parse_json(raw)
            if data.get("translation"):
                extras = {
                    "command": data.get("command") if data.get("command") in COMMANDS else None,
                    "emergency": data.get("emergency") is True,
                    "actions": [a for a in data.get("actions") or [] if isinstance(a, dict)][:3],
                }
                return data["translation"].strip(), [str(f) for f in data.get("key_facts", [])][:4], english, extras
        except Exception:
            if raw and "{" not in raw:
                return raw, [], english, NO_EXTRAS
    except Exception:
        pass
    res = c.text.translate(
        input=text,
        source_language_code=ALL_LANG_CODES[src],
        target_language_code=ALL_LANG_CODES[tgt],
        model="sarvam-translate:v1",
    )
    return res.translated_text, [], english, {**NO_EXTRAS, "fallback": True}


COMMANDS = ("summarize", "share", "reset", "table_mode")

WAKE_WORDS = ("आवाज", "अवाज", "awaaz", "awaz", "aawaz", "avaaz", "awaj", "आवाज़", "ஆவாஸ்", "ஆவாஜ்")
COMMAND_WORDS = [  # checked in order: "share" before "summarize", since "summary bhejo" means share
    ("share", ("whats", "wats", "watts", "वाट्स", "व्हाट्स", "वॉट्स", "व्हॉट्स", "वट्स", "ट्सऐप", "ट्सएप", "ट्सअप",
               "वाट्सप", "भेज", "bhej", "send", "share", "शेयर", "வாட்ஸ்", "அனுப்பு")),
    ("summarize", ("summary", "समरी", "सारांश", "सार", "summarize", "summarise", "சுருக்க")),
    ("table_mode", ("table", "टेबल", "டேபிள்")),
    ("reset", ("new conversation", "नया", "नई", "naya", "reset", "रीसेट", "शुरू से", "புதிய")),
]


def detect_command(transcript):
    """Wake-word voice commands ("Ek Awaaz, summary banao"), matched in code so they never get translated."""
    t = transcript.lower().replace("़", "")
    if not any(w.replace("़", "") in t for w in WAKE_WORDS):
        return None
    for command, words in COMMAND_WORDS:
        if any(w.lower() in t for w in words):
            return command
    return None
NO_EXTRAS = {"command": None, "emergency": False, "actions": []}


def action_link(a):
    """Turn a detected action into (button label, URL)."""
    from urllib.parse import quote, urlencode

    kind = a.get("type")
    if kind == "reminder":
        q = urlencode({"action": "TEMPLATE", "text": a.get("title", "Reminder"), "details": a.get("details", "")})
        return f"📅 {a.get('title', 'Add reminder')}", f"https://calendar.google.com/calendar/render?{q}"
    if kind == "map" and a.get("query"):
        return f"📍 {a.get('label') or a['query']}", f"https://www.google.com/maps/search/?api=1&query={quote(a['query'])}"
    if kind == "call" and a.get("number"):
        digits = "".join(ch for ch in str(a["number"]) if ch.isdigit() or ch == "+")
        return f"📞 {a.get('label') or digits}", f"tel:{digits}"
    return None


def speak(c, text, lang, ref_audio, ref_text=None):
    """Speak text in the speaker's cloned voice; fall back to a stock Bulbul voice.

    ref_text (the reference clip's transcript) saves the API from re-transcribing it.
    Returns (base64 wav, cloned?)."""
    try:
        extra = {"ref_text": ref_text[:500]} if ref_text else {}
        res = c.voice_cloning.convert(
            text=text[:1000],
            language_code=LANG_CODES[lang],
            ref_audio=("ref.wav", ref_audio, "audio/wav"),
            output_audio_codec="wav",
            **extra,
        )
        return res.audio_b64, True
    except Exception:
        res = c.text_to_speech.convert(text=text[:1500], language_code=LANG_CODES[lang], model="bulbul:v3")
        return res.audios[0], False


def read_document(c, file_bytes, filename, lang):
    """Sarvam Document Intelligence (Sarvam Vision): PDF/PNG/JPG -> markdown text."""
    import io
    import tempfile
    import zipfile

    doc_lang = "or-IN" if lang == "Odia" else LANG_CODES.get(lang, "en-IN")
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, os.path.basename(filename) or "document.png")
        with open(src, "wb") as f:
            f.write(file_bytes)
        job = c.document_intelligence.create_job(language=doc_lang, output_format="md")
        job.upload_file(src)
        job.start()
        job.wait_until_complete(poll_interval=1.0, timeout=120)
        out = job.download_output(os.path.join(tmp, "out.zip"))
        with open(out, "rb") as f:
            data = f.read()
    if data[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(data))
        return "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".md")).strip()
    return data.decode("utf-8", "replace").strip()


def explain_document(c, text, tgt, scenario="general"):
    """Sarvam-105B explains a document aloud to someone who can't read it. Returns (explanation, key_facts)."""
    system = (
        f"Someone in {SCENARIOS.get(scenario, SCENARIOS['general'])} has been handed the document below and "
        f"cannot read it. Explain it to them in {tgt}, in simple spoken words, as if reading it out and "
        "explaining it: what it is and exactly what they must do (every medicine, dose, timing, amount, date, "
        "condition and warning). Do not add anything that is not in the document. At most 6 short sentences.\n"
        f"Also list the critical facts as very short phrases in {tgt}.\n"
        'Reply with JSON only: {"explanation": "...", "key_facts": ["..."]}'
    )
    res = c.chat.completions(
        model="sarvam-105b-conversations",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": text[:6000]}],
    )
    raw = (res.choices[0].message.content or "").strip()
    try:
        data = _parse_json(raw)
        return data["explanation"].strip(), [str(f) for f in data.get("key_facts", [])][:5]
    except Exception:
        return raw, []


SUMMARY_FOCUS = {
    "doctor": "Cover, if they were discussed: symptoms, diagnosis, each medicine with dose and timing, warning signs, "
              "follow-up date.",
    "police": "Cover: what happened, when and where, people involved, what the police will do, reference numbers.",
    "rent": "Cover: rent, deposit, move-in date, rules and conditions, what each side agreed to do.",
    "bank": "Cover: what the customer wants, documents needed, amounts, deadlines, next steps.",
    "market": "Cover: items, quantities, agreed prices and total.",
}


def summarize(c, turns, lang_a, lang_b, scenario="general"):
    # Originals are raw speech transcripts and can garble units: a Tamil "mg" was heard as "மீக்கி", and
    # summaries written from it said "mcg" (a 1000x dose error) in 2 of 3 runs. The English line has been
    # through translation with context, so use it whenever there is one.
    convo = "\n".join(f"Person {t['who']}: {t.get('english') or t['original']}" for t in turns)
    prompt = (
        f"Below is {SCENARIOS.get(scenario, SCENARIOS['general']).split('.')[0]} between two people "
        "who don't share a language, in English.\n"
        "Write a short summary of what was discussed and any decisions, numbers, dates "
        f"or next steps. {SUMMARY_FOCUS.get(scenario, '')} Use simple words and short bullet points. "
        "Only include what was actually said: never invent medicines, doses or details, and copy every dose "
        "and unit exactly as written. Leave out any point that was not discussed (no 'not mentioned' lines).\n"
        f"Write the same bullets once in {lang_a} and once in {lang_b}, in exactly this layout and nothing else:\n"
        f"{lang_a}:\n- ...\n\n{lang_b}:\n- ...\n\n" + convo
    )
    res = c.chat.completions(
        model="sarvam-105b-conversations",
        messages=[{"role": "user", "content": prompt}],
    )
    return res.choices[0].message.content


def verify_turn(c, original, src, translated, tgt, english=""):
    """Checks a translation before the listener hears it.

    Returns {"readback": what the translation says, put back into src for the speaker to check,
             "issues": short phrases in src for anything added, dropped or changed,
             "unclear": True if the transcript itself looks misheard}.
    Built for the failure seen in testing: a misheard sentence was "repaired" by inventing a symptom."""
    from concurrent.futures import ThreadPoolExecutor

    system = (
        "You double-check a medical interpreter before the listener hears the translation. Compare the "
        "translation with the source message.\n"
        "issues: list only differences that would change what the listener understands or does: something the "
        "translation adds that the source does not say, something important it leaves out, or a changed "
        "number, dose, unit, timing (before/after food), negation, condition, body part or person. A symptom, "
        "complaint or instruction that appears in only one of them always counts. So does a medicine dose "
        "given as a bare number with no unit (mg, ml, mcg, tablets, drops...) in the translation: say the unit is "
        "missing. Ignore wording, style, "
        "politeness and grammar. Write each issue as one short plain phrase in "
        f"{src}, without numbering. Use an empty list when the meaning is the same.\n"
        "unclear: true only if the source message itself looks garbled or contradictory, as if the speech was "
        "misheard, so the speaker should say it again.\n"
        'Reply with JSON only: {"issues": [], "unclear": false}'
    )
    user = (f"Source message ({src}, raw speech transcript): {original}\n"
            + (f"English reference of the source: {english}\n" if english and english != original else "")
            + f"Translation ({tgt}): {translated}")

    def check():
        res = c.chat.completions(
            model="sarvam-105b-conversations",
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=0,
        )
        return _parse_json(res.choices[0].message.content or "")

    def back_translate():
        # A literal machine back-translation, so the read-back shows what the listener will really hear
        # (an LLM asked for this tended to repeat the source instead, hiding the error).
        if src == tgt:
            return translated
        res = c.text.translate(input=translated, source_language_code=ALL_LANG_CODES[tgt],
                               target_language_code=ALL_LANG_CODES[src], model="sarvam-translate:v1")
        return res.translated_text

    with ThreadPoolExecutor(2) as pool:
        checked, readback = pool.submit(check), pool.submit(back_translate)
        data = checked.result()
        try:
            readback = readback.result()
        except Exception:
            readback = ""
    return {"readback": (readback or "").strip(),
            "issues": [str(i).strip() for i in data.get("issues") or [] if str(i).strip()][:4],
            "unclear": data.get("unclear") is True}


def _english_convo(turns):
    return "\n".join(f"{t.get('role') or 'Person ' + t['who']}: {t.get('english') or t['original']}" for t in turns)


def extract_prescription(c, turns, patient_lang):
    """Structured medicines plus instructions for the patient in their language. Only what was said.

    The patient's text is built from the checked fields and machine-translated, not written freely by the
    LLM: asked to write it, the model added "250 mg" where the doctor had said only "250"."""
    system = (
        "From this doctor-patient conversation (in English), extract the treatment the doctor gave. Include "
        "only what was actually said; never invent a medicine, dose, timing or duration. Leave a field empty "
        "(or null) when it was not said. name is the medicine name only. dose is the amount with its unit "
        "exactly as said (250 mg, 5 ml, 1 tablet); never add a unit that was not said.\n"
        'Reply with JSON only: {"medicines": [{"name": "", "dose": "", "times_per_day": null, '
        '"when": "e.g. morning and night", "food": "before food | after food | with food | ", '
        '"days": null, "notes": ""}], "warnings": ["..."], "follow_up": ""}'
    )
    convo = _english_convo(turns)
    res = c.chat.completions(
        model="sarvam-105b-conversations",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": convo}],
        temperature=0,
    )
    data = _parse_json(res.choices[0].message.content or "")
    said = _amounts(convo)
    meds, warnings = [], [str(w).strip() for w in data.get("warnings") or [] if str(w).strip()]
    for m in data.get("medicines") or []:
        if not (isinstance(m, dict) and str(m.get("name") or "").strip()):
            continue
        tpd, days = m.get("times_per_day"), m.get("days")
        name, dose = str(m["name"]).strip(), _unit_was_said(str(m.get("dose") or "").strip(), said)
        amount = dose.split(" (")[0]
        if amount and name.lower().endswith(" " + amount.lower()):
            name = name[: -len(amount)].strip()  # "paracetamol 250" with dose "250"
        if re.fullmatch(r"\d+(\.\d+)?", dose):
            dose += " (unit not said)"
        if "unit not said" in dose:
            warnings.insert(0, f"The dose unit for {name} was not said. Check with the doctor before taking it.")
        when, food = str(m.get("when") or "").strip(), str(m.get("food") or "").strip()
        meds.append({"name": name, "dose": dose,
                     "times_per_day": tpd if isinstance(tpd, int) and 0 < tpd <= 6 else None,
                     "when": "" if food and re.fullmatch(r"(before|after|with) (meals?|food|eating)", when.lower())
                     else when, "food": food,
                     "days": days if isinstance(days, int) and 0 < days <= 365 else None,
                     "notes": str(m.get("notes") or "").strip()})
    follow_up = str(data.get("follow_up") or "").strip()
    return {"medicines": meds, "warnings": warnings, "follow_up": follow_up,
            "patient_text": _patient_text(c, meds, warnings, follow_up, patient_lang), "patient_lang": patient_lang}


def _patient_text(c, meds, warnings, follow_up, lang):
    """One plain sentence per medicine, then warnings and follow-up, in the patient's language."""
    lines = []
    for m in meds:
        parts = [m["dose"].replace("(unit not said)", "(the unit was not said)")] if m["dose"] else []
        parts += [f"{m['times_per_day']} times a day" if m["times_per_day"] else "", m["when"], m["food"],
                  f"for {m['days']} days" if m["days"] else ""]
        lines.append(f"Take {m['name']}" + "".join(f", {p}" for p in parts if p) + "."
                     + (f" {m['notes'].rstrip('.')}." if m["notes"] else ""))
    lines += [w if w.endswith(".") else w + "." for w in warnings]
    if follow_up:
        lines.append(f"Follow-up: {follow_up.rstrip('.')}.")
    english = " ".join(lines)
    if not english or lang == "English":
        return english
    res = c.text.translate(input=english[:2000], source_language_code="en-IN",
                           target_language_code=ALL_LANG_CODES[lang], model="sarvam-translate:v1")
    return res.translated_text


def clinical_note(c, turns, patient_lang):
    """A short English consultation note for the doctor's records."""
    system = (
        "Write a concise clinical note in English from this interpreted doctor-patient conversation, for the "
        "doctor's records. Use these headings, and write 'Not discussed' under any heading the conversation "
        "did not cover:\nChief complaint\nHistory\nExamination / findings\nAssessment\nPlan and medicines\n"
        "Advice and warning signs\nFollow-up\n"
        "Only record what was said; never invent findings, diagnoses or doses. Plain text, no markdown tables.\n"
        f"End with the line: Interpreted consultation ({patient_lang}), transcribed and translated by AI; "
        "check before use."
    )
    res = c.chat.completions(
        model="sarvam-105b-conversations",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": _english_convo(turns)}],
        temperature=0,
    )
    return (res.choices[0].message.content or "").strip()


def fhir_bundle(room_id, people, prescription, note, when_iso):
    """A FHIR R4 document Bundle (Composition, Patient, Practitioner, MedicationRequest) for health-record
    systems such as India's ABDM. It is an export file: sending it into ABDM needs a registered facility."""
    import uuid

    def ref(kind):
        return f"urn:uuid:{uuid.uuid4()}"

    patient = next((p for p in people if p.get("role") == "patient"), None) or {"name": "Patient"}
    doctor = next((p for p in people if p.get("role") == "doctor"), None) or {"name": "Doctor"}
    pat_ref, doc_ref, comp_ref = ref("Patient"), ref("Practitioner"), ref("Composition")
    entries = [
        {"fullUrl": pat_ref, "resource": {"resourceType": "Patient", "name": [{"text": patient["name"]}],
                                          "communication": [{"language": {"text": patient.get("lang", "")}}]}},
        {"fullUrl": doc_ref, "resource": {"resourceType": "Practitioner", "name": [{"text": doctor["name"]}]}},
    ]
    med_refs = []
    for m in prescription.get("medicines", []):
        r = ref("MedicationRequest")
        med_refs.append({"reference": r})
        timing = {"repeat": {"frequency": m["times_per_day"], "period": 1, "periodUnit": "d"}} if m.get("times_per_day") else {}
        if m.get("days"):
            timing.setdefault("repeat", {})["boundsDuration"] = {"value": m["days"], "unit": "d"}
        entries.append({"fullUrl": r, "resource": {
            "resourceType": "MedicationRequest", "status": "active", "intent": "order",
            "medicationCodeableConcept": {"text": m["name"]}, "subject": {"reference": pat_ref},
            "requester": {"reference": doc_ref}, "authoredOn": when_iso,
            "dosageInstruction": [{"text": " ".join(x for x in (m.get("dose"), m.get("when"), m.get("food"),
                                                                    f"for {m['days']} days" if m.get("days") else "",
                                                                    m.get("notes")) if x),
                                   **({"timing": timing} if timing else {})}]}})
    sections = [{"title": "Clinical note", "text": {"status": "generated",
                                                     "div": f"<div xmlns=\"http://www.w3.org/1999/xhtml\"><pre>{_xml(note)}</pre></div>"}}]
    if med_refs:
        sections.append({"title": "Medications", "entry": med_refs})
    composition = {"fullUrl": comp_ref, "resource": {
        "resourceType": "Composition", "status": "preliminary",
        "type": {"text": "Interpreted outpatient consultation"}, "subject": {"reference": pat_ref},
        "date": when_iso, "author": [{"reference": doc_ref}], "title": "Consultation record (Ek Awaaz)",
        "section": sections}}
    return {"resourceType": "Bundle", "type": "document", "identifier": {"value": f"ek-awaaz-{room_id}"},
            "timestamp": when_iso, "entry": [composition] + entries}


def _xml(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def b64decode(s):
    return base64.b64decode(s)


def read_json(handler):
    length = int(handler.headers.get("Content-Length", 0))
    return json.loads(handler.rfile.read(length) or b"{}")


def send_json(handler, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
