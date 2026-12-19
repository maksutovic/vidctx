import json
import shutil
import subprocess

import pytest

from vidctx import cli, walkthrough, walkthrough_media


def read(path):
    return json.loads(path.read_text())


def movie(tmp_path, audio=False):
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "demo.mp4"
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=white:s=240x420:r=24:d=4"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=d=4", "-map", "0:v", "-map", "1:a", "-map", "1:a"]
    # The first toast falls entirely between ticks of a 2 Hz scan.
    effect = "drawbox=x=20:y=200:w=200:h=40:color=red:t=fill:enable='between(t,1.1,1.4)+between(t,2.5,3.25)'"
    subprocess.run(cmd + ["-vf", effect, "-c:v", "mpeg4", str(path)], check=True)
    return path


def test_silent_retries_and_movable_bundle(tmp_path, monkeypatch):
    hit = dict(text="Error saving item", confidence=0.95, bounds=[0, 0, 1, 1])
    monkeypatch.setattr(walkthrough, "recognize", lambda paths: [[], [hit], [], [hit], []])
    out = tmp_path / "review"
    cli.main([str(movie(tmp_path)), "--mode", "walkthrough", "--out", str(out)])
    out = out.rename(tmp_path / "moved")
    data = read(out / "walkthrough.json")
    assert [s["at_ms"] for s in data["states"]] == [0, 1125, 1500, 2500, 3375]
    assert len(data["events"]) == 2
    summary = read(out / "highlights.json")
    assert summary["events"] == data["events"]
    assert summary["frames"] == data["states"]
    assert all(set(e["evidence"]) == {"before", "change", "after"} for e in data["events"])
    assert "No speech" in (out / "review.md").read_text()
    assert "Error saving item" not in (out / "walkthrough.json").read_text()
    for frame in read(out / "manifest.json"):
        assert (out / frame["frame"]).is_file()
        assert frame["frame"] in (out / "review.md").read_text()


def test_track_selection_silence_cache_and_ocr_failure(tmp_path, monkeypatch, capsys):
    def unavailable(*args):
        raise FileNotFoundError

    monkeypatch.setattr(walkthrough, "recognize", unavailable)
    out = tmp_path / "review"
    args = [str(movie(tmp_path, True)), "--out", str(out), "--mode", "walkthrough"]
    with pytest.raises(SystemExit):
        cli.main(args)
    assert "1 (aac, 2 ch), 2 (aac, 2 ch)" in capsys.readouterr().err
    assert not out.exists()
    cli.main(args + ["--audio-stream", "2"])
    session = read(out / "session.json")
    assert session["audio_stream"] == 2 and session["ocr"] is None
    assert read(out / "transcript.json")["words"] == []
    calls = []
    original = walkthrough_media.narration

    def record(video, session, dest):
        calls.append(session["audio_stream"])
        return original(video, session, dest)

    monkeypatch.setattr(walkthrough_media, "narration", record)
    for stream in ["2", "1"]:
        cli.main(args + ["--audio-stream", stream])
    assert calls == [1]


def test_remarks_and_persistent_warning():
    words = "I love that. We should do a design tournament. I thought that's a bug. Flag that."
    doc = dict(
        words=[dict(word=w, start=i / 5, end=(i + 1) / 5) for i, w in enumerate(words.split())], utterances=[]
    )
    states = [dict(id=str(i), at_ms=i * 1000) for i in range(4)]
    hit = dict(text="Failed", confidence=1, bounds=[])
    data = walkthrough.timeline(states, [[], [hit], [hit], []], doc, 4000)
    assert len(data["events"]) == 1
    assert data["events"][0]["evidence"] == dict(before="0", change="1", after="3")
    assert " ".join(q["text"] for q in data["remarks"]) == words
    assert [q["kind"] for q in data["remarks"]] == ["positive", "design", "unclassified", "marker"]
    assert data["remarks"][-1]["truncated"]
    assert [i for q in data["remarks"] for span in q["spans"] for i in range(*span["word_range"])] == list(
        range(len(doc["words"]))
    )


