"""AI Setter Lab: one open page (/lab) to talk to the same appointment setter on six voice AI providers, compare them, and see it book the meeting.

No login. Secret keys stay on the server: the browser only ever gets a short-lived call session or token for one call.
Keys are read from .env only and are never printed, logged or returned.
"""

import asyncio
import base64
import json
import logging
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import ai, calendly, lab_checks, lab_prompt, lab_providers, lab_store

log = logging.getLogger("lab")
WEB = Path(__file__).parent / "web"
router = APIRouter()
SECRET = re.compile(r"(sk|pk|key|xi|dg|vapi|Bearer|Token)[-_ ]?[A-Za-z0-9_\-]{16,}", re.I)


def safe(text: str) -> str:
    """An error text that can be shown: anything that looks like a key is taken out."""
    return SECRET.sub("[hidden]", str(text))[:300]


@router.get("/lab")
def page() -> FileResponse:
    return FileResponse(WEB / "lab.html", headers={"Cache-Control": "no-store"})


def shown_check(last: dict | None, no_key: bool) -> dict | None:
    """The last key check, unless it is out of date: a "no key yet" answer from before the key was added is not shown."""
    if no_key or not last or last.get("state") == "missing":
        return None
    return last


@router.post("/lab/api/check/{provider}")
def check_key(provider: str) -> dict:
    """Is this provider's key good? One free read-only request from the server. No call is started and no credit is spent."""
    if provider not in lab_providers.IDS:
        raise HTTPException(404, "No such provider.")
    outcome = lab_checks.check(provider)
    lab_store.set_check(provider, outcome)
    return outcome


@router.post("/lab/api/check")
def check_all() -> dict:
    out = {}
    for p in lab_providers.PROVIDERS:
        out[p["id"]] = lab_checks.check(p["id"])
        lab_store.set_check(p["id"], out[p["id"]])
    return out


@router.get("/lab/api/state")
def state() -> dict:
    cfg, st = lab_store.config(), lab_store.state()
    providers = []
    for p in lab_providers.PROVIDERS:
        missing = lab_providers.missing(p["id"])
        providers.append({
            "id": p["id"], "name": p["name"], "stack": p["stack"], "ready": not missing, "missing": missing,
            "price": lab_store.price(p["id"]), "credit": float(st["credit"].get(p["id"]) or 0), "used": lab_store.usage(p["id"], st["results"]),
            "check": shown_check(st["checks"].get(p["id"]), bool(missing)),
        })
    return {"providers": providers, "max_call_seconds": lab_store.max_call_seconds(), "prices_checked": cfg.get("prices_checked", ""),
            "persona": lab_prompt.persona(), "results": st["results"], "details": lab_store.public_details(),
            "bookings": list(reversed(st["bookings"]))[:30], "opening": lab_prompt.opening()}


class Start(BaseModel):
    language: str = Field(default="en", max_length=5)


@router.post("/lab/api/session/{provider}")
def session(provider: str, body: Start) -> dict:
    if provider not in lab_providers.IDS:
        raise HTTPException(404, "No such provider.")
    missing = lab_providers.missing(provider)
    if missing:
        raise HTTPException(400, f"Add {' and '.join(missing)} to the .env file on the server to enable this provider.")
    try:
        return lab_providers.start(provider, lab_store.max_call_seconds(), body.language)
    except lab_providers.ProviderError as e:
        log.warning("lab: %s could not start a call: %s", provider, safe(str(e)))
        raise HTTPException(502, safe(str(e))) from None
    except Exception as e:  # noqa: BLE001 - the tester needs a plain message, and no key may leak through an error
        log.warning("lab: %s could not start a call (%s)", provider, type(e).__name__)
        raise HTTPException(502, "The provider could not be reached. Check the key and try again.") from None


class Credit(BaseModel):
    provider: str = Field(max_length=40)
    dollars: float = Field(ge=0, le=100000)


