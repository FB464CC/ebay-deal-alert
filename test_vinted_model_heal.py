from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
import requests

import ebay_deal_alert as engine
import vinted_fast as fast


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    fast._DEAD_MODELS.clear()
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    yield
    fast._DEAD_MODELS.clear()


def _lane(tmp_path):
    lane = fast.VintedFastLane(
        searches=[],
        state_path=tmp_path / "state.json",
        seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "missing-main.db",
        run_seconds=1,
    )
    lane._ntfy = mock.Mock()
    lane._note = mock.Mock()
    return lane


def _models_response(*ids, expiring=None):
    data = [{"id": i, "expiration_date": None} for i in ids]
    if expiring:
        for model_id, when in expiring.items():
            data.append({"id": model_id, "expiration_date": when})
    response = mock.Mock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.return_value = {"data": data}
    return response


def _all_slot_heads():
    return {fast._model_chain(s)[0] for s in fast.VINTED_MODEL_CHAIN_TAILS}


def _all_listed():
    return [m for s in fast.VINTED_MODEL_CHAIN_TAILS for m in fast._model_chain(s)]


def _http_error(status, text=""):
    response = mock.Mock(status_code=status, text=text)
    err = requests.exceptions.HTTPError(f"{status}")
    err.response = response
    bad = mock.Mock(status_code=status, text=text)
    bad.raise_for_status.side_effect = err
    return bad


def _ok(payload='{"looks_good": true}'):
    response = mock.Mock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "choices": [{"message": {"content": payload}}],
        "usage": {"cost": 0.001},
    }
    return response


def test_startup_swaps_missing_model_and_notifies_once(tmp_path):
    lane = _lane(tmp_path)
    strong_chain = fast._model_chain("strong")
    listed = [m for m in _all_listed() if m != strong_chain[0]]
    with mock.patch.object(fast.requests, "get", return_value=_models_response(*listed)) as get:
        lane._heal_models()
    assert get.call_args.kwargs["timeout"] == 10
    assert fast._live_models("strong")[0] == strong_chain[1]
    assert fast._live_models("photo")[0] == fast._model_chain("photo")[0]
    lane._note.assert_called_once()
    args = lane._note.call_args.args
    assert args[2] == 4 and args[3] == "warning"
    assert f"OpenRouter retired {strong_chain[0]}; strong now uses {strong_chain[1]}. Update config." in args[1]


def test_expiring_soon_counts_as_missing(tmp_path):
    lane = _lane(tmp_path)
    head = fast._model_chain("photo")[0]
    soon = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    later = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    listed = [m for m in _all_listed() if m != head]
    response = _models_response(*listed, expiring={head: soon})
    with mock.patch.object(fast.requests, "get", return_value=response):
        lane._heal_models()
    assert fast._live_models("photo")[0] == fast._model_chain("photo")[1]
    fast._DEAD_MODELS.clear()
    lane = _lane(tmp_path)
    response = _models_response(*listed, expiring={head: later})
    with mock.patch.object(fast.requests, "get", return_value=response):
        lane._heal_models()
    assert fast._live_models("photo")[0] == head


def test_models_endpoint_failure_keeps_config(tmp_path):
    lane = _lane(tmp_path)
    with mock.patch.object(fast.requests, "get", side_effect=requests.exceptions.ConnectionError("x")):
        lane._heal_models()
    assert not fast._DEAD_MODELS
    lane._ntfy.assert_not_called()
    assert {fast._live_models(s)[0] for s in fast.VINTED_MODEL_CHAIN_TAILS} == _all_slot_heads()


def test_no_swap_when_everything_listed(tmp_path):
    lane = _lane(tmp_path)
    with mock.patch.object(fast.requests, "get", return_value=_models_response(*_all_listed())):
        lane._heal_models()
    assert not fast._DEAD_MODELS
    lane._ntfy.assert_not_called()


