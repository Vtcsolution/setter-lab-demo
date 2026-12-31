"""The six voice AI providers of the lab. Each gets the same setter (lab_prompt.py), a man's voice, and the two calendar tools.

For every call the server makes a short-lived session with its secret key and hands the browser only that session.
The calendar tools are called by the provider on our server (/lab/tool/...), except OpenAI, whose tool calls the page passes on.
Written from each provider's public documentation; the Finance Car lab uses the same calls.
"""

import hashlib
import json
import os
import threading

import httpx

from . import lab_prompt, lab_store
from .config import public_url

TIMEOUT = 30
LANGS = ("en",)
_lock = threading.Lock()
retell_calls: set[str] = set()


class ProviderError(RuntimeError):
    pass


PROVIDERS = [
    {"id": "retell", "name": "Retell AI", "stack": "Retell voice engine, OpenAI mini model, a man's ElevenLabs voice", "keys": ["RETELL_API_KEY"]},
    {"id": "elevenlabs", "name": "ElevenLabs Agents", "stack": "ElevenLabs Conversational AI with a man's ElevenLabs voice", "keys": ["ELEVENLABS_API_KEY"]},
    {"id": "openai", "name": "OpenAI Realtime", "stack": "OpenAI realtime model, speech in and speech out, voice Cedar", "keys": ["OPENAI_API_KEY"]},
    {"id": "ultravox", "name": "Ultravox", "stack": "Ultravox speech-to-speech model with a built-in man's voice", "keys": ["ULTRAVOX_API_KEY"]},
    {"id": "vapi", "name": "Vapi", "stack": "Deepgram speech-to-text, OpenAI mini model, a man's ElevenLabs voice", "keys": ["VAPI_PUBLIC_KEY"]},
    {"id": "deepgram", "name": "Deepgram Voice Agent", "stack": "Deepgram Nova speech-to-text, OpenAI mini model, Aura man's voice", "keys": ["DEEPGRAM_API_KEY"]},
]
IDS = {p["id"] for p in PROVIDERS}


def key(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def missing(provider: str) -> list[str]:
    return [k for p in PROVIDERS if p["id"] == provider for k in p["keys"] if not key(k)]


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


def eleven_voice() -> str:
    """A man's voice on ElevenLabs (Chris by default: casual, down-to-earth American); change it in lab_config.json."""
    return str(lab_store.config().get("elevenlabs_voice_id") or "iP95p4xoKVk53GoZ742B")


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
        "model": {"provider": "openai", "model": opt("llm", "gpt-4.1-mini"), "temperature": 0.7, "maxTokens": 160,
                  "messages": [{"role": "system", "content": lab_prompt.prompt()}], "tools": tools},
        "voice": {"provider": "11labs", "voiceId": eleven_voice(), "model": opt("tts", "eleven_turbo_v2_5"),
                  "speed": float(opt("speed", 0.9)), "stability": 0.32, "similarityBoost": 0.75, "style": 0.0, "useSpeakerBoost": True},
        "backgroundSound": "off",
        "firstMessage": lab_prompt.opening(),
        "firstMessageMode": "assistant-speaks-first",
        "maxDurationSeconds": max_seconds,
        "clientMessages": ["transcript", "speech-update", "status-update", "user-interrupted", "tool-calls"],
        "stopSpeakingPlan": {"numWords": 0, "voiceSeconds": 0.15, "backoffSeconds": 1.2},
        "startSpeakingPlan": {"waitSeconds": 0.8, "smartEndpointingPlan": {"provider": "vapi"},
                              "transcriptionEndpointingPlan": {"onPunctuationSeconds": 0.1, "onNoPunctuationSeconds": 1.5, "onNumberSeconds": 0.5}},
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

    liked = ["chris", "eric", "will", "brian", "adrian"]   # natural, conversational American men first

    def score(v: dict) -> int:
        name = (v.get("voice_name") or "").lower()
        rank = next((10 - i for i, n in enumerate(liked) if n in name), 0)
        return (rank * 10 + (4 if (v.get("gender") or "").lower() == "male" else 0) + (3 if (v.get("provider") or "").lower() == "elevenlabs" else 0)
                + (2 if "american" in (v.get("accent") or "").lower() else 0))
    if not voices:
        raise ProviderError("Retell returned no voices.")
    return max(voices, key=score)


def retell_agent(max_seconds: int) -> str:
    model = lab_store.option("retell", "llm", "gpt-4.1-mini")
    words = lab_prompt.prompt()
    mark = _fingerprint(words, lab_prompt.opening(), model, max_seconds, lab_store.option("retell", "voice_id"), tool_url("x"), key("RETELL_API_KEY"), "voices-v2")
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
            name = str(v.get("name") or "").lower()
            male = ('"male"' in text(v) or " man" in text(v)) and "female" not in text(v)
            return (next((i for i, n in enumerate(liked) if n in name), 99), 0 if male else 1)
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
    tts = lab_store.option("elevenlabs", "tts_english", "eleven_turbo_v2")
    words = lab_prompt.prompt()
    mark = _fingerprint(words, lab_prompt.opening(), llm, tts, voice, max_seconds, tool_url("x"), key("ELEVENLABS_API_KEY"))

    def make(prompt_part: dict) -> dict:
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
        try:
            agent = make({"tools": [_eleven_tool(t) for t in lab_prompt.TOOLS]})
        except ProviderError:
            # newer accounts keep tools apart: make them once, then point the agent at them
            ids = [_eleven("POST", "/tools", {"tool_config": _eleven_tool(t)})["id"] for t in lab_prompt.TOOLS]
            agent = make({"tool_ids": ids})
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


STARTERS = {"vapi": vapi, "retell": retell, "ultravox": ultravox, "elevenlabs": elevenlabs, "deepgram": deepgram, "openai": openai}


def start(provider: str, max_seconds: int, lang: str = "en") -> dict:
    return STARTERS[provider]("en", max_seconds)
