"""AI Setter Lab: one page (/) to talk to the same appointment setter on several voice AI providers, and see it book on the calendar."""

import logging

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import lab

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="AI Setter Lab", docs_url=None, redoc_url=None, openapi_url=None)


class Fresh(StaticFiles):
    async def get_response(self, path, scope):  # noqa: ANN001
        r = await super().get_response(path, scope)
        r.headers["Cache-Control"] = "no-cache"
        return r


app.mount("/assets", Fresh(directory=lab.WEB / "assets"), name="assets")
app.include_router(lab.router)


@app.get("/")
def home() -> RedirectResponse:
    return RedirectResponse("/lab")


@app.get("/health")
def health() -> dict:
    return {"ok": True}
