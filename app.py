"""Ek Awaaz - speak your language, they hear theirs, in your own voice (Streamlit app)."""

import hashlib
import html
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import streamlit as st


def embed_html(source):
    """Run a small script in a hidden iframe (st.iframe on new Streamlit, components.html on old)."""
    if hasattr(st, "iframe"):
        st.iframe(source, height=1)
    else:
        import streamlit.components.v1 as components
        components.html(source, height=0)

# The Sarvam pipeline lives in api/_sarvam.py, shared with the serverless version.
sys.path.insert(0, str(Path(__file__).with_name("api")))
import _sarvam as sarvam  # noqa: E402

NATIVE = {
    "Hindi": "हिन्दी", "Tamil": "தமிழ்", "Telugu": "తెలుగు", "Kannada": "ಕನ್ನಡ", "Malayalam": "മലയാളം",
    "Bengali": "বাংলা", "Marathi": "मराठी", "Gujarati": "ગુજરાતી", "Punjabi": "ਪੰਜਾਬੀ", "Odia": "ଓଡ଼ିଆ",
    "Assamese": "অসমীয়া", "English": "English",
}
SCENARIOS = {"general": "General", "doctor": "Doctor", "police": "Police",
             "rent": "Renting", "bank": "Bank", "market": "Market"}
AUTO = "Auto-detect"


def load_api_key():
    env_file = Path(__file__).with_name(".env")
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())
    if not os.environ.get("SARVAM_API_KEY"):
        try:  # Streamlit Cloud deployments keep the key in st.secrets.
            os.environ["SARVAM_API_KEY"] = st.secrets["SARVAM_API_KEY"]
        except Exception:
            return None
    return os.environ["SARVAM_API_KEY"]


@st.cache_resource
def get_client(_api_key):
    return sarvam.client()


COMMAND_LABELS = {"summarize": "summarize", "share": "summarize & share on WhatsApp",
                  "reset": "new conversation", "table_mode": "table mode"}


def reset_conversation():
    ss = st.session_state
    next_round = ss["round"] + 1
    for k in ("turns", "voices", "seen", "latest", "summary", "detected", "share_now"):
        ss.pop(k, None)
    ss["round"] = next_round
    st.rerun()


def esc(s):
    return html.escape(str(s))


def facts_html(facts):
    if not facts:
        return ""
    return '<div class="facts">' + "".join(f'<span class="fact">{esc(f)}</span>' for f in facts) + "</div>"


# ---------- Page ----------

