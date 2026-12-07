"""Critical-fact preservation benchmark for Ek Awaaz's medical translation.

Each case in cases.json is a clinical sentence plus the facts that must survive translation
(doses, negations, before/after food, conditions, gender). Every case is translated into each
target language by three systems:

  two_pass        Sarvam-Translate English reference -> Sarvam-105B (what Ek Awaaz ships)
  llm_only        Sarvam-105B alone, same prompt, no reference
  translate_only  Sarvam-Translate alone, source -> target

A judge model (Sarvam-105B, temperature 0) then marks each fact in each translation as
yes / missing / wrong. The judge never sees which system wrote the translation, and as a
control it also judges the untranslated source sentences, which should score ~100%.

Usage:
  python eval/run_eval.py                     # full run
  python eval/run_eval.py --limit 3 --langs Tamil   # quick smoke test
  python eval/run_eval.py --report eval/results/run-XXXX.json   # rebuild RESULTS.md only
"""

import argparse
import json
import math
import random
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
import _sarvam as s  # noqa: E402

HERE = Path(__file__).resolve().parent
SYSTEMS = ("two_pass", "llm_only", "translate_only")
SYSTEM_NAMES = {
    "two_pass": "Two-pass (Ek Awaaz)",
    "llm_only": "Sarvam-105B alone",
    "translate_only": "Sarvam-Translate alone",
}
DEFAULT_LANGS = ("Hindi", "Tamil", "Telugu", "Bengali", "Marathi")


def load_env():
    env = ROOT / ".env"
    if env.exists():
        import os
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def retry(fn, tries=4):
    for i in range(tries):
        try:
            return fn()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 ** i + random.random())


def run_system(c, system, case, tgt):
    """Returns (translation, seconds). Retries two_pass/llm_only if 105B failed and it fell back."""
    t0 = time.time()
    if system == "translate_only":
        res = retry(lambda: c.text.translate(
            input=case["text"], source_language_code=s.LANG_CODES[case["src"]],
            target_language_code=s.LANG_CODES[tgt], model="sarvam-translate:v1"))
        return res.translated_text, time.time() - t0
    for attempt in range(3):
        t0 = time.time()
        out, _facts, _en, extras = retry(lambda: s.translate(
            c, case["text"], case["src"], tgt, [], "doctor", reference=(system == "two_pass")))
        if not extras.get("fallback"):
            return out, time.time() - t0
        time.sleep(2 + attempt * 3)
    raise RuntimeError("Sarvam-105B kept failing, so the translation fell back to Sarvam-Translate")


def judge(c, text, lang, facts):
    """Returns a verdict per fact: 'yes', 'missing' or 'wrong', plus a short reason."""
    numbered = "\n".join(f"{i + 1}. {f}" for i, f in enumerate(facts))
    system = (
        "You check medical translations for patient safety. You get a text in "
        f"{lang} and a numbered list of facts in English. For each fact decide whether the text conveys it:\n"
        '- "yes": conveyed with the same meaning\n'
        '- "missing": not stated at all\n'
        '- "wrong": stated but changed (different number, dose, unit or timing, negation lost or added, '
        "before/after swapped, condition turned into a command, question turned into a statement, wrong gender)\n"
        "Judge meaning only, not wording or style. Numbers may be written as words or in native digits; "
        "drug names may be transliterated. Be strict: a patient will act on this text.\n"
        'Reply with JSON only: {"verdicts": [{"n": 1, "verdict": "yes|missing|wrong", "why": "<short reason if not yes>"}]}'
    )
    user = f"Text ({lang}):\n{text}\n\nFacts:\n{numbered}"

    def call():
        res = c.chat.completions(
            model="sarvam-105b",
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=0,
            max_tokens=8192,  # it reasons first; the 2048 default sometimes ends before the answer
        )
        data = s._parse_json(res.choices[0].message.content or "")
        by_n = {int(v["n"]): v for v in data["verdicts"]}
        out = []
        for i in range(len(facts)):
            v = by_n.get(i + 1, {})
            verdict = str(v.get("verdict", "")).lower()
            if verdict not in ("yes", "missing", "wrong"):
                raise ValueError(f"bad verdict for fact {i + 1}: {v}")
            out.append({"fact": facts[i], "verdict": verdict, "why": v.get("why", "")})
        return out

    return retry(call)


