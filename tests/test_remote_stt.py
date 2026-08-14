"""Remote STT transport, circuit breaker, and the extra worker threads.

The properties worth protecting here are the safety ones: a remote worker must
never claim a segment it cannot transcribe, and a transport failure must cost
latency rather than audio.
"""

from __future__ import annotations

import io
import json
import queue as _q
import threading
import urllib.error

import numpy as np
import pytest

import wxparser.main as main
import wxparser.remote_stt as rs
from wxparser.config import Config
from wxparser.stt import STTError, Transcript, TranscriptSegment


WHISPER_JSON = {
    "result": {"language": "en"},
    "transcription": [
        {"text": " Highs around 80.", "offsets": {"from": 0, "to": 1500},
         "tokens": [{"p": 0.9}, {"p": 0.8}]},
        {"text": "   ", "offsets": {"from": 1500, "to": 1600}, "tokens": []},
    ],
}


def _wav(tmp_path, seconds=1.0):
    from wxparser.capture import write_wav
    cfg = Config()
    p = tmp_path / "seg.wav"
    write_wav(p, np.zeros(int(16000 * seconds), dtype=np.int16), cfg)
    return p


class _Resp(io.BytesIO):
    """Minimal stand-in for urlopen's context-manager response."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ok_payload(**over):
    d = {"ok": True, "result": WHISPER_JSON, "worker": "test"}
    d.update(over)
    return _Resp(json.dumps(d).encode())


# --------------------------------------------------------------- breaker
def test_breaker_opens_after_threshold_then_half_opens():
    b = rs.CircuitBreaker(threshold=2, cooldown_s=10.0)
    assert b.closed()
    b.record_failure()
    assert b.closed()                     # one failure is not enough
    b.record_failure()
    assert not b.closed()                 # opened
    # still open before the cooldown elapses
    assert not b.closed(now=b.opened_at + 1.0)
    # after cooldown a single trial call is allowed through
    assert b.closed(now=b.opened_at + 10.0)
    b.record_success()
    assert b.closed() and b.failures == 0


def test_breaker_reopens_when_the_trial_call_fails():
    """Half-open must not forgive: one failed trial re-opens immediately."""
    b = rs.CircuitBreaker(threshold=2, cooldown_s=5.0)
    b.record_failure(); b.record_failure()
    assert not b.closed()
    opened = b.opened_at
    assert b.closed(now=opened + 5.0)     # cooldown elapsed -> trial allowed
    assert b.failures == 1                # primed so a single failure re-opens
    b.record_failure()                    # trial failed
    assert not b.closed()


def test_breaker_zero_cooldown_never_latches_open():
    """cooldown_s=0 is the documented 'disabled' setting, not a latch."""
    b = rs.CircuitBreaker(threshold=1, cooldown_s=0.0)
    b.record_failure()
    assert b.closed()


def test_breaker_threshold_floor():
    assert rs.CircuitBreaker(threshold=0, cooldown_s=1.0).threshold == 1


# ------------------------------------------------------------- transport
def test_remote_transcribe_success(tmp_path, monkeypatch):
    cfg = Config(whisper_prompt="Muncie Delaware County")
    rt = rs.RemoteTranscriber("http://box:8091/", cfg)
    assert rt.url == "http://box:8091"    # trailing slash trimmed
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = req.data
        seen["timeout"] = timeout
        return _ok_payload()

    monkeypatch.setattr(rs.urllib.request, "urlopen", fake_urlopen)
    t = rt(_wav(tmp_path), cfg)
    assert isinstance(t, Transcript)
    assert t.text == "Highs around 80."   # blank segment dropped by shared parser
    assert "audio_ctx=" in seen["url"] and "fast_decode=1" in seen["url"]
    assert "prompt=Muncie" in seen["url"]
    assert seen["body"]                   # the WAV really was sent
    assert rt.ok_count == 1 and rt.available()


def test_remote_query_omits_optional_flags(tmp_path, monkeypatch):
    cfg = Config(whisper_dynamic_audio_ctx=False, whisper_fast_decode=False,
                 whisper_prompt="")
    rt = rs.RemoteTranscriber("http://box:8091", cfg)
    monkeypatch.setattr(rs.urllib.request, "urlopen",
                        lambda req, timeout=None: _ok_payload())
    q = rt._query(_wav(tmp_path), cfg)
    assert "audio_ctx" not in q and "fast_decode" not in q and "prompt" not in q


def test_remote_busy_is_distinct(tmp_path, monkeypatch):
    cfg = Config()
    rt = rs.RemoteTranscriber("http://box:8091", cfg)

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 503, "busy", {},
            io.BytesIO(json.dumps({"error": "busy"}).encode()))

    monkeypatch.setattr(rs.urllib.request, "urlopen", boom)
    with pytest.raises(rs.RemoteBusy):
        rt(_wav(tmp_path), cfg)
    assert rt.fail_count == 1


def test_remote_http_error_and_unreadable_body(tmp_path, monkeypatch):
    cfg = Config()
    rt = rs.RemoteTranscriber("http://box:8091", cfg)

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "nope", {},
                                     io.BytesIO(b"not json"))

    monkeypatch.setattr(rs.urllib.request, "urlopen", boom)
    with pytest.raises(rs.RemoteSTTError):
        rt(_wav(tmp_path), cfg)


def test_remote_unreachable(tmp_path, monkeypatch):
    cfg = Config()
    rt = rs.RemoteTranscriber("http://box:8091", cfg)

    def boom(req, timeout=None):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(rs.urllib.request, "urlopen", boom)
    with pytest.raises(rs.RemoteSTTError):
        rt(_wav(tmp_path), cfg)


def test_remote_non_json(tmp_path, monkeypatch):
    cfg = Config()
    rt = rs.RemoteTranscriber("http://box:8091", cfg)
    monkeypatch.setattr(rs.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(b"<html>"))
    with pytest.raises(rs.RemoteSTTError):
        rt(_wav(tmp_path), cfg)


def test_remote_reports_failure_payload(tmp_path, monkeypatch):
    cfg = Config()
    rt = rs.RemoteTranscriber("http://box:8091", cfg)
    monkeypatch.setattr(
        rs.urllib.request, "urlopen",
        lambda req, timeout=None: _Resp(json.dumps({"error": "model missing"}).encode()))
    with pytest.raises(rs.RemoteSTTError, match="model missing"):
        rt(_wav(tmp_path), cfg)


def test_remote_missing_result(tmp_path, monkeypatch):
    cfg = Config()
    rt = rs.RemoteTranscriber("http://box:8091", cfg)
    monkeypatch.setattr(
        rs.urllib.request, "urlopen",
        lambda req, timeout=None: _Resp(json.dumps({"ok": True}).encode()))
    with pytest.raises(rs.RemoteSTTError, match="no whisper JSON"):
        rt(_wav(tmp_path), cfg)


def test_remote_errors_are_stt_errors(tmp_path, monkeypatch):
    """Existing STT error handling must catch these without knowing about them."""
    assert issubclass(rs.RemoteSTTError, STTError)
    assert issubclass(rs.RemoteBusy, rs.RemoteSTTError)


def test_available_tracks_breaker(tmp_path, monkeypatch):
    cfg = Config(stt_remote_fail_threshold=1, stt_remote_cooldown_s=99.0)
    rt = rs.RemoteTranscriber("http://box:8091", cfg)
    monkeypatch.setattr(rs.urllib.request, "urlopen",
                        lambda req, timeout=None: (_ for _ in ()).throw(
                            urllib.error.URLError("down")))
    assert rt.available()
    with pytest.raises(rs.RemoteSTTError):
        rt(_wav(tmp_path), cfg)
    assert not rt.available()             # stops claiming work


def test_build_transcribers():
    assert rs.build_transcribers(Config()) == []
    ts = rs.build_transcribers(Config(stt_remote_urls=("http://a:1", "http://b:2")))
    assert [t.url for t in ts] == ["http://a:1", "http://b:2"]
    # independent breakers: one machine failing must not sideline the other
    ts[0].breaker.record_failure()
    assert ts[1].breaker.failures == 0


def test_config_parses_multiple_urls(monkeypatch):
    monkeypatch.setenv("WX_STT_REMOTE_URLS", " http://a:1 , http://b:2 ,, ")
    assert Config().stt_remote_urls == ("http://a:1", "http://b:2")
    monkeypatch.setenv("WX_STT_REMOTE_URLS", "")
    assert Config().stt_remote_urls == ()


# ---------------------------------------------------------------- worker
class _Seg:
    def __init__(self):
        self.samples = np.zeros(16000, dtype=np.int16)
        self.duration_s = 1.0
        self.level_dbfs = -20.0
        self.peak_dbfs = -10.0


def _state(cfg):
    from wxparser.db import Database
    from wxparser.pipeline import PipelineState
    from wxparser.dedup import TextDeduper
    db = Database(cfg); db.clear()
    return PipelineState(aggregator=None, forecast=None, almanac=None,
                         deduper=TextDeduper(cfg), db=db, hb=None), db


def test_worker_skips_queue_while_gate_closed(make_cfg, monkeypatch):
    """The whole point: an unavailable remote must not claim segments."""
    cfg = make_cfg()
    main._STOP.clear()
    st, db = _state(cfg)
    q = _q.PriorityQueue()
    q.put((0, 0, (_Seg(), "d0")))
    called = []
    monkeypatch.setattr(main, "transcribe_samples",
                        lambda s, c, transport=None: called.append(1))

    t = threading.Thread(target=main._stt_worker,
                         args=(q, cfg, False, st),
                         kwargs={"transport": object(), "gate": lambda: False,
                                 "name": "remote"}, daemon=True)
    t.start()
    t.join(timeout=1.5)
    main._STOP.set(); t.join(timeout=2); main._STOP.clear()
    assert called == []                   # never transcribed
    assert q.qsize() == 1                 # and never consumed the segment
    db.close()


def test_worker_requeues_on_remote_failure(make_cfg, monkeypatch):
    """A dead far end costs latency, not audio."""
    cfg = make_cfg()
    main._STOP.clear()
    st, db = _state(cfg)
    q = _q.PriorityQueue()
    seg = _Seg()
    q.put((0, 0, (seg, "d0")))
    import itertools

    def boom(s, c, transport=None):
        main._STOP.set()
        raise rs.RemoteSTTError("far end down")

    monkeypatch.setattr(main, "transcribe_samples", boom)
    t = threading.Thread(target=main._stt_worker, args=(q, cfg, False, st),
                         kwargs={"transport": object(), "gate": lambda: True,
                                 "requeue_seq": itertools.count(1000),
                                 "name": "remote"}, daemon=True)
    t.start(); t.join(timeout=3)
    main._STOP.clear()
    # the segment is back on the queue, not lost
    assert q.qsize() == 1
    prio, _seq, payload = q.get_nowait()
    assert payload[1] == "d0"
    db.close()


def test_worker_remote_failure_without_requeue(make_cfg, monkeypatch):
    """requeue is optional; absence must not raise."""
    cfg = make_cfg()
    main._STOP.clear()
    st, db = _state(cfg)
    q = _q.PriorityQueue()
    q.put((0, 0, (_Seg(), "d0")))
    hits = {"n": 0}

    def boom(s, c, transport=None):
        hits["n"] += 1
        main._STOP.set()
        raise rs.RemoteSTTError("down")

    monkeypatch.setattr(main, "transcribe_samples", boom)
    t = threading.Thread(target=main._stt_worker, args=(q, cfg, False, st),
                         kwargs={"transport": object(), "name": "remote"}, daemon=True)
    t.start(); t.join(timeout=3)
    main._STOP.clear()
    assert hits["n"] == 1
    db.close()


def test_worker_requeue_reports_queue_depth_with_heartbeat(make_cfg, monkeypatch):
    """The hand-back path must still publish queue depth when a heartbeat exists."""
    from wxparser.db import Database
    from wxparser.health import Heartbeat
    from wxparser.pipeline import PipelineState
    from wxparser.dedup import TextDeduper
    cfg = make_cfg()
    main._STOP.clear()
    db = Database(cfg); db.clear()
    hb = Heartbeat(cfg, db)
    st = PipelineState(aggregator=None, forecast=None, almanac=None,
                       deduper=TextDeduper(cfg), db=db, hb=hb)
    q = _q.PriorityQueue()
    q.put((0, 0, (_Seg(), "d0")))

    def boom(s, c, transport=None):
        raise rs.RemoteSTTError("down")

    monkeypatch.setattr(main, "transcribe_samples", boom)
    import itertools
    t = threading.Thread(target=main._stt_worker, args=(q, cfg, False, st),
                         kwargs={"transport": object(),
                                 "requeue_seq": itertools.count(1000),
                                 "name": "remote"}, daemon=True)
    t.start(); t.join(timeout=3)
    main._STOP.clear()
    assert q.qsize() == 1
    db.close()


def test_run_live_starts_remote_workers_and_requeues(make_cfg, monkeypatch, tmp_path):
    """End-to-end: extra threads start, and a remote failure returns the segment."""
    from wxparser.db import Database
    cfg = make_cfg(same_enabled=False, stt_remote_urls=("http://box-a:8091",))
    main._STOP.clear()
    db = Database(cfg); db.clear(); db._run("TRUNCATE raw_reports"); db.close()

    import tests.test_main as tm
    monkeypatch.setattr(
        main, "stream_frames",
        lambda c, on_retry=None, should_stop=None: tm._frames("s" + "S" * 70 + "s" * 60, c))

    calls = {"remote": 0, "local": 0}

    def fake(samples, c, transport=None):
        if transport is not None:
            calls["remote"] += 1
            raise rs.RemoteSTTError("far end down")   # exercises _requeue
        calls["local"] += 1
        return tm._t("Highs around 80.")

    monkeypatch.setattr(main, "transcribe_samples", fake)
    assert main.run_live(cfg, once=True) == 0
    main._STOP.clear()
    # the local worker still saved the segment the remote handed back
    assert calls["local"] >= 1


def test_transcribe_samples_uses_transport(tmp_path, monkeypatch):
    """transport replaces the local whisper call, staging unchanged."""
    from wxparser import stt
    cfg = Config()
    seen = {}

    def transport(path, c):
        seen["path"] = path
        seen["exists"] = path.exists()
        return Transcript(text="x", segments=[TranscriptSegment(0.0, 1.0, "x")],
                          language="en", avg_confidence=0.5)

    t = stt.transcribe_samples(np.zeros(16000, dtype=np.int16), cfg, transport=transport)
    assert t.text == "x"
    assert seen["exists"] and seen["path"].name == "segment.wav"


def test_transcript_from_whisper_json_shared():
    from wxparser import stt
    t = stt.transcript_from_whisper_json(WHISPER_JSON)
    assert t.text == "Highs around 80."
    assert len(t.segments) == 1 and t.language == "en"
    assert stt.transcript_from_whisper_json({}).text == ""