st.set_page_config(page_title="Ek Awaaz · One Voice", page_icon="🗣️", layout="wide")
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=Inter:wght@400;500;600;700&family=Noto+Sans:wght@400;500;600&display=swap');
    :root {
      --canvas: #F7F6F2; --canvas-2: #F0EEE8; --surface: #FFFFFF;
      --ink: #101318; --ink-2: #2A2F38; --muted: #636A77; --faint: #989EA9;
      --line: #E5E2DA; --line-2: #EEECE6;
      --accent: #2F49D1; --accent-ink: #2238B0; --accent-soft: #EEF1FD; --saffron: #D9741F;
      --ok: #0E7A5A; --ok-soft: #E5F3EC; --alert: #B42318; --alert-soft: #FDEDEB;
      --serif: 'Instrument Serif', Georgia, serif;
    }
    html, body, [class*="css"], .stMarkdown, .stApp { font-family: 'Inter', 'Noto Sans', system-ui, sans-serif; }
    .stApp { background: var(--canvas); }
    .landing p, .landing span, .landing a, .stMarkdown p, .stMarkdown li, [data-testid="stCaptionContainer"] { font-family: 'Inter', 'Noto Sans', system-ui, sans-serif; }
    .landing .title, .landing .title *, a.mode .mode-title, .landing .brandline b, .stats b { font-family: var(--serif) !important; font-weight: 400 !important; }
    #MainMenu, footer, header [data-testid="stToolbar"] { visibility: hidden; }
    .block-container { padding-top: 1.6rem; max-width: 1120px; }
    h1, h2, h3, h4, h5 { letter-spacing: -.01em; }
    [data-testid="stHeading"] h3, [data-testid="stHeading"] h3 * { font-family: var(--serif) !important; font-weight: 400 !important; font-size: 1.9rem; }

    .hero { text-align: center; padding: 28px 16px 22px; border-radius: 22px; background: var(--surface);
      border: 1px solid var(--line); margin-bottom: 14px; }
    .hero h1 { font-family: var(--serif); font-weight: 400; font-size: clamp(2rem, 6vw, 2.8rem); margin: 0; color: var(--ink); padding: 0; }
    .hero h1 .dev { color: var(--accent); }
    .hero p { color: var(--muted); font-size: 1.05rem; margin: 8px 0 14px; }
    .chips { display: flex; gap: 8px; justify-content: center; flex-wrap: wrap; }
    .chip { font-size: 0.78rem; padding: 5px 12px; border-radius: 999px; background: white; border: 1px solid var(--line); color: var(--ink-2); }

    .st-key-card_A, .st-key-card_B { background: var(--surface); border-radius: 18px !important; border-color: var(--line) !important; }
    .st-key-card_A { border-top: 3px solid var(--ink) !important; }
    .st-key-card_B { border-top: 3px solid var(--accent) !important; transition: transform .5s; }
    .table-mode .st-key-card_B, body:has(.table-on) .st-key-card_B { transform: rotate(180deg); }
    .card-head { display: flex; align-items: center; gap: 12px; margin-bottom: 4px; }
    .avatar { width: 42px; height: 42px; border-radius: 50%; display: grid; place-items: center;
      font-weight: 600; font-size: 1rem; flex: none; }
    .avatar.a { background: var(--ink); color: #fff; }
    .avatar.b { background: var(--accent-soft); color: var(--accent-ink); }
    .who { font-weight: 600; font-size: 1.02rem; color: var(--ink); }
    .native { color: var(--muted); font-size: 0.88rem; font-family: 'Noto Sans', sans-serif; }
    .pill { display: inline-block; font-size: 0.74rem; font-weight: 500; padding: 3px 10px; border-radius: 999px; margin: 2px 0; }
    .pill.on { background: var(--ok-soft); color: var(--ok); }
    .pill.off { background: var(--canvas-2); color: var(--muted); }

    .inbox { border-radius: 12px; padding: 12px 14px; margin: 6px 0; font-family: 'Noto Sans', sans-serif; border: 1px solid var(--line-2); }
    .inbox.a { background: var(--canvas); } .inbox.b { background: var(--accent-soft); border-color: transparent; }
    .inbox .from { font-size: .74rem; color: var(--muted); }
    .inbox .msg { font-size: 1.15rem; font-weight: 500; margin-top: 3px; line-height: 1.4; color: var(--ink); }

    .facts { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
    .fact { font-size: .76rem; font-weight: 600; padding: 3px 10px; border-radius: 999px; background: var(--alert-soft);
      color: var(--alert); font-family: 'Noto Sans', sans-serif; }
    .now .fact { background: rgba(255,255,255,.12); color: #FFD9D4; }

    .now { border-radius: 18px; padding: 20px 24px; margin: 14px 0 8px; color: white; background: var(--ink); }
    .now .label { font-size: 0.7rem; color: #A9AEB8; text-transform: uppercase; letter-spacing: .09em; font-weight: 600; }
    .now .text { font-size: clamp(1.3rem, 4vw, 1.6rem); font-weight: 500; line-height: 1.4; margin: 8px 0 6px; font-family: 'Noto Sans', sans-serif; }
    .now .orig { font-size: 0.9rem; color: #C5C9D1; font-family: 'Noto Sans', sans-serif; margin-top: 6px; }
    .now .en { font-size: 0.86rem; color: #C5C9D1; margin-top: 4px; }

    .row { display: flex; margin: 10px 0; } .row.b { justify-content: flex-end; }
    .bubble { max-width: 80%; padding: 12px 15px; border-radius: 16px; border: 1px solid var(--line); background: var(--surface); }
    .row.a .bubble { border-top-left-radius: 6px; }
    .row.b .bubble { background: var(--canvas-2); border-color: var(--line-2); border-top-right-radius: 6px; }
    .bubble .orig { font-size: 0.85rem; color: var(--muted); font-family: 'Noto Sans', sans-serif; }
    .bubble .trans { font-size: 1.08rem; color: var(--ink); margin-top: 4px; font-family: 'Noto Sans', sans-serif; }
    .bubble .en { font-size: .82rem; color: var(--ink-2); margin-top: 6px; }
    .bubble .meta { font-size: 0.72rem; color: var(--muted); margin-top: 6px; }

    .voicecmd { font-size: .86rem; color: var(--ink-2); background: var(--surface); border: 1px solid var(--line);
      border-radius: 14px; padding: 10px 14px; margin: 4px 0 12px; line-height: 1.9; }
    .voicecmd span { display: inline-block; background: var(--canvas); border: 1px solid var(--line-2); border-radius: 999px;
      padding: 1px 10px; margin: 0 4px; font-family: 'Noto Sans', sans-serif; }
    .empty { text-align: center; color: var(--muted); padding: 24px; border: 1px dashed var(--line); border-radius: 16px;
      margin-top: 10px; background: var(--surface); }
    .foot { text-align: center; color: var(--faint); font-size: 0.78rem; margin-top: 30px; }

    .landing { padding: 8px 4px 8px; margin-bottom: 34px; }
    .landing .eyebrow { display: inline-flex; align-items: center; gap: 8px; font-size: .78rem; font-weight: 600; color: var(--ink-2);
      border: 1px solid var(--line); background: var(--surface); padding: 5px 12px; border-radius: 999px; }
    .landing .eyebrow::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--saffron); }
    .landing .brandline { display: flex; align-items: center; gap: 10px; margin-bottom: 30px; }
    .landing .brandline b { font-family: var(--serif); font-weight: 400; font-size: 1.5rem; color: var(--ink); }
    .landing .brandline span { color: var(--faint); font-size: .82rem; }
    .landing .title { font-family: var(--serif); font-weight: 400; font-size: clamp(2.4rem, 5.6vw, 4rem); letter-spacing: -.02em;
      line-height: 1.02; color: var(--ink); margin: 18px 0 14px; padding: 0; max-width: 780px; }
    .landing .title em { color: var(--accent); }
    .landing .sub { color: var(--muted); font-size: 1.06rem; line-height: 1.6; max-width: 640px; margin: 0 0 28px; }
    .modes { display: grid; gap: 14px; max-width: 980px; }
    .modes.two { grid-template-columns: 1.2fr 1fr; }
    @media (max-width: 720px) { .modes.two { grid-template-columns: 1fr; } }
    a.mode { display: flex; flex-direction: column; gap: 8px; border-radius: 20px; padding: 24px 24px 22px;
      text-decoration: none !important; transition: transform .15s, box-shadow .15s; }
    a.mode:hover { transform: translateY(-2px); }
    a.mode .mode-title { margin: 2px 0 0; padding: 0; font-family: var(--serif); font-weight: 400; font-size: 1.75rem; letter-spacing: -.01em; line-height: 1.1; }
    a.mode p { margin: 0; font-size: .92rem; line-height: 1.55; }
    a.mode .tag { align-self: flex-start; font-size: .68rem; font-weight: 600; letter-spacing: .09em;
      text-transform: uppercase; padding: 4px 10px; border-radius: 999px; }
    a.mode .cta { margin-top: auto; padding-top: 12px; font-weight: 600; font-size: .92rem; }
    a.mode.call { color: #fff !important; background: var(--ink); box-shadow: 0 24px 50px -28px rgba(16, 19, 24, .75); }
    a.mode.call .mode-title { color: #fff; } a.mode.call p { color: #C5C9D1; }
    a.mode.call .tag { background: rgba(255,255,255,.1); color: #fff; }
    a.mode.call .cta { color: #fff; }
    a.mode.f2f { color: var(--ink) !important; background: var(--surface); border: 1px solid var(--line); }
    a.mode.f2f .mode-title { color: var(--ink); } a.mode.f2f p { color: var(--muted); }
    a.mode.f2f .tag { background: var(--canvas-2); color: var(--ink-2); }
    a.mode.f2f .cta { color: var(--accent); }
    .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 0; max-width: 980px; margin: 30px 0 0;
      border-top: 1px solid var(--line); padding-top: 20px; }
    @media (max-width: 720px) { .stats { grid-template-columns: 1fr 1fr; row-gap: 18px; } }
    .stats b { display: block; font-family: var(--serif); font-weight: 400; font-size: 2.1rem; line-height: 1; color: var(--ink); }
    .stats span { display: block; font-size: .78rem; color: var(--muted); line-height: 1.4; margin-top: 6px; padding-right: 14px; }
    a.measured { display: inline-block; margin-top: 18px; font-size: .84rem; font-weight: 600; color: var(--accent) !important; }
    </style>
    """,
    unsafe_allow_html=True,
)

api_key = load_api_key()
if not api_key:
    st.error("SARVAM_API_KEY is not set. Add it to .env (local) or Streamlit secrets (cloud).")
    st.stop()
client = get_client(api_key)


def call_url():
    """Where the live-call server (call/) is deployed. It needs WebSockets, so it runs outside Streamlit."""
    if os.environ.get("CALL_URL"):
        return os.environ["CALL_URL"]
    try:
        return st.secrets["CALL_URL"]
    except Exception:
        return None


RESULTS_URL = "https://github.com/parafoxxx/SARAVAM-hAckon/blob/main/eval/RESULTS.md"

# Landing: the live call is the headline product; the face-to-face interpreter follows below.
call_card = f"""
    <a class="mode call" href="{html.escape(call_url())}" target="_blank" rel="noopener">
      <span class="tag">New · Live call</span>
      <div class="mode-title">Call a doctor from anywhere</div>
      <p>Start a call and send the link on WhatsApp, or call the patient's basic phone. Both just talk;
        each hears the other in their own language and voice. Doses are read back and confirmed before
        they're spoken, and the patient gets medicine reminders and a voice note after the call.</p>
      <span class="cta">Start a live call →</span>
    </a>""" if call_url() else ""
st.markdown(
    f"""
    <div class="landing">
      <div class="brandline"><svg width="30" height="30" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="9" fill="#101318"/><g stroke-linecap="round" stroke-width="2.6"><path d="M9 13v6" stroke="#fff"/><path d="M13.5 10v12" stroke="#fff"/><path d="M18 7.5v17" stroke="#E07A2B"/><path d="M22.5 11v10" stroke="#fff"/></g></svg><b>Ek Awaaz</b><span>एक आवाज़</span></div>
      <span class="eyebrow">Live medical interpreter · 22 Indian languages</span>
      <div class="title">Talk to a doctor<br><em>in your own language.</em></div>
      <p class="sub">A live medical interpreter for India's languages. You speak yours, they hear theirs,
        <b>in your own voice</b>, a couple of seconds after you pause. Doses, timings and warnings are
        checked and highlighted so nothing critical is lost in translation.</p>
      <div class="modes {'two' if call_card else 'one'}">
        {call_card}
        <a class="mode f2f" href="#face-to-face" target="_self">
          <span class="tag">Face to face</span>
          <div class="mode-title">Same room, one phone</div>
          <p>Tap the mic and speak, the other person hears it in their language. Also reads prescriptions
            and forms aloud.</p>
          <span class="cta">Use it below ↓</span>
        </a>
      </div>
      <div class="stats">
        <div><b>99.8%</b><span>of critical facts kept in 152 test translations</span></div>
        <div><b>0</b><span>doses, timings or warnings changed</span></div>
        <div><b>2–3 s</b><span>from your pause to them hearing it</span></div>
        <div><b>22</b><span>Indian languages on calls, 12 spoken aloud</span></div>
      </div>
      <a class="measured" href="{RESULTS_URL}" target="_blank" rel="noopener">How these numbers were measured →</a>
    </div>
    """,
    unsafe_allow_html=True,
)
# A native heading, because Streamlit strips id attributes from raw HTML and the card links to this anchor.
st.subheader("Face-to-face interpreter", anchor="face-to-face")
st.caption("For two people in the same room. Pick the languages, tap a mic, speak.")

ss = st.session_state
ss.setdefault("turns", [])
ss.setdefault("voices", {})  # person -> (first clip, its transcript), used as the cloning reference
ss.setdefault("seen", set())
ss.setdefault("latest", None)
ss.setdefault("round", 0)  # bumped on reset to clear the mic widgets
ss.setdefault("detected", {})  # person -> language detected while on auto

if ss.pop("_pending_table", False):  # set by the "table mode" voice command
    ss["table_mode"] = True

top_l, top_r = st.columns([3, 1], vertical_alignment="center")
with top_l:
    scenario = st.pills("Scenario", list(SCENARIOS), default="doctor", format_func=SCENARIOS.get,
                        label_visibility="collapsed", key="scenario") or "general"
with top_r:
    table_mode = st.toggle("Face-to-face table mode", key="table_mode")
if table_mode:
    st.markdown('<span class="table-on"></span>', unsafe_allow_html=True)

st.markdown(
    """<div class="voicecmd"><b>Voice commands</b>: tap any mic and say
    <span>“Ek Awaaz, summary banao”</span><span>“Ek Awaaz, WhatsApp pe bhejo”</span>
    <span>“Ek Awaaz, table mode”</span><span>“Ek Awaaz, naya conversation”</span>
    · emergencies and actions are detected automatically</div>""",
    unsafe_allow_html=True,
)

options = [AUTO] + list(NATIVE)
people = {}
cols = st.columns(1 if table_mode else 2, gap="large")
for i, (person, default) in enumerate((("A", AUTO), ("B", "Tamil"))):
    col = cols[0] if table_mode else cols[i]
    other = "B" if person == "A" else "A"
    with col, st.container(border=True, key=f"card_{person}"):
        choice = ss.get(f"lang_{person}", default)
        shown = ss.detected.get(person) if choice == AUTO else choice
        native = f"speaks {NATIVE[shown]}" if shown else "language auto-detected"
        st.markdown(
            f"""<div class="card-head"><div class="avatar {person.lower()}">{person}</div>
            <div><div class="who">Person {person}</div><div class="native">{native}</div></div></div>""",
            unsafe_allow_html=True,
        )
        choice = st.selectbox("Language", options, index=options.index(default), key=f"lang_{person}",
                              label_visibility="collapsed")
        if person in ss.voices:
            st.markdown('<span class="pill on">Voice captured · replies sound like you</span>', unsafe_allow_html=True)
        else:
            st.markdown('<span class="pill off">Your first message becomes your voice (speak 5+ sec)</span>',
                        unsafe_allow_html=True)
        inbox = next((t for t in reversed(ss.turns) if t["who"] == other), None)
        if inbox:
            st.markdown(
                f"""<div class="inbox {person.lower()}"><div class="from">Person {other} said:</div>
                <div class="msg">{esc(inbox['translated'])}</div>{facts_html(inbox['facts'])}</div>""",
                unsafe_allow_html=True,
            )
        clip = st.audio_input("Tap to speak", key=f"mic_{person}_{ss['round']}", label_visibility="collapsed")
        lang = ss.detected.get(person, "Auto") if choice == AUTO else choice
        people[person] = (lang, clip)

for person, (lang, clip) in people.items():
    if clip is None:
        continue
    audio = clip.getvalue()
    digest = hashlib.md5(audio).hexdigest()
    if digest in ss.seen:
        continue
    ss.seen.add(digest)

    other = "B" if person == "A" else "A"
    other_lang = people[other][0]
    if other_lang == "Auto":
        st.warning(f"Pick Person {other}'s language first (or let them speak first), so we know what to translate into.")
        continue

    first_clip = person not in ss.voices
    label = f"Person {person}: {'detecting language' if lang == 'Auto' else lang} → {other_lang}"
    with st.status(label, expanded=True) as status:
        try:
            t0 = time.time()
            original, lang = sarvam.transcribe(client, audio, lang)
            t1 = time.time()
            if not original.strip():
                status.update(label="Didn't catch that. Try again a little louder.", state="error")
                continue
            st.write(f"Heard {lang} ({t1 - t0:.1f}s): {original}")
            spoken_command = sarvam.detect_command(original)
            if spoken_command:
                ss.pending_command = spoken_command
                status.update(label=f"Voice command: {COMMAND_LABELS[spoken_command]}", state="complete",
                              expanded=False)
                continue
            translated, facts, english, extras = sarvam.translate(client, original, lang, other_lang, ss.turns, scenario)
            t2 = time.time()
            if extras["command"]:
                ss.pending_command = extras["command"]
                status.update(label=f"Voice command: {COMMAND_LABELS[extras['command']]}", state="complete",
                              expanded=False)
                continue
            st.write(f"Interpreted ({t2 - t1:.1f}s): {translated}")
            ref_audio, ref_text = ss.voices.get(person, (audio, original))
            speech_b64, cloned = sarvam.speak(client, translated, other_lang, ref_audio, ref_text)
            t3 = time.time()
            st.write(f"{'Spoken in Person ' + person + chr(39) + 's voice' if cloned else 'Spoken (standard voice)'} "
                     f"({t3 - t2:.1f}s)")
            status.update(label=f"{label.replace('detecting language', '' + lang)} · done in {t3 - t0:.1f}s",
                          state="complete", expanded=False)
        except Exception as e:
            status.update(label=f"Something went wrong: {e}", state="error")
            continue

    if first_clip:
        ss.voices[person] = (audio, original)
    if people[person][0] == "Auto" or ss.get(f"lang_{person}") == AUTO:
        ss.detected[person] = lang
    ss.turns.append({"who": person, "original": original, "translated": translated, "english": english,
                     "facts": facts, "src": lang, "tgt": other_lang, "cloned": cloned, "secs": t3 - t0,
                     "emergency": extras["emergency"], "actions": extras["actions"]})
    ss.latest = sarvam.b64decode(speech_b64)
    st.rerun()

# Voice commands ("Ek Awaaz, summary banao") run here, after the turn loop.
command = ss.pop("pending_command", None)
if command:
    st.toast(f"Voice command: {COMMAND_LABELS[command]}")
    if command == "reset":
        reset_conversation()
    elif command == "table_mode":
        ss["_pending_table"] = True
        st.rerun()
    elif ss.turns:
        with st.spinner("Sarvam-105B is summarizing..."):
            langs = [people[p][0] if people[p][0] != "Auto" else "Hindi" for p in ("A", "B")]
            ss.summary = sarvam.summarize(client, ss.turns, langs[0], langs[1], scenario)
        ss.share_now = command == "share"
        ss.auto_open_wa = ss.share_now
    else:
        st.warning("Have a conversation first, then ask for the summary.")

# Once there is a summary, a big WhatsApp button stays at the top on every rerun.
if ss.get("summary") and ss.turns:
    wa_url = "https://wa.me/?text=" + quote(f"Ek Awaaz · {SCENARIOS[scenario]} summary\n\n{ss.summary}")
    st.link_button("Send summary on WhatsApp", wa_url, type="primary", use_container_width=True)
    if ss.pop("auto_open_wa", False):
        # Try to open WhatsApp straight away. Browsers allow this only shortly after a tap (the mic tap),
        # so the big button above stays as the fallback.
        embed_html(
                f"""<script>
                const url = {json.dumps(wa_url).replace("</", "<\\/")};
                let w = null;
                try {{ w = window.open(url, "_blank"); }} catch (e) {{}}
                if (!w) {{
                  try {{
                    const a = window.parent.document.createElement("a");
                    a.href = url; a.target = "_blank"; a.rel = "noopener";
                    window.parent.document.body.appendChild(a); a.click(); a.remove();
                  }} catch (e) {{}}
                }}
                </script>"""
            )

with st.expander("Show a document: prescription, rent agreement, bank form", expanded=False):
    d1, d2, d3 = st.columns([1, 1, 1])
    giver = d1.radio("Who is handing it over?", ["A", "B"], index=1, horizontal=True,
                     format_func=lambda p: f"Person {p}", key="doc_giver")
    doc_lang = d2.selectbox("Document language", list(NATIVE), index=list(NATIVE).index("English"), key="doc_lang")
    receiver = "B" if giver == "A" else "A"
    receiver_lang = people[receiver][0]
    d3.markdown(f"<br>Explained to **Person {receiver}** in **{receiver_lang if receiver_lang != 'Auto' else '…'}**",
                unsafe_allow_html=True)
    doc = st.file_uploader("Photo or PDF of the document", type=["png", "jpg", "jpeg", "pdf"],
                           key=f"doc_{ss['round']}")
    if doc and st.button(f"Read & explain to Person {receiver}", type="primary", use_container_width=True):
        if receiver_lang == "Auto":
            st.warning(f"Pick Person {receiver}'s language first.")
        else:
            with st.status(f"Reading document → {receiver_lang}", expanded=True) as status:
                try:
                    t0 = time.time()
                    text = sarvam.read_document(client, doc.getvalue(), doc.name, doc_lang)
                    t1 = time.time()
                    if not text:
                        raise ValueError("No text found in the document. Try a clearer photo.")
                    st.write(f"Sarvam Vision read the document ({t1 - t0:.1f}s)")
                    explanation, facts = sarvam.explain_document(client, text, receiver_lang, scenario)
                    t2 = time.time()
                    st.write(f"Explained in {receiver_lang} ({t2 - t1:.1f}s)")
                    ref_audio, ref_text = ss.voices.get(giver, (None, None))
                    if ref_audio:
                        speech_b64, cloned = sarvam.speak(client, explanation, receiver_lang, ref_audio, ref_text)
                    else:
                        res = client.text_to_speech.convert(text=explanation[:1500], language_code=sarvam.LANG_CODES[receiver_lang],
                                                            model="bulbul:v3")
                        speech_b64, cloned = res.audios[0], False
                    t3 = time.time()
                    status.update(label=f"Document explained in {receiver_lang} · {t3 - t0:.1f}s", state="complete",
                                  expanded=False)
                except Exception as e:
                    status.update(label=f"Couldn't read the document: {e}", state="error")
                    st.stop()
            ss.turns.append({"who": giver, "original": "" + text[:400] + ("…" if len(text) > 400 else ""),
                             "translated": explanation, "english": "", "facts": facts, "src": f"document ({doc_lang})",
                             "tgt": receiver_lang, "cloned": cloned, "secs": t3 - t0})
            ss.latest = sarvam.b64decode(speech_b64)
            st.rerun()

if ss.turns:
    last = ss.turns[-1]
    voice = f"in Person {last['who']}'s voice" if last["cloned"] else "standard voice"
    show_en = last["english"] and "English" not in (last["src"], last["tgt"])
    if not table_mode:
        st.markdown(
            f"""<div class="now"><div class="label">Now speaking · {last['tgt']} · {voice}</div>
            <div class="text">{esc(last['translated'])}</div>{facts_html(last['facts'])}
            <div class="orig">Person {last['who']} said in {last['src']}: {esc(last['original'])}</div>
            {f'<div class="en">🇬🇧 {esc(last["english"])}</div>' if show_en else ''}</div>""",
            unsafe_allow_html=True,
        )
    if last.get("emergency"):
        st.error(f"**Emergency detected** in what Person {last['who']} said. Get help now.", icon="🚨")
        e1, e2 = st.columns(2)
        e1.link_button("Call 108 · Ambulance", "tel:108", type="primary", use_container_width=True)
        e2.link_button("🆘 Call 112 · Emergency", "tel:112", use_container_width=True)
    links = [l for l in (sarvam.action_link(a) for a in last.get("actions", [])) if l]
    if links:
        st.markdown("**One-tap actions from what was said**")
        for col, (label, url) in zip(st.columns(len(links)), links):
            col.link_button(label, url, use_container_width=True)
    if ss.latest:
        st.audio(ss.latest, format="audio/wav", autoplay=True)

    st.markdown("#### Conversation")
    for t in reversed(ss.turns):
        side = t["who"].lower()
        voice = "cloned voice" if t["cloned"] else "standard voice"
        en = (f'<div class="en">🇬🇧 {esc(t["english"])}</div>'
              if t["english"] and "English" not in (t["src"], t["tgt"]) else "")
        st.markdown(
            f"""<div class="row {side}"><div class="bubble">
            <div class="orig">Person {t['who']} · {t['src']}: {esc(t['original'])}</div>
            <div class="trans">{esc(t['translated'])}</div>{facts_html(t['facts'])}{en}
            <div class="meta">→ {t['tgt']} · {voice} · {t['secs']:.1f}s</div></div></div>""",
            unsafe_allow_html=True,
        )

    c1, c2 = st.columns(2)
    if c1.button("Summarize in both languages", use_container_width=True, type="primary"):
        with st.spinner("Sarvam-105B is summarizing..."):
            langs = [people[p][0] if people[p][0] != "Auto" else "Hindi" for p in ("A", "B")]
            ss.summary = sarvam.summarize(client, ss.turns, langs[0], langs[1], scenario)
    if c2.button("New conversation", use_container_width=True):
        reset_conversation()

    if ss.get("summary"):
        with st.container(border=True):
            st.markdown(f"##### {SCENARIOS[scenario]} · summary")
            st.markdown(ss.summary)
        lines = [f"Ek Awaaz · {SCENARIOS[scenario]} · {datetime.now():%d %b %Y %H:%M}", ""]
        for t in ss.turns:
            lines += [f"Person {t['who']} ({t['src']}): {t['original']}", f"  → {t['tgt']}: {t['translated']}"]
            if t["english"]:
                lines.append(f"  English: {t['english']}")
            if t["facts"]:
                lines.append(f"  Critical: {' | '.join(t['facts'])}")
            lines.append("")
        lines += ["Summary", ss.summary]
        if ss.get("share_now"):
            st.success("Summary ready. Tap **Send on WhatsApp** below.")
        s1, s2 = st.columns(2)
        s1.link_button("Send on WhatsApp", use_container_width=True,
                       url="https://wa.me/?text=" + quote(f"Ek Awaaz · {SCENARIOS[scenario]} summary\n\n{ss.summary}"))
        s2.download_button("Download transcript", "\n".join(lines), file_name="ek-awaaz-transcript.txt",
                           use_container_width=True)
else:
    st.markdown(
        """<div class="empty">Pick a scenario and languages (or Auto-detect), tap the mic and speak.<br>
        The other person hears it in their language, <b>in your voice</b>.</div>""",
        unsafe_allow_html=True,
    )

st.markdown('<div class="foot">Built with Sarvam AI · Saaras · Sarvam-Translate · Sarvam-105B · Voice Cloning · Bulbul</div>',
            unsafe_allow_html=True)
