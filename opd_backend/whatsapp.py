"""Optional, allowlisted Meta Cloud API transport for synthetic cases."""
import asyncio
from collections import OrderedDict
import hashlib
import hmac
import json
import os
import re
from time import monotonic
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from .service import ServiceError

MAX_MEDIA = 8 * 1024 * 1024
AUDIO = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/wav": "wav", "audio/webm": "webm"}
PAIR = re.compile(r"VERIFY (OPD-[A-F0-9]{8}|DEMO-KGMU-[A-F0-9]{16}) ([A-Za-z0-9_-]{16,128})", re.I)


class WhatsApp:
    def __init__(self, service, conversations):
        self.service = service
        self.conversations = conversations
        self.secret = os.getenv("WHATSAPP_APP_SECRET") or ""
        self.verify = os.getenv("WHATSAPP_VERIFY_TOKEN") or ""
        self.bearer = os.getenv("WHATSAPP_ACCESS_TOKEN") or ""
        self.phone = os.getenv("WHATSAPP_PHONE_NUMBER_ID") or ""
        self.version = os.getenv("WHATSAPP_GRAPH_VERSION") or ""
        self.allowed = {i.strip() for i in os.getenv("WHATSAPP_DEMO_SENDERS", "").split(",") if re.fullmatch(r"\d{7,15}", i.strip())}
        self.audio_key = os.getenv("OPENAI_API_KEY") or ""
        self.sessions = OrderedDict()
        self.locks = {sender: asyncio.Lock() for sender in self.allowed}
        self.limiter = asyncio.Semaphore(4)

    @property
    def configured(self):
        return bool(self.secret and self.verify and self.bearer and self.allowed and self.phone.isdecimal()
                    and re.fullmatch(r"v\d+\.\d+", self.version))

    @property
    def base(self):
        return f"https://graph.facebook.com/{self.version}"

    def lease(self, identifier):
        key = self.service.digest("whatsapp-message", identifier)
        with self.service.storage.transaction(write=True) as conn:
            # Timestamps for leases use SQLite wall time so a process restart can recover them.
            conn.execute("DELETE FROM opd_whatsapp_messages WHERE sent = 1 AND updated < unixepoch() - 604800")
            row = conn.execute("SELECT sent, updated > unixepoch() - 120 FROM opd_whatsapp_messages WHERE id = ?", (key,)).fetchone()
            if row is not None and (row[0] or row[1]):
                return key, "sent" if row[0] else "pending"
            conn.execute("INSERT OR REPLACE INTO opd_whatsapp_messages VALUES (?, 0, unixepoch())", (key,))
        return key, "new"

    def finish(self, key, sent):
        with self.service.storage.transaction(write=True) as conn:
            if sent:
                conn.execute("UPDATE opd_whatsapp_messages SET sent = 1, updated = unixepoch() WHERE id = ?", (key,))
            else:
                conn.execute("DELETE FROM opd_whatsapp_messages WHERE id = ? AND sent = 0", (key,))

    async def session(self, sender, identifier=None, token=None):
        old = self.sessions.pop(sender, None)
        if old and identifier is None and monotonic() - old[0] <= 1800:
            conversation = old[1]
        else:
            if old:
                await old[1].flow.tools._client.aclose()
            conversation = self.conversations.create(identifier=identifier, token=token)
        self.sessions[sender] = (monotonic(), conversation)
        return conversation

    async def media(self, client, media_id):
        if not isinstance(media_id, str) or not media_id.isdecimal() or len(media_id) > 32:
            raise ValueError("Unsupported audio ID")
        bearer = {"Authorization": f"Bearer {self.bearer}"}
        metadata = await client.get(f"{self.base}/{media_id}", params={"phone_number_id": self.phone}, headers=bearer)
        metadata.raise_for_status()
        info = metadata.json()
        url = urlsplit(info["url"])
        mime = info["mime_type"].split(";")[0]
        if url.scheme != "https" or url.netloc != "lookaside.fbsbx.com" or mime not in AUDIO:
            raise ValueError("Unsupported audio")
        data = bytearray()
        async with client.stream("GET", url.geturl(), headers=bearer) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_MEDIA:
                    raise ValueError("Voice note too large")
        transcript = await client.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {self.audio_key}"},
            data={"model": os.getenv("WHATSAPP_STT_MODEL") or "gpt-transcribe"},
            files={"file": (f"voice.{AUDIO[mime]}", bytes(data), mime)},
        )
        transcript.raise_for_status()
        return str(transcript.json()["text"]).strip()[:500]

    async def send(self, client, sender, kind, payload):
        response = await client.post(
            f"{self.base}/{self.phone}/messages", headers={"Authorization": f"Bearer {self.bearer}"},
            json={"messaging_product": "whatsapp", "to": sender, "type": kind, kind: payload},
        )
        response.raise_for_status()

    async def speak(self, client, sender, text):
        model = os.getenv("WHATSAPP_TTS_MODEL")
        if not self.audio_key or not model:
            return
        speech = await client.post("https://api.openai.com/v1/audio/speech",
                                   headers={"Authorization": f"Bearer {self.audio_key}"},
                                   json={"model": model, "voice": os.getenv("WHATSAPP_TTS_VOICE") or "alloy",
                                         "input": text, "response_format": "mp3"})
        speech.raise_for_status()
        audio = await client.post(f"{self.base}/{self.phone}/media", headers={"Authorization": f"Bearer {self.bearer}"},
                                  data={"messaging_product": "whatsapp", "type": "audio/mpeg"},
                                  files={"file": ("reply.mp3", speech.content, "audio/mpeg")})
        audio.raise_for_status()
        await self.send(client, sender, "audio", {"id": audio.json()["id"]})

    async def message(self, item):
        sender, identifier = item.get("from"), item.get("id")
        if not isinstance(sender, str) or sender not in self.allowed or not isinstance(identifier, str) or not 1 <= len(identifier) <= 256:
            return True
        async with self.locks[sender], self.limiter:
            key, state = self.lease(identifier)
            if state != "new":
                return state == "sent"
            sent = False
            try:
                async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as client:
                    audio = item.get("type") == "audio"
                    text = str(item.get("text", {}).get("body", ""))[:500].strip()
                    if audio and self.audio_key:
                        try:
                            text = await self.media(client, item.get("audio", {}).get("id"))
                        except (ValueError, httpx.HTTPError, KeyError, TypeError):
                            text = ""
                    pair = PAIR.fullmatch(text) if not audio else None
                    if pair:
                        try:
                            await self.session(sender, pair[1].upper(), pair[2])
                            reply = "Synthetic demo access verified. Ask about your queue or describe your symptoms."
                        except ServiceError:
                            reply = "Unable to verify that synthetic receipt or ticket."
                    elif not text:
                        reply = "Please type your message. Use synthetic information only. / कृपया अपना जवाब लिखें।"
                    else:
                        conversation = await self.session(sender)
                        if conversation.turns >= 80:
                            await conversation.flow.tools._client.aclose()
                            self.sessions.pop(sender, None)
                            conversation = await self.session(sender)
                        conversation.turns += 1
                        answer = await conversation.turn(text)
                        label = "Live AI · synthetic" if answer["mode"] == "live" else "Demo Mode · rule-based"
                        reply = f"{label}\n{answer['text']}"
                        if answer.get("access"):
                            access = answer["access"]
                            reply += f"\nKeep this synthetic access token private: {access['token']}"
                        elif answer["status"] == "access_required":
                            reply += "\nFor synthetic data, type VERIFY followed by the receipt or ticket ID and access token."
                    await self.send(client, sender, "text", {"body": reply[:1800]})
                    sent = True
                    if audio and not pair and text:
                        try:
                            await self.speak(client, sender, answer["text"])
                        except (httpx.HTTPError, ValueError, KeyError):
                            pass
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                pass
            finally:
                self.finish(key, sent)
            return sent

    def router(self):
        router = APIRouter()

        @router.get("/whatsapp/webhook")
        async def verify(request: Request):
            q = request.query_params
            given = q.get("hub.verify_token", "")
            if q.get("hub.mode") != "subscribe" or not hmac.compare_digest(given.encode(), self.verify.encode()):
                raise ServiceError(403, "webhook_verification_failed")
            return PlainTextResponse(q.get("hub.challenge", "")[:200])

        @router.post("/whatsapp/webhook")
        async def webhook(request: Request):
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 128000:
                    raise ServiceError(413, "event_too_large")
            signature = "sha256=" + hmac.digest(self.secret.encode(), raw, hashlib.sha256).hex()
            if not hmac.compare_digest(request.headers.get("X-Hub-Signature-256", "").encode(), signature.encode()):
                raise ServiceError(403, "invalid_webhook_signature")
            try:
                decoded = json.loads(raw)
                messages = [
                    item for entry in decoded.get("entry", []) for change in entry.get("changes", [])
                    if change.get("field") == "messages" for value in [change.get("value", {})]
                    if value.get("metadata", {}).get("phone_number_id") == self.phone
                    for item in value.get("messages", [])
                ]
                if len(messages) > 25 or not all(isinstance(item, dict) for item in messages):
                    raise ValueError
            except (ValueError, AttributeError, TypeError):
                raise ServiceError(400, "invalid_webhook_event") from None
            for item in messages:
                if not await self.message(item):
                    raise ServiceError(503, "whatsapp_delivery_retry")
            return {"ok": True}

        return router