@pytest.mark.parametrize("url", [False, True])
def test_default_modes(tmp_path, monkeypatch, url):
    path = tmp_path / "demo.mp4"
    path.touch()
    source = "https://example.org/demo" if url else str(path)
    monkeypatch.setattr(cli.fetch, "download", lambda *args: (path, dict(id="demo", source=source)))
    monkeypatch.setattr(
        cli.frames, "probe", lambda video: dict(width=10, height=10, fps=1, duration=2, has_audio=False)
    )
    still = tmp_path / "f000.jpg"
    monkeypatch.setattr(cli.frames, "extract", lambda *args: [still])
    monkeypatch.setattr(cli, "choose_seconds", lambda *args: {0: ["gap"]})

    def dedupe(paths, **kwargs):
        assert kwargs == cli.MODES["lecture" if url else "screen"]
        return [0], {}, False

    monkeypatch.setattr(cli.frames, "dedupe", dedupe)
    cli.main([source, "--out", str(tmp_path)])
    assert read(tmp_path / "manifest.json") == [
        dict(
            t=0,
            mmss="0:00",
            frame=str(still),
            why=["gap"],
            utterance_start=None,
            utterance=None,
            until=2,
            said=[],
        )
    ]
    assert not (tmp_path / "walkthrough.json").exists()


def test_nonzero_origin_and_variable_frame_intervals(tmp_path):
    source = movie(tmp_path)
    path = tmp_path / "variable.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(source),
            "-vf",
            "setpts=PTS+2/TB+gte(T\\,2)*0.5/TB",
            "-fps_mode",
            "vfr",
            str(path),
        ],
        check=True,
    )
    pts, kept = walkthrough_media.scan(path, 0)
    assert pts[0] == 2000000
    assert [pts[i] - pts[0] for i in kept] == [0, 1125000, 1500000, 3000000, 3875000]


@pytest.mark.parametrize(
    ("speech", "kind"),
    [
        ("Should we change the theme?", "request"),
        ("Shouldn't I be able to search?", "expectation"),
        ("I like the contrast.", "positive"),
        ("I don't like the contrast.", "unclassified"),
        ("I thought it was not working.", "unclassified"),
        ("It's not working.", "possible_defect"),
        ("Do I have to start over?", "friction"),
    ],
)
def test_free_narration(speech, kind):
    assert walkthrough.classify(speech) == kind


def test_label_crossing_tile_boundary():
    import numpy as np

    blank = np.zeros((192, 192), dtype=np.int16)
    label = blank.copy()
    label[64:70, 44:52] = 100
    assert walkthrough_media.changed(blank, label)
    cursor = blank.copy()
    cursor[64:72, 47:49] = 100
    assert not walkthrough_media.changed(blank, cursor)


def test_matching_speech_over_line_breaks():
    states = [dict(at_ms=t, id=str(t)) for t in [0, 2000, 8000]]
    text = [{"text": "Use the"}, {"text": "blue pen."}]
    for lines, expected in [([[], text, text], "2000"), ([text, text, text], None), ([[], [], text], None)]:
        quote = dict(start_ms=100, end_ms=1500, text="Use the blue pen!")
        walkthrough.link_visible_phrases([quote], states, lines)
        assert quote.get("visible_text_state") == expected


@pytest.mark.parametrize(
    ("speech", "kind"),
    [
        ("I can't even select the row.", "possible_defect"),
        ("It doesn't save changes.", "possible_defect"),
        ("I thought it was really slow.", "unclassified"),
        ("It's not too slow.", "unclassified"),
        ("The animation is too slow.", "friction"),
        ("None of it makes sense.", "friction"),
        ("I can't wait to try it.", "unclassified"),
    ],
)
def test_reported_interaction_problems(speech, kind):
    assert walkthrough.classify(speech) == kind