@router.post("/lab/api/credit")
def credit(body: Credit) -> dict:
    if body.provider not in lab_providers.IDS:
        raise HTTPException(404, "No such provider.")
    lab_store.set_credit(body.provider, body.dollars)
    return {"ok": True}


class Line(BaseModel):
    role: str = Field(max_length=10)
    text: str = Field(max_length=2000)


class Result(BaseModel):
    provider: str = Field(max_length=40)
    seconds: int = Field(ge=1, le=7200)
    reply_ms: int | None = Field(default=None, ge=0, le=60000)
    language: str = Field(default="en", max_length=5)
    transcript: list[Line] = Field(default_factory=list, max_length=800)


def review(lines: list[Line]) -> tuple[dict, str]:
    """The lead summary and score for a finished call. (summary, note when there is none)."""
    said = [l for l in lines if l.role == "user" and l.text.strip()]
    if not said:
        return {}, "The caller's words were not heard, so there is no lead summary."
    if not ai.on():
        return {}, "Add ANTHROPIC_API_KEY to .env to get the lead score after each call."
    text = "\n".join(f"{'Setter' if l.role == 'agent' else 'Owner'}: {l.text.strip()}" for l in lines if l.text.strip())[:16000]
    try:
        out = ai.fill(lab_prompt.REVIEW_FORM, lab_prompt.REVIEW_INTRO, text, max_tokens=700)
    except Exception as e:  # noqa: BLE001
        log.warning("lab: the lead summary failed (%s)", type(e).__name__)
        return {}, "The lead summary could not be made this time."
    if not out.get("score"):
        return {}, "The lead summary could not be made this time."
    percent = out.get("percent")
    out["percent"] = max(0, min(int(percent), 100)) if isinstance(percent, (int, float)) else 0
    return {k: (str(v)[:400] if isinstance(v, str) else v) for k, v in out.items()}, ""


@router.post("/lab/api/result")
def result(body: Result) -> dict:
    if body.provider not in lab_providers.IDS:
        raise HTTPException(404, "No such provider.")
    seconds = min(body.seconds, lab_store.max_call_seconds() + 30)
    lead, note = review(body.transcript)
    return lab_store.add_result({
        "provider": body.provider, "language": "en", "seconds": seconds, "cost": round(seconds / 60 * lab_store.price(body.provider), 4),
        "reply_ms": body.reply_ms, "rating": None, "lead": lead, "lead_note": note,
    })


class Rate(BaseModel):
    id: int
    stars: int = Field(ge=1, le=5)


@router.post("/lab/api/rate")
def rate(body: Rate) -> dict:
    if not lab_store.rate(body.id, body.stars):
        raise HTTPException(404, "That test call was not found.")
    return {"ok": True}


@router.delete("/lab/api/result/{result_id}")
def remove(result_id: int) -> dict:
    if not lab_store.remove(result_id):
        raise HTTPException(404, "That test call was not found.")
    return {"ok": True}


# ------------------------------------------------------------------ the client's own details (filled in on the page)

class Details(BaseModel):
    agent_name: str | None = Field(default=None, max_length=40)
    business_name: str | None = Field(default=None, max_length=80)
    closer_name: str | None = Field(default=None, max_length=40)
    lead_company: str | None = Field(default=None, max_length=80)
    lead_state: str | None = Field(default=None, max_length=40)
    lead_owner: str | None = Field(default=None, max_length=40)
    timezone: str | None = Field(default=None, max_length=40)
    calendly_link: str | None = Field(default=None, max_length=200)
    calendly_token: str | None = Field(default=None, max_length=500)    # write only: never sent back
    extra: str | None = Field(default=None, max_length=4000)
    script: str | None = Field(default=None, max_length=60000)
    reset_script: bool = False


@router.get("/lab/api/details")
def get_details() -> dict:
    return {**lab_store.public_details(), "default_script": lab_store.DEFAULT_SCRIPT}


