"""The six voice AI providers of the lab. Each gets the same setter (lab_prompt.py), a man's voice, and the two calendar tools.

For every call the server makes a short-lived session with its secret key and hands the browser only that session.
The calendar tools are called by the provider on our server (/lab/tool/...), except OpenAI, whose tool calls the page passes on.
Written from each provider's public documentation; the Finance Car lab uses the same calls.
"""

import hashlib
import json
import re
import os
import threading

import httpx
import logging

from . import lab_prompt, lab_store
from .config import public_url

TIMEOUT = 30
LANGS = ("en",)
_lock = threading.RLock()
log = logging.getLogger("setter.lab")
retell_calls: set[str] = set()


class ProviderError(RuntimeError):
    pass


ALL_PROVIDERS = [
    {"id": "retell", "name": "Retell AI", "stack": "Retell voice engine, OpenAI mini model, a man's ElevenLabs voice", "keys": ["RETELL_API_KEY"]},
    {"id": "elevenlabs", "name": "ElevenLabs Agents", "stack": "ElevenLabs Conversational AI with a man's ElevenLabs voice", "keys": ["ELEVENLABS_API_KEY"]},
    {"id": "openai", "name": "OpenAI Realtime", "stack": "OpenAI realtime model, speech in and speech out, voice Cedar", "keys": ["OPENAI_API_KEY"]},
    {"id": "ultravox", "name": "Ultravox", "stack": "Ultravox speech-to-speech model with a built-in man's voice", "keys": ["ULTRAVOX_API_KEY"]},
    {"id": "vapi", "name": "Nate's AI Setter", "stack": "Nate's own voice, his script and his way of talking (runs on Vapi)", "keys": ["VAPI_PUBLIC_KEY"]},
    {"id": "deepgram", "name": "Deepgram Voice Agent", "stack": "Deepgram Nova speech-to-text, OpenAI mini model, a man's ElevenLabs voice (Aura as backup)", "keys": ["DEEPGRAM_API_KEY"]},
    {"id": "gemini", "name": "Google Gemini Live", "stack": "Gemini native-audio model, speech in and speech out, a man's voice", "keys": ["GEMINI_API_KEY"]},
]
# lab_config.json "enabled_providers" picks which cards the page shows (the client's choice); the rest stay in the code
_on = lab_store.config().get("enabled_providers") or [p["id"] for p in ALL_PROVIDERS]
PROVIDERS = [p for p in ALL_PROVIDERS if p["id"] in _on]
IDS = {p["id"] for p in PROVIDERS}


