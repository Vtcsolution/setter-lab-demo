"""The lab without any real provider: the page data, the client's details, the calendar tools and what each provider is sent."""

import json

import pytest
from fastapi.testclient import TestClient

from app import lab_prompt, lab_providers, lab_store


@pytest.fixture(autouse=True)
def fresh_store(tmp_path, monkeypatch):
    monkeypatch.setattr(lab_store, "STATE", tmp_path / "lab.json")
    for k in ("RETELL_API_KEY", "ULTRAVOX_API_KEY", "OPENAI_API_KEY", "ELEVENLABS_API_KEY", "VAPI_PUBLIC_KEY", "DEEPGRAM_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app)


def test_page_and_state(client):
    assert client.get("/lab").status_code == 200
    s = client.get("/lab/api/state").json()
    assert len(s["providers"]) == 1 and s["providers"][0]["name"] == "Nate's AI Setter" and all(not p["ready"] for p in s["providers"])
    assert s["persona"] == "Nate" and s["opening"] == "Hey man, how's your day going?"
    assert "calendly_token" not in s["details"] and s["details"]["calendly_connected"] is False


def test_details_go_into_the_words_and_the_token_never_comes_back(client):
    r = client.post("/lab/api/details", json={"agent_name": "Mike", "lead_company": "Oak Homes", "lead_state": "Ohio", "calendly_token": "secret-token-123"})
    assert r.status_code == 200 and r.json()["calendly_connected"] is True
    assert "secret-token-123" not in json.dumps(client.get("/lab/api/state").json())
    assert "secret-token-123" not in json.dumps(client.get("/lab/api/details").json())
    words = lab_prompt.prompt()
    assert "You are Mike" in words and "Oak Homes" in words and "[Setter Name]" not in words and "[State]" not in words
    assert "Oak Homes" in lab_prompt.prompt() and "Ohio" in lab_prompt.prompt()
    client.post("/lab/api/details", json={"calendly_token": ""})
    assert client.get("/lab/api/state").json()["details"]["calendly_connected"] is False


def test_script_can_be_changed_and_put_back(client):
    client.post("/lab/api/details", json={"script": "Say hello and book."})
    assert "Say hello and book." in lab_prompt.prompt()
    client.post("/lab/api/details", json={"reset_script": True})
    assert "Objection Handling" in lab_prompt.prompt()


def test_sample_calendar_books_through_each_provider_shape(client):
    k = lab_store.tool_secret()
    assert client.post("/lab/tool/check_availability", json={"timezone": "Eastern"}).status_code == 403
    # Retell shape
    r = client.post(f"/lab/tool/{k}/check_availability", json={"call": {}, "name": "check_availability", "args": {"timezone": "Eastern"}}).json()
    assert "Open times in America/New_York" in r["result"]
    start = r["result"].split("start_time ")[1].split()[0]
    # Vapi shape
    body = {"message": {"type": "tool-calls", "toolCallList": [{"id": "tc1", "function": {"name": "book_appointment",
            "arguments": {"start_time": start, "name": "Dan Smith", "email": "dan@example.com", "timezone": "Eastern"}}}]}}
    r = client.post(f"/lab/tool/book_appointment?k={k}", json=body).json()
    assert r["results"][0]["toolCallId"] == "tc1" and "Booked on the sample calendar" in r["results"][0]["result"]
    # the same time again (ElevenLabs / Ultravox / Deepgram shape: the arguments are the body)
    r = client.post(f"/lab/tool/book_appointment?k={k}", json={"start_time": start, "name": "X", "email": "x@example.com", "timezone": "Eastern"}).json()
    assert "just taken" in r["result"]
    assert client.get("/lab/api/state").json()["bookings"][0]["email"] == "dan@example.com"


def test_bad_email_is_not_booked(client):
    r = client.post("/lab/api/tool/book_appointment", json={"arguments": {"start_time": "2030-01-07T15:00:00Z", "name": "A", "email": "nope", "timezone": "Central"}}).json()
    assert "email does not look right" in r["result"]


def test_every_provider_gets_the_calendar_tools_and_a_mans_voice(monkeypatch):
    sent = []

    def fake_send(method, url, headers, body=None, params=None):  # noqa: ANN001
        sent.append((url, body))
        if url.endswith("/list-voices"):
            return [{"voice_id": "f1", "gender": "female", "provider": "elevenlabs"}, {"voice_id": "m1", "gender": "male", "provider": "elevenlabs", "accent": "American"}]
        if "create-retell-llm" in url:
            return {"llm_id": "L1"}
        if "create-agent" in url:
            return {"agent_id": "A1"}
        if "create-web-call" in url:
            return {"call_id": "C1", "access_token": "T"}
        if "agents/create" in url:
            return {"agent_id": "E1"}
        if "conversation/token" in url:
            return {"token": "tok"}
        if "ultravox.ai/api/voices" in url:
            return {"results": []}
        if "ultravox.ai/api/calls" in url:
            return {"joinUrl": "wss://x"}
        if "client_secrets" in url:
            return {"value": "ek_1"}
        return {}

    monkeypatch.setattr(lab_providers, "_send", fake_send)
    for pid in ("retell", "elevenlabs", "ultravox", "openai", "vapi"):
        lab_providers.start(pid, 600)
    blob = json.dumps(sent)
    assert blob.count("book_appointment") >= 4 and f"/lab/tool/{lab_store.tool_secret()}/book_appointment" in blob and "?k=" not in blob
    retell_agent = next(b for u, b in sent if "create-agent" in u)
    assert retell_agent["voice_id"] == "m1"
    vapi = lab_providers.vapi("en", 600)
    assert vapi["assistant"]["voice"]["voiceId"] == "iP95p4xoKVk53GoZ742B" and vapi["assistant"]["model"]["tools"][0]["server"]["url"].startswith("https://")
    settings, _ = lab_providers.deepgram_settings("en")
    assert settings["agent"]["think"]["functions"][1]["name"] == "book_appointment" and settings["agent"]["speak"]["provider"]["model"] == "aura-2-arcas-en"
    oa = next(b for u, b in sent if "client_secrets" in u)
    assert oa["session"]["audio"]["output"]["voice"] == "cedar" and len(oa["session"]["tools"]) == 2


def test_gemini_setup_has_the_setter_the_tools_and_a_mans_voice(monkeypatch):
    from app import lab_providers
    monkeypatch.setattr(lab_providers, "gemini_model", lambda: "gemini-test-native-audio")
    s = lab_providers.gemini_setup()["setup"]
    assert s["model"] == "models/gemini-test-native-audio" and s["generationConfig"]["responseModalities"] == ["AUDIO"]
    fns = s["tools"][0]["functionDeclarations"]
    assert [f["name"] for f in fns] == ["check_availability", "book_appointment"] and fns[0]["parameters"]["type"] == "OBJECT"
    assert "enableAffectiveDialog" not in lab_providers.gemini_setup(rich=False)["setup"]


def test_retell_picks_a_man_not_a_name_that_starts_the_same(monkeypatch):
    from app import lab_providers
    voices = [{"voice_id": "11labs-Christina", "voice_name": "Christina", "gender": "female", "provider": "elevenlabs", "accent": "American"},
              {"voice_id": "11labs-Brian", "voice_name": "Brian", "gender": "male", "provider": "elevenlabs", "accent": "American"},
              {"voice_id": "openai-Max", "voice_name": "Max", "gender": "male", "provider": "openai", "accent": "American"}]
    monkeypatch.setattr(lab_providers, "_retell", lambda *a, **k: voices)
    assert lab_providers._retell_voice()["voice_id"] == "11labs-Brian"