@router.post("/lab/api/details")
def save_details(body: Details) -> dict:
    changes = {k: v for k, v in body.model_dump().items() if v is not None and k != "reset_script"}
    if body.reset_script:
        changes["script"] = lab_store.DEFAULT_SCRIPT
    lab_store.set_details(changes)
    return {"ok": True, **lab_store.public_details()}


@router.post("/lab/api/calendar-check")
def calendar_check() -> dict:
    """Shows the open times the setter would see, so the client can check the calendar link before a call."""
    try:
        return {"text": calendly.available("", "")}
    except calendly.CalendarError as e:
        raise HTTPException(400, str(e)) from None


# ------------------------------------------------------------------ the calendar tools the setter uses during a call

def run_tool(name: str, args: dict) -> str:
    args = {k: (v if isinstance(v, str) else json.dumps(v) if v is not None else "") for k, v in (args or {}).items()}
    try:
        if name == "check_availability":
            return calendly.available(args.get("day", ""), args.get("timezone", ""))
        if name == "book_appointment":
            return calendly.book(args.get("start_time", ""), args.get("name", ""), args.get("email", ""), args.get("timezone", ""),
                                 args.get("company", ""), args.get("notes", ""))
    except calendly.CalendarError as e:
        return f"The calendar did not answer: {e} Say you will have the invite sent over, and carry on."
    except Exception as e:  # noqa: BLE001
        log.warning("lab: tool %s failed (%s)", name, type(e).__name__)
        return "The calendar did not answer right now. Offer to have the invite sent over, and carry on."
    return "Unknown tool."


def _args_from(body: dict) -> tuple[dict, str | None]:
    """Every provider sends the tool call its own way. (the arguments, Vapi's tool call id when it is Vapi)."""
    msg = body.get("message") if isinstance(body.get("message"), dict) else None
    if msg and (msg.get("toolCallList") or msg.get("toolCalls")):
        call = (msg.get("toolCallList") or msg.get("toolCalls"))[0]
        fn = call.get("function") or {}
        args = fn.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        return args, call.get("id")
    if isinstance(body.get("args"), dict):                          # Retell
        return body["args"], None
    return {k: v for k, v in body.items() if k not in ("call", "name")}, None   # ElevenLabs, Ultravox, Deepgram


@router.post("/lab/tool/{k}/{name}")
async def provider_tool_path(k: str, name: str, request: Request) -> dict:
    return await provider_tool(name, request, k)


@router.post("/lab/tool/{name}")
async def provider_tool(name: str, request: Request, k: str = "") -> dict:
    if not k or k != lab_store.tool_secret():
        raise HTTPException(403, "Not allowed.")
    try:
        body = await request.json()
    except ValueError:
        body = {}
    args, vapi_id = _args_from(body if isinstance(body, dict) else {})
    text = await asyncio.to_thread(run_tool, name, args)
    if vapi_id:
        return {"results": [{"toolCallId": vapi_id, "result": text}]}
    return {"result": text}


class ToolCall(BaseModel):
    arguments: dict = Field(default_factory=dict)


@router.post("/lab/api/tool/{name}")
async def page_tool(name: str, body: ToolCall) -> dict:
    """OpenAI's tool calls arrive in the page, which passes them on here."""
    if name not in {t["name"] for t in lab_prompt.TOOLS}:
        raise HTTPException(404, "No such tool.")
    return {"result": await asyncio.to_thread(run_tool, name, body.arguments)}


# ------------------------------------------------------------------ sockets that run through this server, so no key reaches the browser

async def _upstream(url: str, headers: dict):  # noqa: ANN202
    from websockets.asyncio.client import connect

    return await connect(url, additional_headers=headers, open_timeout=15, max_size=4 * 1024 * 1024)


async def _pump_down(up, ws: WebSocket) -> None:  # noqa: ANN001
    async for message in up:
        if isinstance(message, bytes):
            await ws.send_bytes(message)
        else:
            await ws.send_text(message)


