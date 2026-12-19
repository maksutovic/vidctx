"""Local walkthrough bundles. Keep observations separate from tentative interpretations."""

from bisect import bisect_right
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

from vidctx import frames, highlights, transcribe, walkthrough_media as media

SCHEMA = 1
WARNING = re.compile(r"\b(couldn.t|can.t|failed|error|retry|unable|invalid|timed out|try again)\b", re.I)


def recognize(paths):
    result = subprocess.run(
        ["swift", str(Path(__file__).with_name("recognize.swift"))],
        input="".join(f"{p}\n" for p in paths),
        text=True,
        capture_output=True,
        check=True,
    )
    return [json.loads(line) for line in result.stdout.splitlines()]


def classify(text):
    text = text.lower().replace("’", "'")
    if re.search(r"\b(ignore that|my mistake|scratch that|that's on me|i take that back)\b", text):
        return "correction"
    if re.search(r"\b(never|thought|maybe|didn't)\b", text):
        return "unclassified"
    if re.search(r"\b(something's|something is|it's|it is|this is) not working\b", text):
        return "possible_defect"
    if re.search(r"\bi don't (think we need|like how)\b", text):
        return "design"
    if re.search(r"\bhow do i\b", text) and text.endswith("?"):
        return "friction"
    if re.search(
        r"\b(doesn't make (any )?sense|makes no sense|don't understand|don't get|don't know what .* means|too much work)\b",
        text,
    ):
        return "friction"
    if re.search(
        r"\b(don't work|doesn't work|isn't working|text (is )?cut(ting)? off|a (huge |major )?bug)\b", text
    ):
        return "possible_defect"
    if re.search(r"\b(not|don't|actually)\b", text):
        return "unclassified"
    for kind, pattern in [
        ("marker", r"flag that"),
        ("possible_defect", r"that's a bug|doesn't work|failed"),
        (
            "possible_defect",
            r"i (can't|cannot) (even )?(edit|tap|push|press|select|open|save|submit|type|click)",
        ),
        (
            "possible_defect",
            r"(it|this) doesn't (choose|select|open|save|respond|load)|none of (this|it) is working",
        ),
        ("friction", r"(very|really|super|too) slow|slow performance|none of (this|it) makes sense"),
        ("expectation", r"i expected|shouldn't i be able to|i should be able to"),
        ("design", r"design tournament|rethink|redesign|more elegant"),
        (
            "request",
            r"we (really )?(should|need to|have to)|i (really )?want|it should be able to|should we (make|add|change|use)|please add|i wish|let's investigate",
        ),
        (
            "positive",
            r"i (love|like|liked) (that|the|this)|much better|looks good|really nice|that.s (great|nice)",
        ),
        ("friction", r"why did|confusing|do i have to|i hate|sucks|unacceptable|terrible|awful|very slowly"),
    ]:
        if re.search(rf"\b({pattern})\b", text):
            return kind
    return "unclassified"


def remarks(doc, states, duration):
    words = doc["words"]
    boundaries = {round(u["start"] * 1000) for u in doc["utterances"]}
    changes = [s["at_ms"] for s in states]
    starts = [round(w["start"] * 1000) for w in words]
    cuts = [0]
    for i in range(1, len(words)):
        # Allow extra hesitation after fillers without merging separate observations.
        filler = words[i - 1]["word"].lower().rstrip(",") in {"uh", "um"}
        if (
            starts[i] - starts[i - 1] >= (2500 if filler else 1800)
            or words[i - 1]["word"].endswith((".", "!", "?"))
            or any(starts[i - 1] < t <= starts[i] for t in boundaries)
            # Run-on recognition can span many screens. Prefer a clause break
            # after 10 seconds and limit each fragment to 15 seconds of starts.
            or starts[i] - starts[cuts[-1]] >= 15000
            or (
                starts[i] - starts[cuts[-1]] >= 10000
                and (
                    words[i - 1]["word"].endswith(",")
                    or words[i]["word"].lower() in {"and", "but", "so", "um"}
                )
            )
        ):
            cuts.append(i)
    result = []
    for a, b in zip(cuts, cuts[1:] + [len(words)]):
        if a == b:
            continue
        text = " ".join(w["word"] for w in words[a:b])
        start, end = starts[a], round(words[b - 1]["end"] * 1000)
        kind = classify(text)
        item = dict(
            id=f"r{a}", word_range=[a, b], start_ms=start, end_ms=end, text=text, kind=kind, speaker="unknown"
        )
        # Keep the phrase intact for classification. Each half-open span belongs
        # to exactly one screen, even if a transition falls in the middle of a cue.
        spans = []
        for index in range(a, b):
            state = states[max(0, bisect_right(changes, starts[index]) - 1)]["id"]
            if not spans or spans[-1]["state"] != state:
                spans.append(dict(state=state, word_range=[index, index + 1]))
            else:
                spans[-1]["word_range"][1] = index + 1
        item["spans"] = spans
        if kind == "marker":
            item.update(
                range_ms=[max(0, start - 8000), min(duration, start + 4000)],
                truncated=start < 8000 or start + 4000 > duration,
            )
        result.append(item)
    return result