def run(args):
    load_env()
    c = s.client()
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    if args.limit:
        cases = cases[: args.limit]
    langs = args.langs.split(",") if args.langs else DEFAULT_LANGS

    jobs = [(case, tgt, system) for case in cases for tgt in langs if tgt != case["src"] for system in SYSTEMS]
    random.Random(0).shuffle(jobs)  # interleave systems so rate limits hit them evenly
    print(f"{len(cases)} cases x {len(langs)} languages -> {len(jobs)} translations + judging")

    done = [0]

    def work(job):
        case, tgt, system = job
        try:
            text, secs = run_system(c, system, case, tgt)
            verdicts = judge(c, text, tgt, case["facts"])
            row = {"id": case["id"], "src": case["src"], "tgt": tgt, "system": system, "tags": case["tags"],
                   "source": case["text"], "translation": text, "seconds": secs, "verdicts": verdicts}
        except Exception as e:
            row = {"id": case["id"], "src": case["src"], "tgt": tgt, "system": system, "tags": case["tags"],
                   "source": case["text"], "error": f"{type(e).__name__}: {e}"}
        done[0] += 1
        if done[0] % 20 == 0 or done[0] == len(jobs):
            print(f"  {done[0]}/{len(jobs)}", flush=True)
        return row

    def control(case):
        try:
            return {"id": case["id"], "verdicts": judge(c, case["text"], case["src"], case["facts"])}
        except Exception as e:
            return {"id": case["id"], "error": f"{type(e).__name__}: {e}"}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(work, jobs))
        controls = list(pool.map(control, cases))

    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"run-{datetime.now():%Y%m%d-%H%M}.json"
    path.write_text(json.dumps({"langs": list(langs), "rows": rows, "controls": controls},
                               ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Saved {path.relative_to(ROOT)}")
    return path


def rejudge(path, workers):
    """Judge saved translations again, but only those whose facts in cases.json have changed since."""
    load_env()
    c = s.client()
    facts = {x["id"]: x["facts"] for x in json.loads((HERE / "cases.json").read_text(encoding="utf-8"))}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    todo = sum(1 for r in data["rows"] if [v["fact"] for v in r.get("verdicts", [])] != facts[r["id"]])
    print(f"Re-judging {todo} of {len(data['rows'])} translations whose facts changed (the rest keep their verdicts)")

    def changed(row):
        return [v["fact"] for v in row.get("verdicts", [])] != facts[row["id"]]

    def work(row):
        if "translation" in row and (changed(row) or "error" in row):
            row.pop("error", None)
            try:
                row["verdicts"] = judge(c, row["translation"], row["tgt"], facts[row["id"]])
            except Exception as e:
                row.pop("verdicts", None)
                row["error"] = f"{type(e).__name__}: {e}"
        return row

    def control(cr):
        case = next(x for x in json.loads((HERE / "cases.json").read_text(encoding="utf-8")) if x["id"] == cr["id"])
        if "verdicts" in cr and [v["fact"] for v in cr["verdicts"]] == case["facts"]:
            return cr  # facts unchanged: keep the earlier verdicts
        try:
            return {"id": cr["id"], "verdicts": judge(c, case["text"], case["src"], case["facts"])}
        except Exception as e:
            return {"id": cr["id"], "error": f"{type(e).__name__}: {e}"}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        data["rows"] = list(pool.map(work, data["rows"]))
        data["controls"] = list(pool.map(control, data["controls"]))
    data["rejudged_from"] = Path(path).name
    out = Path(path).resolve().with_name(Path(path).stem + "-rejudged.json")
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Saved {out.relative_to(ROOT)}")
    return out


# ---------- report ----------

def wilson(k, n, z=1.96):
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return centre - half, centre + half


def pct(x):
    return f"{100 * x:.1f}%"


def stats(rows):
    facts = [v["verdict"] for r in rows for v in r["verdicts"]]
    n = len(facts)
    yes, wrong = facts.count("yes"), facts.count("wrong")
    perfect = sum(all(v["verdict"] == "yes" for v in r["verdicts"]) for r in rows)
    return {"n": n, "yes": yes, "wrong": wrong, "missing": facts.count("missing"),
            "sentences": len(rows), "perfect": perfect}


def percentile(xs, q):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = (len(xs) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def report(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    ok = [r for r in data["rows"] if "verdicts" in r]
    errors = [r for r in data["rows"] if "error" in r]
    by_sys = defaultdict(list)
    for r in ok:
        by_sys[r["system"]].append(r)

    lines = [
        "# Critical-fact preservation: results",
        "",
        f"Run file: `{Path(path).resolve().relative_to(ROOT).as_posix()}`. Generated by [run_eval.py](run_eval.py).",
        "",
        f"{len({r['id'] for r in ok})} clinical sentences (English and Hindi) translated into "
        f"{', '.join(data['langs'])}. Each fact that must survive (dose, negation, before/after food, condition, "
        "gender…) is judged *yes*, *missing* or *wrong*. **Wrong** is the dangerous case: the patient hears a "
        "different instruction.",
        "",
        "## Overall",
        "",
        "| System | Facts preserved | 95% CI | Facts changed (wrong) | Missing | Sentences 100% correct | Median latency |",
        "|---|---|---|---|---|---|---|",
    ]
    for sys_ in SYSTEMS:
        rs = by_sys.get(sys_, [])
        if not rs:
            continue
        st = stats(rs)
        lo, hi = wilson(st["yes"], st["n"])
        med = statistics.median(r["seconds"] for r in rs)
        lines.append(
            f"| {SYSTEM_NAMES[sys_]} | **{pct(st['yes'] / st['n'])}** ({st['yes']}/{st['n']}) | "
            f"{pct(lo)}–{pct(hi)} | {pct(st['wrong'] / st['n'])} ({st['wrong']}) | "
            f"{pct(st['missing'] / st['n'])} ({st['missing']}) | "
            f"{pct(st['perfect'] / st['sentences'])} ({st['perfect']}/{st['sentences']}) | {med:.1f}s |")

    def table(title, key_fn, keys):
        lines.extend(["", f"## {title}", "", "| | " + " | ".join(SYSTEM_NAMES[x] for x in SYSTEMS) + " |",
                      "|---" * (len(SYSTEMS) + 1) + "|"])
        for k in keys:
            cells = []
            for sys_ in SYSTEMS:
                rs = [r for r in by_sys.get(sys_, []) if key_fn(r, k)]
                st = stats(rs) if rs else None
                cells.append(f"{pct(st['yes'] / st['n'])} ({st['wrong']} wrong)" if st and st["n"] else "–")
            lines.append(f"| {k} | " + " | ".join(cells) + " |")

    table("By target language", lambda r, k: r["tgt"] == k, data["langs"])
    tags = sorted({t for r in ok for t in r["tags"]})
    table("By kind of sentence (facts preserved, by tag)", lambda r, k: k in r["tags"], tags)

    lines.extend(["", "## Latency per translation call", "",
                  "| System | p50 | p95 | API calls |", "|---|---|---|---|"])
    calls = {"two_pass": "2 (Translate → 105B)", "llm_only": "1 (105B)", "translate_only": "1 (Translate)"}
    for sys_ in SYSTEMS:
        secs = [r["seconds"] for r in by_sys.get(sys_, [])]
        if secs:
            lines.append(f"| {SYSTEM_NAMES[sys_]} | {percentile(secs, .5):.1f}s | {percentile(secs, .95):.1f}s | {calls[sys_]} |")

    ctrl = [v["verdict"] for cr in data["controls"] if "verdicts" in cr for v in cr["verdicts"]]
    lines.extend([
        "", "## Judge sanity check", "",
        f"The judge also scored the untranslated source sentences against their own facts: "
        f"**{pct(ctrl.count('yes') / len(ctrl)) if ctrl else 'n/a'}** marked preserved "
        f"({ctrl.count('yes')}/{len(ctrl)}). Anything below 100% is judge error, which puts a floor on how much "
        "to trust small differences above.",
    ])

    wrong = [(r, v) for r in by_sys.get("two_pass", []) for v in r["verdicts"] if v["verdict"] != "yes"]
    lines.extend(["", "## Where the two-pass pipeline still fails", "",
                  "Every fact the judge did not mark *yes* for Ek Awaaz's own pipeline. Read these: some are judge "
                  "mistakes, the rest are the next things to fix.", "",
                  "| Case | → | Fact | Verdict | Judge's reason | Translation |", "|---|---|---|---|---|---|"])
    for r, v in sorted(wrong, key=lambda x: (x[1]["verdict"] != "wrong", x[0]["id"], x[0]["tgt"])):
        esc = lambda t: str(t).replace("|", "\\|").replace("\n", " ")  # noqa: E731
        lines.append(f"| {r['id']} | {r['tgt']} | {esc(v['fact'])} | {v['verdict']} | {esc(v['why'])} | "
                     f"{esc(r['translation'])} |")
    if not wrong:
        lines.append("| – | – | none | – | – | – |")

    lines.extend(["", "## Limits of this benchmark", "",
                  "- The judge is Sarvam-105B, the same model family as two of the systems. It is blind to which "
                  "system wrote each translation, but a judge from a different vendor or a native-speaker review "
                  "would be stronger.",
                  "- The inputs are clean text, so speech-recognition errors are not measured here (see "
                  "[latency.py](latency.py) for the full speech pipeline).",
                  "- Facts within one sentence are correlated, so the confidence interval is somewhat optimistic.",
                  ])
    if errors:
        lines.append(f"- {len(errors)} translations failed with API errors and are excluded.")

    out = HERE / "RESULTS.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {out.relative_to(ROOT)}")
    for sys_ in SYSTEMS:
        if by_sys.get(sys_):
            st = stats(by_sys[sys_])
            print(f"  {SYSTEM_NAMES[sys_]:<24} {pct(st['yes'] / st['n']):>6} preserved, {st['wrong']} wrong")
    if errors:
        print(f"  {len(errors)} errors, e.g. {errors[0]['error'][:200]}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, help="only the first N cases")
    p.add_argument("--langs", help="comma-separated target languages")
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--report", help="rebuild RESULTS.md from an existing run file")
    p.add_argument("--rejudge", help="re-judge an existing run's translations against the current cases.json")
    a = p.parse_args()
    report(a.report or (rejudge(a.rejudge, a.workers) if a.rejudge else run(a)))
