"""A small first reading of a walkthrough, with references into the complete timeline."""

from bisect import bisect_right
from difflib import SequenceMatcher
import re


def tokens(text):
    return re.findall(r"\w+", text.casefold())


def wording_hint(spoken, rows):
    """Only compare complete two-word labels or a month beside an identical day.

    Free-form fields may contain the tester's own typos. Avoid treating those
    as vocabulary, even when the OCR result itself is confident.
    """
    candidates = set()
    months = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}
    for row in rows:
        if row["confidence"] < 0.85:
            continue
        visible = re.findall(r"\w+", row["text"])
        for a, b in zip(visible, visible[1:]):
            date = a.lower() in months and b.isdigit()
            if not date and (len(visible) != 2 or not a.isalpha() or not b.isalpha()):
                continue
            for x, y in zip(spoken, spoken[1:]):
                if y == b.casefold() and (date or len(y) >= 4):
                    word, target = x, a.casefold()
                elif not date and x == a.casefold() and len(x) >= 4:
                    word, target = y, b.casefold()
                else:
                    continue
                if word == target or not word.isalpha() or min(len(word), len(target)) < 3:
                    continue
                if {word, target} & {"not", "none", "never"}:
                    continue
                # A shorter prefix is often text still being typed or sliding off screen.
                if not date and (word.startswith(target) or target.startswith(word)):
                    continue
                similarity = SequenceMatcher(None, word, target).ratio()
                # A shared long prefix can survive a phonetic transcription
                # error even where the last few letters differ substantially.
                if similarity >= 0.8 or (word[:4] == target[:4] and similarity >= 0.5):
                    candidates.add(f"{a} {b}")
    if len(candidates) == 1:
        return candidates.pop()


def build(data, lines, duration):
    states = data["states"]
    times = [s["at_ms"] for s in states]
    positions = {s["id"]: i for i, s in enumerate(states)}
    selected = {sid for e in data["events"] for sid in e["evidence"].values()}
    remarks = []
    for q in data["remarks"]:
        words = tokens(q["text"])
        content = {w for w in words if len(w) >= 4}
        counts = {positions[s["state"]]: s["word_range"][1] - s["word_range"][0] for s in q["spans"]}

        def score(i):
            # Prefer a screen containing the spoken control name, then a settled
            # frame covering the most words over a passing animation.
            visible = set(tokens(" ".join(row["text"] for row in lines[i])))
            until = times[i + 1] if i + 1 < len(times) else duration
            return len(content & visible), until - times[i] >= 250, counts[i]

        best = max(counts, key=score)
        sid = states[best]["id"]
        item = {k: q[k] for k in ("id", "kind", "start_ms", "text")}
        item["state"] = sid
        item["path"] = states[best]["path"]
        selected.add(sid)
        if q["kind"] in {"possible_defect", "friction", "expectation"}:
            # Inspect the settled screens on either side of a reaction. A
            # complaint can follow the problem or precede the result.
            for role, step in (("before", -1), ("after", 1)):
                i = best + step
                while 0 <= i < len(states):
                    until = times[i + 1] if i + 1 < len(times) else duration
                    if until < q["start_ms"] - 4000 or times[i] > q["end_ms"] + 2500:
                        break
                    if until - times[i] >= 500:
                        item[role] = states[i]["id"]
                        selected.add(item[role])
                        break
                    i += step
        if "visible_text_state" in q:
            item["visible_text_state"] = q["visible_text_state"]
            selected.add(q["visible_text_state"])
        if q["kind"] == "marker":
            selected.update(s["id"] for s in states if q["range_ms"][0] <= s["at_ms"] <= q["range_ms"][1])
            selected.add(states[max(0, bisect_right(times, q["range_ms"][0]) - 1)]["id"])

        # Allow for delayed text entry. Keep hints separate from the verbatim quote.
        for i in range(best, bisect_right(times, q["end_ms"] + 4000)):
            # Ignore transient OCR fragments from sliding or fading labels.
            if i + 1 < len(times) and times[i + 1] - times[i] < 750:
                continue
            hint = wording_hint(words, lines[i])
            if hint:
                item["screen_wording"] = dict(text=hint, state=states[i]["id"])
                selected.add(states[i]["id"])
                break
        remarks.append(item)

    # Give silent stretches coverage without sending every
    # keystroke. Reuse a nearby selected state when possible.
    last = -15000
    for i, state in enumerate(states):
        if state["id"] in selected:
            last = times[i]
        elif times[i] - last >= 15000:
            upcoming = states[i + 1 : bisect_right(times, times[i] + 3000)]
            if not any(s["id"] in selected for s in upcoming):
                selected.add(state["id"])
                last = times[i]
    # Long recordings need a smaller entry point. Keep every warning and
    # explicit marker. Choose one representative per 20 s for the rest.
    priority = {
        "marker": 6,
        "possible_defect": 5,
        "correction": 4,
        "friction": 3,
        "expectation": 3,
        "request": 2,
        "design": 2,
        "positive": 1,
    }
    first = {sid for event in data["events"] for sid in event["evidence"].values()}
    scores = {}
    for item in remarks:
        sid = item["state"]
        scores[sid] = max(scores.get(sid, 0), priority.get(item["kind"], 0))
        if item["kind"] == "marker":
            first.add(sid)
        if "visible_text_state" in item:
            first.add(item["visible_text_state"])
    windows = {}
    for i, s in enumerate(states):
        if s["id"] in selected:
            until = times[i + 1] if i + 1 < len(times) else duration
            windows.setdefault(times[i] // 20000, []).append(
                (scores.get(s["id"], 0), until - times[i], s["id"])
            )
    first.update(max(group)[2] for group in windows.values())
    return dict(
        first_pass=[
            s["id"] for s in states if s["id"] in first or (len(selected) <= 30 and s["id"] in selected)
        ],
        schema_version=1,
        frames=[s for s in states if s["id"] in selected],
        total_frames=len(states),
        remarks=remarks,
        events=data["events"],
    )