def link_visible_phrases(quotes, states, lines):
    """Link newly visible speech without assuming dictation, intent or a successful save."""

    def normalize(text):
        return " " + " ".join(re.findall(r"\w+", text.casefold())) + " "

    screens = [normalize(" ".join(row["text"] for row in rows)) for rows in lines]
    times = [s["at_ms"] for s in states]
    for q in quotes:
        phrase = normalize(q["text"])
        if len(phrase.split()) < 4:
            continue
        first = bisect_right(times, q["start_ms"])
        last = bisect_right(times, q["end_ms"] + 4000)
        if first and phrase in screens[first - 1]:
            continue  # The speaker may simply be reading existing text.
        for i in range(first, last):
            if phrase in screens[i]:
                q["visible_text_state"] = states[i]["id"]
                break


def keyboard_suggestion(row, rows):
    """Vision bounds are normalized from the lower left. Keep full error messages."""
    if row["text"].strip().casefold().replace("’", "'") != "can't":
        return False
    y = row["bounds"][1]
    return y < 0.5 and any(r["text"].casefold() == "can" and abs(r["bounds"][1] - y) < 0.03 for r in rows)


def timeline(states, lines, doc, duration):
    quotes = remarks(doc, states, duration)
    link_visible_phrases(quotes, states, lines)
    events = []
    skip_until = 0
    for i, rows in enumerate(lines):
        if i < skip_until:
            continue
        hit = next(
            (row for row in rows if WARNING.search(row["text"]) and not keyboard_suggestion(row, rows)), None
        )
        if hit is None:
            continue
        key = hit["text"].casefold()
        j = i + 1
        while j < len(lines) and any(row["text"].casefold() == key for row in lines[j]):
            j += 1
        skip_until = j
        start = states[i]["at_ms"]
        end = states[j]["at_ms"] if j < len(states) else duration
        evidence = {
            role: states[k]["id"]
            for role, k in [("before", i - 1), ("change", i), ("after", j)]
            if 0 <= k < len(states)
        }
        candidates = [q for q in quotes if q["end_ms"] >= start - 4000 and q["start_ms"] <= end + 8000]

        def rank(q):
            phrase = q["text"].casefold().strip(" .!?")
            match = len(phrase) >= 5 and any(phrase in row["text"].casefold() for row in rows)
            return (not match, max(0, start - q["end_ms"], q["start_ms"] - end))

        events.append(
            dict(
                id=f"warning-{start}",
                kind="warning_candidate",
                range_ms=[start, end],
                evidence=evidence,
                signal=WARNING.search(key)[0],
                bounds=hit["bounds"],
                ocr_confidence=hit["confidence"],
                expected=None,
                candidate_remarks=[q["id"] for q in sorted(candidates, key=rank)],
            )
        )
    return dict(
        schema_version=SCHEMA,
        states=states,
        events=events,
        remarks=quotes,
        unclassified=sum(q["kind"] == "unclassified" for q in quotes),
    )


def stamp(ms):
    return f"{ms // 60000}:{ms % 60000 / 1000:06.3f}"


def review(data, warnings, summary):
    lines = ["# Walkthrough review", "", *warnings, "", "## Possible warnings", ""]
    states = {s["id"]: s for s in data["states"]}
    lines[2:2] = [
        f"Start with {len(summary['first_pass'])} screens from [highlights.json](highlights.json). "
        f"The full timeline contains {len(states)} screens. "
        "All remarks are included. Screen wording is an OCR suggestion.",
        "",
        " · ".join(
            f"[{stamp(states[sid]['at_ms'])}]({states[sid]['path']})" for sid in summary["first_pass"]
        ),
        "",
    ]
    if not data["events"]:
        lines.append("No warning candidates identified. Check the visual timeline for missed changes.")
    for e in data["events"]:
        links = [f"[{role}]({states[sid]['path']})" for role, sid in e["evidence"].items()]
        lines += [
            f"- {stamp(e['range_ms'][0])} · OCR matched “{e['signal']}” · " + " / ".join(links),
            "  Nearby remarks " + (", ".join(e["candidate_remarks"]) or "unavailable"),
        ]
    if data["events"]:
        lines += [
            "",
            "A warning alone cannot establish whether a write succeeded. Check saved state before retrying.",
        ]

    lines += [
        "",
        "## Spoken feedback",
        "",
        "Labels are tentative. Each remark links to a representative screen.",
        "",
    ]
    for classified in (True, False):
        if not classified:
            lines += ["", f"## Other narration ({data['unclassified']} unclassified)", ""]
        for q in summary["remarks"]:
            if (q["kind"] != "unclassified") != classified:
                continue
            screen = states[q["state"]]
            links = f"[{stamp(screen['at_ms'])}]({screen['path']})"
            for role in ("before", "after"):
                if role in q:
                    links += f" · [{role}]({states[q[role]]['path']})"
            if hint := q.get("screen_wording"):
                links += f" · [Screen wording “{hint['text']}”]({states[hint['state']]['path']})"
            if "visible_text_state" in q:
                match = states[q["visible_text_state"]]
                links += f" · [Matching text at {stamp(match['at_ms'])}]({match['path']})"
            kind = q["kind"].replace("_", " ") if classified else "speech"
            lines.append(f"- {stamp(q['start_ms'])} · **{kind}** · “{q['text']}” {links} ({q['id']})")
    lines += ["", "<details><summary>Full visual timeline</summary>", ""]
    for s in data["states"]:
        lines.append(f"- [{stamp(s['at_ms'])}]({s['path']})")
    lines += [
        "",
        "</details>",
        "",
        "## Before sharing",
        "",
        "- [ ] Check missed transitions and unclassified speech.",
        "- [ ] Review all frames, text and metadata for sensitive information.",
    ]
    return "\n".join(lines) + "\n"


