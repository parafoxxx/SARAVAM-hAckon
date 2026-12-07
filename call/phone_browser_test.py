"""Browser test of the simulated basic phone, on a server with no Twilio settings: a doctor in the call
page invites a "Simulated phone"; a second browser opens it, answers, and speaks Hindi. The doctor must
see the English translation, then reply in English, and the phone must receive the reply as 8 kHz
mu-law audio. Each browser's microphone is a synthesized WAV file.

Run the server first (uvicorn call.server:app --port 8000), then:
  python call/phone_browser_test.py [--url http://localhost:8000] [--shots DIR]
"""

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_test import browser, load_env, mic_file  # noqa: E402

PATIENT = ("Hindi", "नमस्ते डॉक्टर, मुझे कल से खांसी और गले में दर्द है।")
DOCTOR = ("English", "Please drink warm water and take rest today.")


async def main(url, shots):
    load_env()
    tmp = Path(tempfile.mkdtemp())
    mic_file(*PATIENT, lead=4, total=60, path=tmp / "patient.wav")  # starts when the phone answers
    mic_file(*DOCTOR, lead=40, total=90, path=tmp / "doctor.wav")  # starts when the call page opens
    shots = Path(shots)
    shots.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as pw:
        db, doctor, derr = await browser(pw, tmp / "doctor.wav", False)
        pb, phone, perr = await browser(pw, tmp / "patient.wav", False)
        await phone.set_viewport_size({"width": 420, "height": 860})

        await doctor.goto(url)
        await doctor.fill("#sName", "Dr. Meena Iyer")
        await doctor.select_option("#sLang", "English")
        await doctor.click("#sRole button:has-text('Doctor')")
        await doctor.click("#startBtn")
        await doctor.wait_for_selector("#phonePanel:not([hidden])")
        await doctor.select_option("#dialLang", "Hindi")
        await doctor.click("#simBtn")
        link = await doctor.input_value("#pinBox input")
        await doctor.screenshot(path=shots / "sim-1-invite.png")
        print("simulated phone link:", link)

        await phone.goto(link)
        await phone.screenshot(path=shots / "sim-2-ringing.png")
        await phone.click("#answer")
        await phone.wait_for_selector("body[data-connected]")
        await doctor.wait_for_selector("#waiting[hidden]", state="attached", timeout=15000)
        print("doctor sees:", await doctor.inner_text("#themLang"))

        await doctor.wait_for_selector(".bubble.them .orig", timeout=45000)
        print("doctor reads:", await doctor.inner_text(".bubble.them .msg"))
        await phone.wait_for_function("Number(document.body.dataset.heard || 0) > 16000", timeout=70000)
        heard = int(await phone.evaluate("document.body.dataset.heard"))
        print(f"phone heard {heard / 8000:.1f}s of the doctor's reply")
        print("phone's turn on the doctor's screen:", await doctor.inner_text(".bubble.mine .orig"))
        await phone.screenshot(path=shots / "sim-3-connected.png")
        await doctor.screenshot(path=shots / "sim-4-doctor.png")
        await phone.click("#hangup")
        await doctor.wait_for_selector("#waiting:not([hidden])", timeout=10000)
        print("hang-up seen by the doctor")
        for b in (db, pb):
            await b.close()

    for who, errs in (("doctor", derr), ("phone", perr)):
        print(f"{who} page errors: {errs or 'none'}")
    print(f"screenshots in {shots}")
    ok = not derr and not perr
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--shots", default=str(Path(tempfile.gettempdir()) / "ekawaaz-shots"))
    a = p.parse_args()
    sys.exit(asyncio.run(main(a.url.rstrip("/"), a.shots)))
