"""Browser end-to-end test: two real Chromium instances, each with a synthesized WAV file as its
microphone (Chrome's fake capture device), run the whole flow through the actual web page:
start a call, join by link, speak, see the translated transcript on the other side. The doctor's
dose sentence must stop at the confirm card until the doctor taps Send; then every documents tab.

Run the server first (uvicorn call.server:app --port 8000), then:
  python call/browser_test.py [--url http://localhost:8000] [--shots DIR] [--headed]
"""

import argparse
import asyncio
import base64
import io
import sys
import tempfile
import wave
from array import array
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
sys.path.insert(0, str(ROOT / "eval"))
import _sarvam as s  # noqa: E402
from run_eval import load_env  # noqa: E402

URL = "http://localhost:8000"
PATIENT = ("Hindi", "नमस्ते डॉक्टर साहब, मेरे बेटे को कल रात से बहुत तेज़ बुखार है और वह कुछ खा नहीं रहा है।")
DOCTOR = ("Tamil", "அவனுக்கு உணவுக்குப் பிறகு ஒரு நாளைக்கு மூன்று முறை பாராசிட்டமால் 250 மி.கி கொடுங்கள்.")


def mic_file(lang, text, lead, total, path):
    """lead seconds of silence, the sentence, then silence up to total seconds; 48 kHz for Chrome."""
    res = s.client().text_to_speech.convert(text=text, language_code=s.LANG_CODES[lang], model="bulbul:v3",
                                            speech_sample_rate=16000)
    w = wave.open(io.BytesIO(base64.b64decode(res.audios[0])))
    speech = array("h", w.readframes(w.getnframes()))
    up = array("h")
    for i in range(len(speech)):  # 16 kHz -> 48 kHz, linear interpolation
        a, b = speech[i], speech[min(i + 1, len(speech) - 1)]
        up.extend((a, (2 * a + b) // 3, (a + 2 * b) // 3))
    pad = lambda secs: array("h", bytes(int(secs * 48000) * 2))  # noqa: E731
    pcm = pad(lead) + up + pad(max(0.0, total - lead - len(up) / 48000))
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(48000)
        out.writeframes(pcm.tobytes())


async def browser(pw, wav, headed):
    b = await pw.chromium.launch(headless=not headed, args=[
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}%noloop", "--autoplay-policy=no-user-gesture-required"])
    page = await (await b.new_context(viewport={"width": 1280, "height": 820}, permissions=["microphone"])).new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    return b, page, errors


async def main(shots, headed, url):
    global URL
    URL = url
    load_env()
    tmp = Path(tempfile.mkdtemp())
    # Each file starts when that browser's mic opens. The patient talks 14 s in (after the doctor has
    # joined). The doctor replies 40 s after joining, once the ~10 s translation has finished playing:
    # while it plays, the doctor's mic is paused by design and anything said then is dropped.
    mic_file(*PATIENT, lead=14, total=80, path=tmp / "patient.wav")
    mic_file(*DOCTOR, lead=40, total=80, path=tmp / "doctor.wav")
    shots = Path(shots)
    shots.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as pw:
        pb, patient, perr = await browser(pw, tmp / "patient.wav", headed)
        db, doctor, derr = await browser(pw, tmp / "doctor.wav", headed)

        await patient.goto(URL)
        await patient.fill("#sName", "Ravi Kumar")
        await patient.select_option("#sLang", "Hindi")
        await patient.screenshot(path=shots / "1-start.png")
        await patient.click("#startBtn")
        await patient.wait_for_selector("#waiting:not([hidden])")
        link = await patient.input_value("#inviteLink")
        await patient.screenshot(path=shots / "2-waiting.png")
        print("invite link", link)

        await doctor.goto(link)
        await doctor.wait_for_selector("#inviteFrom:not([hidden])")
        await doctor.fill("#jName", "Dr. Meena Iyer")
        await doctor.select_option("#jLang", "Tamil")
        await doctor.screenshot(path=shots / "3-join.png")
        await doctor.click("#joinBtn")
        await patient.wait_for_selector("#waiting[hidden]", state="attached", timeout=15000)
        print("both in the call")
        await doctor.wait_for_selector("#settings:not([hidden])")
        await doctor.check("#voiceConsent")  # the voice note after the call will be in the doctor's voice

        # Patient's sentence -> doctor sees it in Tamil
        await doctor.wait_for_selector(".bubble.them .orig", timeout=40000)
        print("doctor sees:", await doctor.inner_text(".bubble.them .msg"))
        await doctor.wait_for_selector(".bubble.them .lat", timeout=20000)
        await doctor.screenshot(path=shots / "4-doctor-hears-patient.png")

        # Doctor's reply has a dose, so it waits for the doctor to confirm the read-back
        await doctor.wait_for_selector("#confirmCard:not([hidden])", timeout=60000)
        await patient.wait_for_selector(".bubble.them.held", timeout=10000)
        print("doctor confirm card:", (await doctor.inner_text("#confirmCard")).replace(chr(10), " | "))
        await doctor.screenshot(path=shots / "5a-doctor-confirms-dose.png")
        await patient.screenshot(path=shots / "5b-patient-waits.png")
        await doctor.click("#cfYes")

        # Then the patient sees and hears it in Hindi
        await patient.wait_for_selector(".bubble.them:not(.held) .orig", timeout=60000)
        print("patient sees:", await patient.inner_text(".bubble.them:last-child .msg"))
        await patient.wait_for_selector(".bubble.them .ok", timeout=20000)  # "confirmed by" badge
        await patient.wait_for_timeout(4000)  # let the spoken translation play
        await patient.screenshot(path=shots / "5-patient-hears-doctor.png")
        print("latency badges:", await patient.locator(".lat").all_inner_texts(), await doctor.locator(".lat").all_inner_texts())

        await patient.click("#summaryBtn")
        await patient.wait_for_function("!document.querySelector('#summaryText').textContent.includes('Writing')",
                                        timeout=90000)
        await patient.screenshot(path=shots / "6-summary.png")
        print("summary:", (await patient.inner_text("#summaryText"))[:300])
        for n, tab in enumerate(("rx", "note", "record")):
            await patient.click(f"#tabs button[data-tab={tab}]")
            await patient.screenshot(path=shots / f"6{'bcd'[n]}-{tab}.png", full_page=True)
            print(f"{tab}:", (await patient.inner_text(f"#tab-{tab}"))[:300].replace(chr(10), " | "))

        await patient.click("#sheetClose")
        await doctor.set_viewport_size({"width": 390, "height": 844})
        await doctor.screenshot(path=shots / "7-doctor-mobile.png")
        for b in (pb, db):
            await b.close()

    for who, errs in (("patient", perr), ("doctor", derr)):
        print(f"{who} page errors: {errs or 'none'}")
    print(f"screenshots in {shots}")
    return 1 if perr or derr else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--shots", default=str(Path(tempfile.gettempdir()) / "ekawaaz-shots"))
    p.add_argument("--headed", action="store_true")
    p.add_argument("--url", default=URL)
    a = p.parse_args()
    sys.exit(asyncio.run(main(a.shots, a.headed, a.url.rstrip("/"))))