def test_hesitation_preserves_design_feedback():
    words = [
        dict(word=w, start=t, end=t + 0.2)
        for w, t in zip("I don't like how this looks. Next".split(), [0, 0.2, 0.5, 0.8, 2.5, 3, 6])
    ]
    result = walkthrough.remarks(dict(words=words, utterances=[]), [dict(at_ms=0, id="a")], 7000)
    assert [q["text"] for q in result] == ["I don't like how this looks.", "Next"]
    assert result[0]["kind"] == "design"


def test_highlights_keep_speech_and_prioritize_spoken_controls():
    from vidctx import highlights

    states = [dict(id=str(i), at_ms=i * 500, path=f"frames/{i}.jpg") for i in range(20)]
    lines = [[] for _ in states]
    lines[3] = [dict(text="Export", confidence=1)]
    lines[7] = [dict(text="I hate the export button", confidence=1)]
    text = "I hate the export button. Another thought."
    doc = dict(
        words=[dict(word=w, start=i * 0.5, end=i * 0.5 + 0.4) for i, w in enumerate(text.split())],
        utterances=[],
    )
    data = walkthrough.timeline(states, lines, doc, 10000)
    summary = highlights.build(data, lines, 10000)
    assert summary["remarks"][0]["state"] == "3"
    assert " ".join(q["text"] for q in summary["remarks"]) == text
    assert {"2", "3", "4", "7"} <= {s["id"] for s in summary["frames"]}
    assert len(summary["frames"]) < len(states)
    assert len(data["states"]) == 20


def test_screen_wording_is_conservative():
    from vidctx.highlights import wording_hint

    def hint(text, *rows):
        return wording_hint(text.split(), [dict(text=r, confidence=1) for r in rows])

    assert hint("i like the filter pannel", "Filter panel") == "Filter panel"
    assert hint("on deck 12", "Scheduled on Dec 12") == "Dec 12"
    assert hint("on deck 12", "Scheduled on Dec 13") is None
    assert hint("send payment", "Send payments", "Send paymentz") is None
    assert hint("i like the filter pannel", "My filter panel is open") is None
    assert wording_hint(["filter", "pannel"], [dict(text="Filter panel", confidence=0.3)]) is None


def test_keyboard_suggestions_are_not_save_failures():
    rows = [
        dict(text=t, confidence=1, bounds=[0.1, y, 0.1, 0.02])
        for t, y in [("Can", 0.36), ("Can’t", 0.35), ("Can't save", 0.52)]
    ]
    states = [dict(id=str(i), at_ms=i * 500) for i in range(3)]
    data = walkthrough.timeline(states, [rows[:2], rows, []], dict(words=[], utterances=[]), 1500)
    assert len(data["events"]) == 1
    assert data["events"][0]["range_ms"] == [500, 1000]


def test_long_review_retains_every_word_and_warning():
    from vidctx import highlights

    states = [dict(id=str(i), at_ms=i * 1000, path=f"{i}.jpg") for i in range(120)]
    lines = [[] for s in states]
    lines[72] = [dict(text="Error", confidence=1, bounds=[])]
    words = [dict(word="detail", start=i, end=i + 1) for i in range(120)]
    data = walkthrough.timeline(states, lines, dict(words=words, utterances=[]), 120000)
    assert all(q["end_ms"] - q["start_ms"] <= 15000 for q in data["remarks"])
    assert sum(len(q["text"].split()) for q in data["remarks"]) == 120
    for w in words:
        w["word"] = "Next."
    data = walkthrough.timeline(states, lines, dict(words=words, utterances=[]), 120000)
    h = highlights.build(data, lines, 120000)
    assert len(h["remarks"]) == 120
    assert {"71", "72", "73"} <= set(h["first_pass"])
    assert len(h["first_pass"]) <= 9


def test_withdrawal_and_partial_typing():
    from vidctx.highlights import wording_hint

    assert walkthrough.classify("Please ignore that.") == "correction"
    assert wording_hint(["show", "profile"], [dict(text="Show profil", confidence=1)]) is None