def test_runtime_404_switches_and_retries_once_without_ntfy_repeat(tmp_path):
    lane = _lane(tmp_path)
    chain = fast._model_chain("strong")
    with mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True) as reserve, \
            mock.patch.object(engine, "_settle_paid_ai_spend") as settle, \
            mock.patch.object(fast.requests, "post", side_effect=[_http_error(404, 'model does not exist'), _ok()]) as post:
        result = lane._openrouter_strong_look("p", [(b"j", "image/jpeg")], None)
    assert result == {"looks_good": True}
    assert [c.kwargs["json"]["model"] for c in post.call_args_list] == chain[:2]
    assert reserve.call_count == 2  # one reservation per actual request
    # the dead call's reservation is released (settled to 0)
    assert settle.call_args_list[0].args == (engine.AI_PAID_VISION_RESERVATION_USD, 0.0)
    lane._note.assert_called_once()
    # next call goes straight to the live model; no second ntfy
    with mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True), \
            mock.patch.object(engine, "_settle_paid_ai_spend"), \
            mock.patch.object(fast.requests, "post", return_value=_ok()) as post:
        lane._openrouter_strong_look("p", [(b"j", "image/jpeg")], None)
    assert post.call_args.kwargs["json"]["model"] == chain[1]
    lane._note.assert_called_once()


def test_runtime_400_invalid_model_retires_but_other_400_does_not(tmp_path):
    lane = _lane(tmp_path)
    chain = fast._model_chain("strong")
    with mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True), \
            mock.patch.object(fast.requests, "post", return_value=_http_error(400, "bad image data")) as post:
        assert lane._openrouter_strong_look("p", [(b"j", "image/jpeg")], None) is None
    assert post.call_count == 1 and not fast._DEAD_MODELS
    with mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True), \
            mock.patch.object(engine, "_settle_paid_ai_spend"), \
            mock.patch.object(
                fast.requests, "post",
                side_effect=[_http_error(400, '{"error":"google/x is not a valid model ID"}'), _ok()],
            ):
        assert lane._openrouter_strong_look("p", [(b"j", "image/jpeg")], None) == {"looks_good": True}
    assert chain[0] in fast._DEAD_MODELS


def test_expiring_wording_and_notify_persists_across_runs(tmp_path):
    lane = _lane(tmp_path)
    head = fast._model_chain("photo")[0]
    soon = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    listed = [m for m in _all_listed() if m != head]
    with mock.patch.object(fast.requests, "get", return_value=_models_response(*listed, expiring={head: soon})):
        lane._heal_models()
    msg = lane._note.call_args.args[1]
    assert f"{head} expires {soon}; photo switched to " in msg and "retired" not in msg
    # a fresh lane (next run) reading the same state file stays quiet
    fast._DEAD_MODELS.clear()
    lane2 = _lane(tmp_path)
    with mock.patch.object(fast.requests, "get", return_value=_models_response(*listed)):
        lane2._heal_models()
    lane2._note.assert_not_called()


def test_no_endpoints_support_404_never_retires(tmp_path):
    lane = _lane(tmp_path)
    body = "No endpoints found that support image input"
    with mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True),             mock.patch.object(fast.requests, "get") as get,             mock.patch.object(fast.requests, "post", return_value=_http_error(404, body)) as post:
        assert lane._openrouter_strong_look("p", [(b"j", "image/jpeg")], None) is None
    assert post.call_count == 1 and not fast._DEAD_MODELS
    get.assert_not_called()
    lane._ntfy.assert_not_called()


def test_ambiguous_404_confirmed_by_models_list(tmp_path):
    chain = fast._model_chain("strong")
    for listed_ids, dead in (([chain[0], chain[1]], False), ([chain[1]], True)):
        fast._DEAD_MODELS.clear()
        lane = _lane(tmp_path)
        with mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True),                 mock.patch.object(engine, "_settle_paid_ai_spend"),                 mock.patch.object(fast.requests, "get", return_value=_models_response(*listed_ids)),                 mock.patch.object(fast.requests, "post", side_effect=[_http_error(404, "No endpoints found for x"), _ok()]):
            lane._openrouter_strong_look("p", [(b"j", "image/jpeg")], None)
        assert (chain[0] in fast._DEAD_MODELS) is dead


def test_prescreen_chain_keeps_flash_lite_second():
    chain = fast._model_chain("prescreen")
    assert chain[1] == "google/gemini-2.5-flash-lite" and len(chain) == len(set(chain))


def test_strong_look_defaults_follow_the_model_bench():
    # 12-01 bench: 3.5-flash-lite p50 1.4 s vs 3.8-flash 8.2 s (p90 over the 10 s limit).
    import vinted_fast as vf
    assert vf.VINTED_MODEL_CHAIN_TAILS["strong"] == ("google/gemini-3.7-flash", "google/gemini-3.8-flash")
    assert vf.VINTED_MODEL_CHAIN_TAILS["photo"][0] == "google/gemini-3.5-flash-lite"
