from types import SimpleNamespace

from apps.dashboard.status import duration, heaters, summarize, temp_text


def dev(status, online=True):
    return SimpleNamespace(id="d1", name="P", online=online, last_seen_at=None, last_status=status)


def test_duration():
    assert duration(3725) == "1 h 2 min"
    assert duration(3600) == "1 h"
    assert duration(300) == "5 min"
    assert duration(20) == "under a minute"
    assert duration(None) == duration(-1) == duration("x") == ""


def test_temp_text():
    assert temp_text({"actual": 209.6, "target": 210}) == "210° / 210°"
    assert temp_text({"actual": 23.2, "target": 0}) == "23° · off"
    assert temp_text({"actual": 35.4}) == "35°"
    assert temp_text("junk") == "–"


def test_heater_order_and_labels():
    hs = heaters({"temps": {"temperature_sensor mcu": {"actual": 40}, "heater_bed": {"actual": 1, "target": 0},
                            "extruder1": {"actual": 1, "target": 0}, "extruder": {"actual": 1, "target": 0},
                            "heater_generic chamber_heater": {"actual": 1, "target": 0}, "fan": {"speed": 1}}})
    assert [h["label"] for h in hs] == ["Nozzle", "Nozzle 2", "Bed", "Chamber heater", "Mcu"]
    assert [h["settable"] for h in hs] == [True, True, True, True, False]


def test_summary_states():
    assert summarize(dev({"state": "paused"}))["state_label"] == "Paused"
    assert summarize(dev({"state": "paused"}))["state_tone"] == "warn"
    assert summarize(dev({"state": "printing"}, online=False))["state_label"] == "Offline"
    assert summarize(dev(None))["state_label"] == "No status yet"
    assert summarize(dev({"state": "weird"}))["state_tone"] == "muted"


def test_summary_survives_junk():
    s = summarize(dev({"state": 5, "job": {"progress": "x", "layer": "y", "filename": 7}, "temps": [],
                       "queue": {"jobs": ["a", None, {"filename": "q/a.gcode", "job_id": 3}]}}))
    assert s["progress"] == 0 and s["layer"] == "" and s["heaters"] == [] and s["filename"] == ""
    assert [j["name"] for j in s["queue_jobs"]] == ["a.gcode"]
    assert summarize(dev({"job": {"progress": 7}}))["progress"] == 100


def test_eta_only_while_printing_or_paused():
    job = {"filename": "a.gcode", "progress": 1.0, "eta_s": 0}
    assert summarize(dev({"state": "complete", "job": job}))["eta"] == ""
    assert summarize(dev({"state": "paused", "job": {**job, "eta_s": 600}}))["eta"] == "10 min"