@router.websocket("/lab/ws/deepgram")
async def deepgram_socket(ws: WebSocket, lang: str = "en") -> None:
    """Browser <-> this server <-> Deepgram. The server sends the settings (prompt, voices, keys); the browser sends only microphone sound."""
    await ws.accept()
    if lab_providers.missing("deepgram"):
        await ws.close(code=4400, reason="Add DEEPGRAM_API_KEY to .env")
        return
    settings, note = lab_providers.deepgram_settings(lang if lang in lab_providers.LANGS else "en")
    try:
        up = await _upstream(lab_providers.DEEPGRAM_URL, {"Authorization": f"Token {lab_providers.key('DEEPGRAM_API_KEY')}"})
    except Exception as e:  # noqa: BLE001
        log.warning("lab: Deepgram socket did not open (%s)", type(e).__name__)
        await ws.send_text(json.dumps({"type": "Error", "description": "Deepgram could not be reached. Check DEEPGRAM_API_KEY."}))
        await ws.close()
        return
    try:
        await up.send(json.dumps(settings))
        if note:
            await ws.send_text(json.dumps({"type": "LabNote", "description": note}))

        async def up_from_browser() -> None:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    await up.send(message["bytes"])
                elif message.get("text") == '{"type":"KeepAlive"}':     # the only words the browser may send
                    await up.send(message["text"])

        tasks = [asyncio.create_task(up_from_browser()), asyncio.create_task(_pump_down(up, ws))]
        # no call can run past the longest call time, even if the page is left open
        await asyncio.wait(tasks, timeout=lab_store.max_call_seconds() + 20, return_when=asyncio.FIRST_COMPLETED)
        for t in tasks:
            t.cancel()
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("lab: Deepgram socket ended (%s)", type(e).__name__)
    finally:
        await up.close()
        try:
            await ws.close()
        except RuntimeError:
            pass


def _gemini_json(message) -> dict:  # noqa: ANN001
    try:
        return json.loads(message.decode() if isinstance(message, bytes) else message)
    except (ValueError, UnicodeDecodeError):
        return {}


async def _gemini_open():  # noqa: ANN202
    """Connect and send the setup; if the model refuses the extras, connect again without them."""
    url = f"{lab_providers.GEMINI_WS}?key={lab_providers.key('GEMINI_API_KEY')}"
    reason = ""
    for rich in (True, False):
        up = await _upstream(url, {})
        await up.send(json.dumps(lab_providers.gemini_setup(rich)))
        try:
            while True:
                m = _gemini_json(await asyncio.wait_for(up.recv(), timeout=15))
                if "setupComplete" in m:
                    return up, ""
        except Exception as e:  # noqa: BLE001
            reason = getattr(e, "reason", "") or getattr(getattr(e, "rcvd", None), "reason", "") or type(e).__name__
            await up.close()
    return None, str(reason)