def run(video, out, args, build_manifest, write_transcript_md):
    session = media.probe(video, args.audio_stream)
    with video.open("rb") as source:
        fingerprint = hashlib.file_digest(source, "sha256").hexdigest()
    session.update(
        schema_version=SCHEMA,
        tool_version=version("vidctx"),
        sha256=fingerprint,
        privacy="local",
        model=transcribe.MODEL,
        analysis_version=5,
    )
    old = out / "session.json"
    if out.exists() and any(out.iterdir()) and not old.is_file():
        raise ValueError("Use a separate walkthrough output directory")
    prior = json.loads(old.read_text()) if old.exists() else {}
    if old.exists() and prior.get("sha256") != fingerprint:
        raise ValueError("Output contains a different recording. Choose another --out directory")
    cached = not args.retranscribe and all(prior.get(k) == session[k] for k in session)
    warnings = ["Sampling can miss brief changes. OCR only checks retained screens for English warnings."]
    pts, kept = media.scan(video, session["video_stream"])
    session.update(origin_us=pts[0], samples=len(pts), warnings=warnings)
    session["contact"] = args.contact
    session["frame_count"] = len(kept)
    duration = session["duration_ms"]
    info = frames.probe(video)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        root = Path(tmp)
        dest = root / "transcript.json"
        if cached and (out / dest.name).exists():
            doc = json.loads((out / dest.name).read_text())
            dest.write_text(json.dumps(doc, indent=1))
        else:
            doc = media.narration(video, session, dest)
        if not doc["words"]:
            warnings.append("No speech detected. Review visual evidence manually.")
        paths = media.extract(video, session["video_stream"], kept, args.width, root / "frames")
        states = [
            dict(
                id=f"s{i}",
                at_ms=round((pts[i] - pts[0]) / 1000),
                pts_us=pts[i],
                path=str(path.relative_to(root)),
            )
            for i, path in zip(kept, paths)
        ]
        try:
            lines = recognize(paths)
            if len(lines) != len(paths):
                raise ValueError("Incomplete OCR")
            session["ocr"] = "Vision"
        except (OSError, subprocess.CalledProcessError, ValueError):
            session["ocr"] = None
            warnings.append("OCR unavailable. Warning detection disabled.")
            lines = [[] for _ in paths]
        data = timeline(states, lines, doc, duration)
        summary = highlights.build(data, lines, duration)
        seconds = [s["at_ms"] / 1000 for s in states]
        manifest = build_manifest(
            range(len(states)),
            seconds,
            {t: ["visual"] for t in seconds},
            [s["path"] for s in states],
            doc,
            duration / 1000,
            {},
        )
        for entry, until in zip(manifest, seconds[1:] + [duration / 1000]):
            entry["until"] = until
            active = next((u for u in doc["utterances"] if u["start"] <= entry["t"] < u["end"]), {})
            entry.update(utterance_start=active.get("start"), utterance=active.get("text"))
            entry["said"] = [
                dict(start=u["start"], text=u["text"])
                for u in doc["utterances"]
                if u["start"] < until and u["end"] > entry["t"]
            ]
        write_transcript_md(root / "transcript.md", {"source": video.name}, info, doc, "walkthrough")
        for name, payload in [
            ("highlights", summary),
            ("manifest", manifest),
            ("walkthrough", data),
            ("session", session),
        ]:
            (root / f"{name}.json").write_text(json.dumps(payload, indent=1))
        (root / "review.md").write_text(review(data, warnings, summary))
        if args.contact:
            frames.contact_sheet(video, root / "contact.jpg", duration / 1000)
        out.mkdir(exist_ok=True)
        (out / "frames").mkdir(exist_ok=True)
        for path in paths:
            path.replace(out / "frames" / path.name)
        if prior:
            for number in range(len(paths) + 1, prior.get("frame_count", 0) + 1):
                (out / "frames" / f"{number:06d}.jpg").unlink(missing_ok=True)
            if prior.get("contact") and not args.contact:
                (out / "contact.jpg").unlink(missing_ok=True)
        for path in root.iterdir():
            if path.is_file():
                path.replace(out / path.name)
    for warning in warnings:
        print(warning, file=sys.stderr)