def key(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def missing(provider: str) -> list[str]:
    return [k for p in ALL_PROVIDERS if p["id"] == provider for k in p["keys"] if not key(k)]


def tool_url(name: str) -> str:
    # the secret is part of the path: Ultravox refuses an address with a query string
    return f"{public_url()}/lab/tool/{lab_store.tool_secret()}/{name}"


def _send(method: str, url: str, headers: dict, body: dict | None = None, params: dict | None = None) -> dict | list:
    try:
        r = httpx.request(method, url, headers=headers, json=body, params=params, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise ProviderError(f"The provider could not be reached ({type(e).__name__}).") from None
    if r.status_code >= 400:
        hint = " Check that the key in .env is right." if r.status_code in (401, 403) else ""
        raise ProviderError(f"The provider answered {r.status_code}: {r.text[:200]}.{hint}")
    try:
        return r.json() if r.content else {}
    except ValueError:
        raise ProviderError("The provider sent an answer that could not be read.") from None


def _fingerprint(*parts) -> str:  # noqa: ANN002
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


CHRIS = "iP95p4xoKVk53GoZ742B"   # ElevenLabs' own casual American man: the fallback


def clone_voice() -> str:
    """The client's own cloned voice in the ElevenLabs account, found by its name (lab_config.json clone_voice_name, e.g. "Nate")."""
    name = str(lab_store.config().get("clone_voice_name") or "").strip()
    if not name or not key("ELEVENLABS_API_KEY"):
        return ""
    made = lab_store.agent("clone_voice")
    if made.get("name") == name and made.get("voice_id"):
        return made["voice_id"]
    try:
        mine = _eleven_raw("GET", "/v1/voices")
    except ProviderError as e:
        log.warning("lab: could not list ElevenLabs voices (%s)", e)
        return ""
    found = next((v["voice_id"] for v in (mine.get("voices") or []) if str(v.get("name", "")).strip().lower() == name.lower()), "")
    if found:
        lab_store.set_agent("clone_voice", {"name": name, "voice_id": found})
    return found


def eleven_voice() -> str:
    """The man's voice for ElevenLabs and Deepgram. "auto" in lab_config.json: the most used conversational American man
    from ElevenLabs' voice library (recorded from real people, far more human than the stock voices), added to the account once."""
    if clone_voice():
        return clone_voice()
    wanted = str(lab_store.config().get("elevenlabs_voice_id") or "auto")
    if wanted != "auto":
        return wanted
    picked = lab_store.agent("eleven_voice").get("voice_id")
    if picked:
        return picked
    with _lock:
        picked = lab_store.agent("eleven_voice").get("voice_id")
        if picked:
            return picked
        voice = CHRIS
        try:
            mine = _eleven_raw("GET", "/v1/voices")
            old = next((v for v in (mine.get("voices") or []) if str(v.get("name", "")).startswith("Setter - ")), None)
            if old:
                voice = old["voice_id"]
            else:
                found = _eleven_raw("GET", "/v1/shared-voices", params={"page_size": 30, "gender": "male", "accent": "american",
                                                                         "language": "en", "use_cases": "conversational", "sort": "cloned_by_count"})
                rows = [v for v in (found.get("voices") or []) if v.get("voice_id") and v.get("public_owner_id")]
                if rows:
                    top = rows[0]
                    made = _eleven_raw("POST", f"/v1/voices/add/{top['public_owner_id']}/{top['voice_id']}",
                                       body={"new_name": f"Setter - {top.get('name', 'voice')}"[:60]})
                    voice = made.get("voice_id") or CHRIS
        except ProviderError as e:
            log.warning("lab: library voice not added, using Chris (%s)", e)
        lab_store.set_agent("eleven_voice", {"voice_id": voice})
        return voice


def vapi_voice() -> str:
    """Vapi speaks through its own ElevenLabs account, which may not hold library voices: a stock voice unless lab_config.json names one."""
    wanted = str(lab_store.config().get("vapi_voice_id") or "")
    if wanted:
        return wanted
    if clone_voice() and vapi_uses_our_elevenlabs():
        return clone_voice()
    return CHRIS


def vapi_uses_our_elevenlabs() -> bool:
    """Vapi can speak with voices from our own ElevenLabs account (the client's clone) once it holds our ElevenLabs key as a credential."""
    if lab_store.agent("vapi_11labs").get("ok"):
        return True
    private, eleven = key("VAPI_API_KEY"), key("ELEVENLABS_API_KEY")
    if not private or not eleven:
        return False
    headers = {"Authorization": f"Bearer {private}", "User-Agent": "setter-lab/1.0"}
    try:
        have = _send("GET", "https://api.vapi.ai/credential", headers)
        if not any(isinstance(c, dict) and c.get("provider") == "11labs" for c in (have if isinstance(have, list) else [])):
            _send("POST", "https://api.vapi.ai/credential", headers, {"provider": "11labs", "apiKey": eleven, "name": "Setter lab ElevenLabs"})
    except ProviderError as e:
        log.warning("lab: Vapi could not take the ElevenLabs key (%s)", e)
        return False
    lab_store.set_agent("vapi_11labs", {"ok": True})
    return True


def _eleven_raw(method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict:
    got = _send(method, f"https://api.elevenlabs.io{path}", {"xi-api-key": key("ELEVENLABS_API_KEY")}, body, params)
    return got if isinstance(got, dict) else {}


def _schema(t: dict) -> dict:
    return t["parameters"]


# ------------------------------------------------------------------ 1. Vapi: the browser starts a one-off assistant with the public key

def vapi(lang: str, max_seconds: int) -> dict:
    opt = lambda name, default: lab_store.option("vapi", name, default)  # noqa: E731
    tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": _schema(t)},
              "server": {"url": tool_url(t["name"])}, "messages": [{"type": "request-start", "content": t["filler"]}]} for t in lab_prompt.TOOLS]
    assistant = {
        "name": "Setter lab",
        "transcriber": {"provider": "deepgram", "model": opt("stt", "nova-3"), "language": "en"},
        # the full model listens better than mini: it answers what was just said instead of a stock line
        "model": {"provider": "openai", "model": opt("llm", "gpt-4.1"), "temperature": 0.6, "maxTokens": 120,
                  "messages": [{"role": "system", "content": lab_prompt.prompt()}], "tools": tools},
        # steadier clone: low stability made the tone jump between real and off; bigger chunks keep each
        # sentence in one breath, so the start of a sentence does not sound stitched on
        "voice": {"provider": "11labs", "voiceId": vapi_voice(), "model": opt("tts", "eleven_flash_v2_5"),
                  "speed": float(opt("speed", 1.0)), "stability": float(opt("stability", 0.5)),
                  "similarityBoost": float(opt("similarity", 0.9)), "style": float(opt("style", 0.2)), "useSpeakerBoost": True,
                  "optimizeStreamingLatency": 2,
                  "chunkPlan": {"enabled": True, "minCharacters": 30, "punctuationBoundaries": [".", "!", "?", ",", ";"]}},
        "backgroundSound": "off",
        "firstMessage": lab_prompt.opening(),
        "firstMessageMode": "assistant-speaks-first",
        "maxDurationSeconds": max_seconds,
        "clientMessages": ["transcript", "speech-update", "status-update", "user-interrupted", "tool-calls"],
        # a "yeah" or "mhm" while he talks is listening, not a cut-off: only real words stop him
        "stopSpeakingPlan": {"numWords": 2, "voiceSeconds": 0.3, "backoffSeconds": 1,
                             "acknowledgementPhrases": ["yeah", "yes", "yep", "okay", "ok", "uh-huh", "mhm", "mm-hmm", "right", "sure", "got it", "gotcha", "cool"],
                             "interruptionPhrases": ["stop", "wait", "hold on", "hang on", "hold up", "no no", "sorry", "what"]},
        # let the owner finish: answering half a sentence is what made replies generic
        "startSpeakingPlan": {"waitSeconds": 0.6, "smartEndpointingPlan": {"provider": "livekit"},
                              "transcriptionEndpointingPlan": {"onPunctuationSeconds": 0.3, "onNoPunctuationSeconds": 1.6, "onNumberSeconds": 0.8}},
    }
    return {"public_key": key("VAPI_PUBLIC_KEY"), "assistant": assistant}


# ------------------------------------------------------------------ 2. Retell: an agent made once (again when the words change), a web call per test

def _retell(method: str, path: str, body: dict | None = None):  # noqa: ANN202
    return _send(method, f"https://api.retellai.com{path}", {"Authorization": f"Bearer {key('RETELL_API_KEY')}"}, body)


def _retell_voice() -> dict:
    wanted = lab_store.option("retell", "voice_id")
    voices = _retell("GET", "/list-voices")
    voices = voices if isinstance(voices, list) else []
    if wanted:
        return next((v for v in voices if v.get("voice_id") == wanted), {"voice_id": wanted})

    liked = ["chris", "eric", "brian", "adrian", "will", "mark"]   # natural, conversational American men first
    men = [v for v in voices if (v.get("gender") or "").lower() == "male"] or voices

    def score(v: dict) -> int:
        words = re.findall(r"[a-z]+", (v.get("voice_name") or "").lower() + " " + (v.get("voice_id") or "").lower())
        rank = next((10 - i for i, n in enumerate(liked) if n in words), 0)    # whole word: "Chris" is not "Christina"
        return (rank * 10 + (3 if (v.get("provider") or "").lower() == "elevenlabs" else 0)
                + (2 if "american" in (v.get("accent") or "").lower() else 0))
    voices = men
    if not voices:
        raise ProviderError("Retell returned no voices.")
    return max(voices, key=score)


def retell_agent(max_seconds: int) -> str:
    model = lab_store.option("retell", "llm", "gpt-4.1-mini")
    words = lab_prompt.prompt()
    mark = _fingerprint(words, lab_prompt.opening(), model, max_seconds, lab_store.option("retell", "voice_id"), tool_url("x"), key("RETELL_API_KEY"), "voices-v3")
    with _lock:
        made = lab_store.agent("retell")
        if made.get("mark") == mark and made.get("agent_id"):
            return made["agent_id"]
        voice = _retell_voice()
        tools = [{"type": "custom", "name": t["name"], "description": t["description"], "url": tool_url(t["name"]),
                  "parameters": _schema(t), "speak_during_execution": True, "speak_after_execution": True,
                  "execution_message_description": t["filler"], "timeout_ms": 20000} for t in lab_prompt.TOOLS]
        tools.append({"type": "end_call", "name": "end_call", "description": "End the call when the talk is over or they ask to stop."})
        llm = _retell("POST", "/create-retell-llm", {
            "start_speaker": "agent", "general_prompt": words, "begin_message": lab_prompt.opening(), "general_tools": tools,
            "model_config": {"type": "cascading", "primary": {"model": model}, "temperature": 0.7},
        })
        body = {
            "agent_name": "Setter lab",
            "response_engine": {"type": "retell-llm", "llm_id": llm["llm_id"]},
            "voice_id": voice["voice_id"],
            "language": "en-US",
            "interruption_sensitivity": 1,
            "responsiveness": 0.7,
            "voice_speed": float(lab_store.option("retell", "speed", 0.9)),
            "voice_temperature": 1.2,
            "enable_backchannel": True,
            "backchannel_frequency": 0.4,
            "max_call_duration_ms": max(60000, max_seconds * 1000),
            "end_call_after_silence_ms": 30000,
        }
        if (voice.get("provider") or "").lower() == "elevenlabs":
            body["voice_model"] = "eleven_turbo_v2_5"
        agent = _retell("POST", "/create-agent", body)
        lab_store.set_agent("retell", {"mark": mark, "agent_id": agent["agent_id"], "llm_id": llm["llm_id"]})
        return agent["agent_id"]


def retell(lang: str, max_seconds: int) -> dict:
    call = _retell("POST", "/v3/create-web-call", {"agent_id": retell_agent(max_seconds), "metadata": {"source": "setter-lab"}})
    retell_calls.add(call["call_id"])
    if len(retell_calls) > 500:
        retell_calls.clear()
        retell_calls.add(call["call_id"])
    return {"call_id": call["call_id"], "access_token": call["access_token"], "transport": call.get("transport"), "ice_servers": call.get("ice_servers"),
            "words": f"/lab/ws/retell/{call['call_id']}"}


# ------------------------------------------------------------------ 3. Ultravox: one call per test

_ultravox_voice_id: dict[str, str] = {}


def _ultravox_voice() -> str:
    wanted = lab_store.option("ultravox", "voice")
    if wanted:
        return wanted
    if "en" not in _ultravox_voice_id:
        rows: list[dict] = []
        try:
            url, params = "https://api.ultravox.ai/api/voices", {"primaryLanguage": "en"}
            for _ in range(4):
                found = _send("GET", url, {"X-API-Key": key("ULTRAVOX_API_KEY")}, params=params)
                rows += [v for v in (found.get("results", []) if isinstance(found, dict) else found) if isinstance(v, dict) and v.get("voiceId")]
                url, params = (found.get("next") if isinstance(found, dict) else None), None
                if not url:
                    break
        except ProviderError:
            rows = []
        text = lambda v: json.dumps(v).lower()  # noqa: E731
        liked = ["mark", "chris", "eric", "dennis", "brian"]   # natural conversational men first

        def rank(v: dict) -> tuple:
            words = re.findall(r"[a-z]+", str(v.get("name") or "").lower())
            male = ('"male"' in text(v) or " man" in text(v)) and "female" not in text(v)
            return (0 if male else 1, next((i for i, n in enumerate(liked) if n in words), 99))
        rows.sort(key=rank)
        _ultravox_voice_id["en"] = rows[0]["voiceId"] if rows else ""
    return _ultravox_voice_id["en"]


def ultravox(lang: str, max_seconds: int) -> dict:
    tools = [{"temporaryTool": {
        "modelToolName": t["name"], "description": t["description"],
        "dynamicParameters": [{"name": n, "location": "PARAMETER_LOCATION_BODY", "schema": {"type": "string", "description": p["description"]},
                               "required": n in t["parameters"]["required"]} for n, p in t["parameters"]["properties"].items()],
        "http": {"baseUrlPattern": tool_url(t["name"]), "httpMethod": "POST"},
    }} for t in lab_prompt.TOOLS]
    body = {
        "systemPrompt": lab_prompt.prompt(),
        "model": lab_store.option("ultravox", "model", "ultravox-v0.7"),
        "languageHint": "en",
        "temperature": 0.7,
        "maxDuration": f"{max_seconds}s",
        "firstSpeakerSettings": {"agent": {"text": lab_prompt.opening()}},
        "vadSettings": {"turnEndpointDelay": "0.64s", "minimumInterruptionDuration": "0.1s"},
        "selectedTools": tools,
    }
    voice = _ultravox_voice()
    headers = {"X-API-Key": key("ULTRAVOX_API_KEY")}
    try:
        call = _send("POST", "https://api.ultravox.ai/api/calls", headers, {**body, **({"voice": voice} if voice else {})})
    except ProviderError as e:
        if not voice or "voice" not in str(e).lower():
            raise
        _ultravox_voice_id["en"] = ""
        call = _send("POST", "https://api.ultravox.ai/api/calls", headers, body)
    return {"join_url": call["joinUrl"]}


# ------------------------------------------------------------------ 4. ElevenLabs Agents: an agent made once (again when the words change), a token per test

def _eleven(method: str, path: str, body: dict | None = None, params: dict | None = None):  # noqa: ANN202
    return _send(method, f"https://api.elevenlabs.io/v1/convai{path}", {"xi-api-key": key("ELEVENLABS_API_KEY")}, body, params)


def _eleven_tool(t: dict) -> dict:
    props = {n: {"type": "string", "description": p["description"]} for n, p in t["parameters"]["properties"].items()}
    return {"type": "webhook", "name": t["name"], "description": t["description"], "response_timeout_secs": 20,
            "api_schema": {"url": tool_url(t["name"]), "method": "POST",
                           "request_body_schema": {"type": "object", "properties": props, "required": t["parameters"]["required"]}}}


def eleven_agent(max_seconds: int) -> str:
    llm, voice = lab_store.option("elevenlabs", "llm", "gemini-3.5-flash-lite"), eleven_voice()
    tts = lab_store.option("elevenlabs", "tts_english", "eleven_v4_turbo")
    words = lab_prompt.prompt()
    mark = _fingerprint(words, lab_prompt.opening(), llm, tts, voice, max_seconds, tool_url("x"), key("ELEVENLABS_API_KEY"))

    def make(prompt_part: dict, tts: str = tts) -> dict:
        return _eleven("POST", "/agents/create", {
            "name": "Setter lab",
            "conversation_config": {
                "agent": {"first_message": lab_prompt.opening(), "language": "en", "prompt": {"prompt": words, "llm": llm, "temperature": 0.7, **prompt_part}},
                "tts": {"voice_id": voice, "model_id": tts, "speed": float(lab_store.option("elevenlabs", "speed", 0.9)),
                        "stability": 0.32, "similarity_boost": 0.75},
                "turn": {"turn_timeout": 7, "turn_eagerness": "patient"},
                "conversation": {"max_duration_seconds": max(60, max_seconds),
                                 "client_events": ["audio", "interruption", "user_transcript", "agent_response", "agent_response_correction"]},
            },
            "platform_settings": {"auth": {"enable_auth": True}},
        })

    with _lock:
        made = lab_store.agent("elevenlabs")
        if made.get("mark") == mark and made.get("agent_id"):
            return made["agent_id"]
        def build(model: str) -> dict:
            try:
                return make({"tools": [_eleven_tool(t) for t in lab_prompt.TOOLS]}, model)
            except ProviderError:
                # newer accounts keep tools apart: make them once, then point the agent at them
                ids = [_eleven("POST", "/tools", {"tool_config": _eleven_tool(t)})["id"] for t in lab_prompt.TOOLS]
                return make({"tool_ids": ids}, model)
        try:
            agent = build(tts)
        except ProviderError as e:
            if tts == "eleven_turbo_v2":
                raise
            log.warning("lab: ElevenLabs refused %s, using eleven_turbo_v2 (%s)", tts, e)
            agent = build("eleven_turbo_v2")
        lab_store.set_agent("elevenlabs", {"mark": mark, "agent_id": agent["agent_id"]})
        return agent["agent_id"]


def elevenlabs(lang: str, max_seconds: int) -> dict:
    token = _eleven("GET", "/conversation/token", params={"agent_id": eleven_agent(max_seconds)})
    return {"token": token["token"], "language": "en", "first_message": lab_prompt.opening()}


# ------------------------------------------------------------------ 5. Deepgram Voice Agent: the socket runs through this server

DEEPGRAM_URL = "wss://agent.deepgram.com/v1/agent/converse"


def _deepgram_speak(opt):  # noqa: ANN001, ANN202
    """ElevenLabs' man's voice when its key is there (far more human), Deepgram Aura as the fallback."""
    aura = {"provider": {"type": "deepgram", "model": opt("voice", "aura-2-arcas-en")}}
    eleven = key("ELEVENLABS_API_KEY")
    if not eleven or opt("eleven_voice", "on") == "off":
        return aura
    return [{"provider": {"type": "eleven_labs", "model_id": "eleven_turbo_v2_5", "language_code": "en"},
             "endpoint": {"url": f"wss://api.elevenlabs.io/v1/text-to-speech/{eleven_voice()}/multi-stream-input",
                          "headers": {"xi-api-key": eleven}}}, aura]


def deepgram_settings(lang: str) -> tuple[dict, str]:
    opt = lambda name, default: lab_store.option("deepgram", name, default)  # noqa: E731
    functions = [{"name": t["name"], "description": t["description"], "parameters": _schema(t),
                  "endpoint": {"url": tool_url(t["name"]), "method": "post", "headers": {"Content-Type": "application/json"}}} for t in lab_prompt.TOOLS]
    return {
        "type": "Settings",
        "audio": {"input": {"encoding": "linear16", "sample_rate": 16000}, "output": {"encoding": "linear16", "sample_rate": 24000, "container": "none"}},
        "agent": {
            "listen": {"provider": {"type": "deepgram", "model": opt("stt", "nova-3"), "language": "en", "smart_format": True}},
            "think": {"provider": {"type": "open_ai", "model": opt("llm", "gpt-4.1-mini"), "temperature": 0.7}, "prompt": lab_prompt.prompt(),
                      "functions": functions},
            "speak": _deepgram_speak(opt),
            "greeting": lab_prompt.opening(),
        },
    }, ""


def deepgram(lang: str, max_seconds: int) -> dict:
    return {"socket": "/lab/ws/deepgram?lang=en", "input_rate": 16000, "output_rate": 24000}


# ------------------------------------------------------------------ 6. OpenAI Realtime: a one-minute client secret, then WebRTC from the browser

def openai(lang: str, max_seconds: int) -> dict:
    opt = lambda name, default: lab_store.option("openai", name, default)  # noqa: E731
    tools = [{"type": "function", "name": t["name"], "description": t["description"], "parameters": _schema(t)} for t in lab_prompt.TOOLS]
    made = _send("POST", "https://api.openai.com/v1/realtime/client_secrets", {"Authorization": f"Bearer {key('OPENAI_API_KEY')}"}, {
        "expires_after": {"anchor": "created_at", "seconds": 60},
        "session": {
            "type": "realtime", "model": opt("model", "gpt-realtime-2.1-mini"), "instructions": lab_prompt.prompt(), "max_output_tokens": 1024,
            "tools": tools, "tool_choice": "auto",
            "audio": {
                "input": {"transcription": {"model": opt("transcribe", "gpt-4o-mini-transcribe"), "language": "en"},
                          "turn_detection": {"type": "semantic_vad", "eagerness": "low", "create_response": True, "interrupt_response": True}},
                "output": {"voice": opt("voice", "cedar"), "speed": float(opt("speed", 0.9))},
            },
        },
    })
    return {"client_secret": made["value"], "url": "https://api.openai.com/v1/realtime/calls", "opening": lab_prompt.opening()}


# ------------------------------------------------------------------ 7. Google Gemini Live: the socket runs through this server (same sound path as Deepgram)

GEMINI_WS = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContent"
_gemini_model: dict[str, str] = {}


def gemini_model() -> str:
    """The model from lab_config.json, or the newest native-audio Live model this key can use."""
    wanted = lab_store.option("gemini", "model")
    if wanted:
        return wanted
    if "m" not in _gemini_model:
        names: list[str] = []
        try:
            found = _send("GET", "https://generativelanguage.googleapis.com/v1beta/models", {}, params={"key": key("GEMINI_API_KEY"), "pageSize": 1000})
            for m in (found.get("models", []) if isinstance(found, dict) else []):
                if "bidiGenerateContent" in (m.get("supportedGenerationMethods") or []):
                    names.append(str(m.get("name", "")).removeprefix("models/"))
        except ProviderError:
            names = []
        audio = sorted([n for n in names if "native-audio" in n], reverse=True)
        _gemini_model["m"] = (audio or names or ["gemini-2.5-flash-native-audio-preview-09-2025"])[0]
    return _gemini_model["m"]


def _gemini_schema(node):  # noqa: ANN001, ANN202
    if isinstance(node, dict):
        return {k: (v.upper() if k == "type" and isinstance(v, str) else _gemini_schema(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_gemini_schema(v) for v in node]
    return node


def gemini_setup(rich: bool = True) -> dict:
    opt = lambda name, default: lab_store.option("gemini", name, default)  # noqa: E731
    setup = {
        "model": f"models/{gemini_model()}",
        "generationConfig": {"responseModalities": ["AUDIO"], "temperature": 0.8,
                             "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": opt("voice", "Umbriel")}}}},
        "systemInstruction": {"parts": [{"text": lab_prompt.prompt()}]},
        "tools": [{"functionDeclarations": [{"name": t["name"], "description": t["description"], "parameters": _gemini_schema(_schema(t))}
                                            for t in lab_prompt.TOOLS]}],
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
    }
    if rich:   # extras some models refuse: the socket retries without them
        setup["enableAffectiveDialog"] = True
        setup["realtimeInputConfig"] = {"automaticActivityDetection": {"startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
                                                                       "endOfSpeechSensitivity": "END_SENSITIVITY_LOW", "silenceDurationMs": 700}}
    return {"setup": setup}


def gemini(lang: str, max_seconds: int) -> dict:
    return {"socket": "/lab/ws/gemini", "input_rate": 16000, "output_rate": 24000}


STARTERS = {"gemini": gemini, "vapi": vapi, "retell": retell, "ultravox": ultravox, "elevenlabs": elevenlabs, "deepgram": deepgram, "openai": openai}


def start(provider: str, max_seconds: int, lang: str = "en") -> dict:
    return STARTERS[provider]("en", max_seconds)