@router.websocket("/lab/ws/gemini")
async def gemini_socket(ws: WebSocket, lang: str = "en") -> None:
    """Browser <-> this server <-> Google Gemini Live. Same messages to the page as the Deepgram socket, so one page adapter serves both."""
    await ws.accept()
    if lab_providers.missing("gemini"):
        await ws.close(code=4400, reason="Add GEMINI_API_KEY to .env")
        return
    try:
        up, reason = await _gemini_open()
    except Exception as e:  # noqa: BLE001
        up, reason = None, type(e).__name__
    if up is None:
        log.warning("lab: Gemini socket did not open (%s)", reason)
        await ws.send_text(json.dumps({"type": "Error", "description": f"Gemini did not start: {reason or 'no answer'}. Check GEMINI_API_KEY."}))
        await ws.close()
        return
    said = {"user": "", "agent": ""}

    async def flush(role: str) -> None:
        if said[role].strip():
            await ws.send_text(json.dumps({"type": "ConversationText", "role": "user" if role == "user" else "assistant", "content": said[role].strip()}))
        said[role] = ""

    try:
        await ws.send_text(json.dumps({"type": "SettingsApplied"}))
        await up.send(json.dumps({"clientContent": {"turns": [{"role": "user", "parts": [{"text":
            f'(The owner just picked up the phone. Say your opening line now, relaxed and natural: "{lab_prompt.opening()}")'}]}],
            "turnComplete": True}}))

        async def up_from_browser() -> None:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    await up.send(json.dumps({"realtimeInput": {"audio": {"data": base64.b64encode(message["bytes"]).decode(),
                                                                          "mimeType": "audio/pcm;rate=16000"}}}))

        async def down_to_browser() -> None:
            async for raw in up:
                m = _gemini_json(raw)
                content = m.get("serverContent") or {}
                if content.get("interrupted"):
                    await ws.send_text(json.dumps({"type": "UserStartedSpeaking"}))
                    await flush("agent")
                if (content.get("inputTranscription") or {}).get("text"):
                    said["user"] += content["inputTranscription"]["text"]
                if (content.get("outputTranscription") or {}).get("text"):
                    await flush("user")
                    said["agent"] += content["outputTranscription"]["text"]
                for part in (content.get("modelTurn") or {}).get("parts") or []:
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        await ws.send_bytes(base64.b64decode(data))
                if content.get("turnComplete") or content.get("generationComplete"):
                    await flush("user")
                    await flush("agent")
                calls = (m.get("toolCall") or {}).get("functionCalls") or []
                if calls:
                    answers = []
                    for c in calls:
                        result = await asyncio.to_thread(run_tool, c.get("name", ""), c.get("args") or {})
                        answers.append({"id": c.get("id"), "name": c.get("name"), "response": {"result": result}})
                    await up.send(json.dumps({"toolResponse": {"functionResponses": answers}}))

        tasks = [asyncio.create_task(up_from_browser()), asyncio.create_task(down_to_browser())]
        await asyncio.wait(tasks, timeout=lab_store.max_call_seconds() + 20, return_when=asyncio.FIRST_COMPLETED)
        for t in tasks:
            t.cancel()
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("lab: Gemini socket ended (%s)", type(e).__name__)
    finally:
        await up.close()
        try:
            await ws.close()
        except RuntimeError:
            pass


@router.websocket("/lab/ws/retell/{call_id}")
async def retell_words(ws: WebSocket, call_id: str) -> None:
    """The live words of a Retell web call this server started, read with the secret key and passed on to the page."""
    await ws.accept()
    if call_id not in lab_providers.retell_calls or lab_providers.missing("retell"):
        await ws.close(code=4404, reason="Unknown call")
        return
    try:
        up = await _upstream(f"wss://api.retellai.com/v2/monitor-call/{call_id}", {"Authorization": f"Bearer {lab_providers.key('RETELL_API_KEY')}"})
    except Exception as e:  # noqa: BLE001 - the call still works without the words
        log.warning("lab: Retell words socket did not open (%s)", type(e).__name__)
        await ws.send_text(json.dumps({"type": "lab_note", "description": "The live words are not available for this call; the voice still works."}))
        await ws.close()
        return
    try:
        async def until_closed() -> None:
            while (await ws.receive())["type"] != "websocket.disconnect":
                pass

        tasks = [asyncio.create_task(until_closed()), asyncio.create_task(_pump_down(up, ws))]
        await asyncio.wait(tasks, timeout=lab_store.max_call_seconds() + 60, return_when=asyncio.FIRST_COMPLETED)
        for t in tasks:
            t.cancel()
    except Exception as e:  # noqa: BLE001
        log.warning("lab: Retell words socket ended (%s)", type(e).__name__)
    finally:
        await up.close()
        try:
            await ws.close()
        except RuntimeError:
            pass
