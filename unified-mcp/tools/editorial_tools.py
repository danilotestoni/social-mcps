"""Protected editorial workflow; accepts identifiers, never publish-time content."""
from __future__ import annotations

import asyncio
import io
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from PIL import Image

from clients.gcs_queue_client import QueueConflictError
from core import editorial as flow
from core.editorial_images import ImageInputError, prepare_images
from core.logger import get_logger
from core.social_text import LIMITS, normalize_social_text, text_length
from core.temp_image_tokens import mint, verify
from tools.gcs_temp_storage_tools import _pick_estuary_url, _reject_estuary_preview

MAX_BYTES = 12 * 1024 * 1024
_logger = get_logger(__name__)


async def guard_generic(queue, non_editorial, text, image_url=None):
    """Keep generic publishing available, but never infer an exemption for queue work."""
    if queue is None:
        return
    flow.check(non_editorial is True, "Noticias de cola: usa editorial_publish. Para contenido ajeno declara non_editorial=true.")
    normalized = normalize_social_text(text).strip()
    for summary in await queue.list_items():
        item = await queue.get_item(summary["id"])
        e = item.get("editorial", {})
        texts = [item["contenido_markdown"].strip()]
        texts += [p.get("text", p.get("content", "")).strip() for p in e.get("payloads", {}).values()]
        flow.check(item["id"] not in text and item["id"] not in normalized and not any(
            t and (t == text.strip() or normalize_social_text(t).strip() == normalized) for t in texts),
                   "Contenido de cola detectado: usa editorial_publish.")
        if image_url:
            flow.check(image_url != (e.get("image") or {}).get("source_url") and "/editorial-asset/" not in image_url,
                       "Activo editorial: usa editorial_publish.")


async def download_image(url, temp_base_url=""):
    # Deliberately narrow: no internal URLs, credentials, arbitrary redirects or local files.
    allowed = ("chatgpt.com", "oaiusercontent.com", "wordpress.com", "wp.com")
    origin_error = (
        "Imagen bloqueada: origen no permitido o URL no segura. "
        "Solo se permiten imágenes mediante HTTPS de " + ", ".join(allowed) + " (incluidos sus subdominios)"
    )
    if temp_base_url:
        origin_error += "; también enlaces temporales firmados de " + temp_base_url.rstrip("/") + "/temp-image/"
    origin_error += ". Si la imagen procede de otra web, descárgala y adjunta el archivo para subirlo al almacenamiento temporal."
    for _ in range(6):
        try:
            _reject_estuary_preview(url)
        except ValueError as exc:
            raise flow.EditorialError(str(exc)) from exc
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        flow.check(parsed.scheme == "https" and not parsed.username and not parsed.password
                   and parsed.port in (None, 443)
                   and any(host == d or host.endswith("." + d) for d in allowed),
                   origin_error)
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            async with client.stream("GET", url) as response:
                if response.is_redirect:
                    from urllib.parse import urljoin
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    flow.check(len(data) <= MAX_BYTES, "Imagen/página demasiado grande.")
                if "text/html" in response.headers.get("content-type", ""):
                    try:
                        candidate = _pick_estuary_url(bytes(data).decode("utf-8", errors="replace"))
                    except ValueError as exc:
                        raise flow.EditorialError(str(exc)) from exc
                    flow.check(candidate is not None, "Enlace compartido sin imagen verificable.")
                    url = candidate
                    continue
                with Image.open(io.BytesIO(data)) as image:
                    flow.check(image.format in ("JPEG", "PNG", "WEBP") and image.width * image.height <= 25_000_000,
                               "Formato/dimensiones no admitidos.")
                    mime = Image.MIME[image.format]
                    image.verify()
                return bytes(data), mime
    raise flow.EditorialError("Demasiadas redirecciones; imagen no verificable.")


class EditorialService:
    def __init__(self, queue, context=None, base_url=""):
        self.queue = queue
        self.context = context or {}
        self.base_url = base_url.rstrip("/")

    async def resolve(self, fecha_prevista=None, news_id=None):
        if news_id:
            item = await self.queue.get_item(news_id)
        else:
            flow.check(bool(fecha_prevista), "Indica fecha local explícita YYYY-MM-DD o news_id.")
            candidates = [x for x in await self.queue.list_items() if x.get("fecha_prevista") == fecha_prevista]
            flow.check(len(candidates) == 1, "Fecha sin noticia inequívoca; solicita aclaración.")
            item = await self.queue.get_item(candidates[0]["id"])
        flow.active(item)
        return item

    async def prepare(self, news_id, expected_version, payloads, actor, require_visual_prompt=False):
        saved = await self.queue.transition(news_id, expected_version,
                                            lambda item: flow.begin(item, payloads, actor, require_visual_prompt))
        for channel, payload in saved["editorial"]["payloads"].items():
            if channel in LIMITS:
                _logger.info("%s", json.dumps({
                    "event": "editorial_text_prepared", "news_id": news_id, "channel": channel,
                    "changed": payload != payloads[channel], "length": text_length(channel, payload["text"]),
                }))
        return saved

    async def _download_bound_image(self, source_url):
        parsed = urlsplit(source_url)
        base = urlsplit(self.base_url)
        if (base.scheme == parsed.scheme == "https" and parsed.netloc == base.netloc
                and not parsed.username and not parsed.password
                and parsed.path.startswith("/temp-image/")):
            flow.check(not parsed.query and not parsed.fragment, "URL temporal incorrecta.")
            token = parsed.path.removeprefix("/temp-image/")
            object_name = verify(token)
            flow.check(object_name.startswith("tmp/") and not object_name.startswith("tmp/_chunks/"),
                       "Activo temporal incorrecto.")
            client = self.context.get("gcs_temp_storage")
            flow.check(client is not None, "Almacenamiento temporal no configurado.")
            data, _ = await client.download_temp_image(object_name)
            flow.check(len(data) <= MAX_BYTES, "Imagen demasiado grande.")
            with Image.open(io.BytesIO(data)) as image:
                flow.check(image.format in ("JPEG", "PNG", "WEBP")
                           and image.width * image.height <= 25_000_000,
                           "Formato/dimensiones no admitidos.")
                mime = Image.MIME[image.format]
                image.verify()
            return data, mime
        return await download_image(source_url, temp_base_url=self.base_url)

    async def _binding_item(self, news_id, expected_version, generation_id):
        # Check identity before making any download/storage side effect.
        item = await self.queue.get_item(news_id)
        flow.active(item)
        flow.check(item["version"] == expected_version, "Versión obsoleta.")
        flow.check(item.get("editorial", {}).get("generation_id") == generation_id, "Generación incorrecta.")
        flow.check(not item["editorial"].get("image"), "La generación ya tiene una imagen vinculada.")
        return item

    async def bind(self, news_id, expected_version, generation_id, source_url, actor):
        item = await self._binding_item(news_id, expected_version, generation_id)
        data, _ = await self._download_bound_image(source_url)
        return await self.bind_bytes(item, generation_id, data, source_url, actor)

    async def bind_chat_image(self, news_id, expected_version, generation_id, file, actor):
        from tools.chatgpt_file_tools import _download_file

        item = await self._binding_item(news_id, expected_version, generation_id)
        flow.check(bool(file.file_id.strip()), "Falta la referencia al original de ChatGPT.")
        try:
            data, _ = await _download_file(file.download_url)
        except ValueError as exc:
            raise flow.EditorialError(str(exc)) from exc
        # A signed attachment URL must not be persisted in the editorial record.
        return await self.bind_bytes(item, generation_id, data, "ChatGPT Images", actor)

    async def bind_bytes(self, item, generation_id, data, source_url, actor):
        news_id = item["id"]
        expected_version = item["version"]
        try:
            original, variants, blocked = await asyncio.to_thread(prepare_images, data, item["editorial"]["payloads"])
        except ImageInputError as exc:
            raise flow.EditorialError(str(exc)) from exc
        asset = await self.queue.store_asset(news_id, original.data, original.mime, source_url)
        asset["dimensions"] = original.size
        replacements = {}
        original_info = original.metadata
        for channel, image in variants.items():
            _logger.info("%s", json.dumps({
                "event": "editorial_image_prepared", "news_id": news_id, "channel": channel,
                "original": original_info, "result": original_info if image is original else image.metadata,
            }))
            if image.data != original.data:
                replacement = await self.queue.store_asset(news_id, image.data, image.mime, source_url)
                replacements[channel] = {**replacement, "dimensions": image.size}
        if replacements:
            asset["variants"] = replacements
        if blocked:
            asset["blocked_channels"] = blocked
            _logger.info("%s", json.dumps({
                "event": "editorial_image_incompatible", "news_id": news_id,
                "channels": sorted(blocked), "original": original_info,
            }))
        if not variants and not blocked:
            _logger.info("%s", json.dumps({
                "event": "editorial_image_prepared", "news_id": news_id, "original": original_info,
            }))
        return await self.queue.transition(news_id, expected_version,
                                           lambda item: flow.bind(item, generation_id, asset, actor))

    async def review_link(self, news_id, publish_on_accept=False):
        item = await self.queue.get_item(news_id)
        flow.active(item)
        e = item.get("editorial", {})
        flow.check(e.get("image") and self.base_url, "Falta imagen/base URL pública.")
        await self.verify_review_assets(e)
        kind = "editorial-publish-review" if publish_on_accept else "editorial-review"
        token = mint(kind + ":" + news_id + ":" + e["review_id"], int(time.time()) + 1800)
        return {"review_url": self.base_url + "/editorial-review/" + token,
                "news_id": news_id, "review_id": e["review_id"],
                "instruction": "El usuario debe abrir el enlace, inspeccionar la imagen y autorizar. "
                               "Los agentes nunca rellenan ni envían este formulario."}

    async def review_state(self, news_id, review_id):
        item = await self.queue.get_item(news_id)
        editorial = item.get("editorial", {})
        flow.check(editorial.get("review_id") == review_id and editorial.get("image"),
                   "La revisión cambió. Solicita otra en el chat.")
        flow.check(item.get("estado") != "descartada", "La noticia está descartada.")
        await self.verify_review_assets(editorial)
        image = editorial["image"]
        approval = editorial.get("approval") or {}
        approved = (approval.get("snapshot") == flow.snapshot(editorial)
                    and editorial["payload_hash"] == flow.digest(editorial["payloads"])
                    and editorial["content_hash"] == flow.content_hash(item)
                    and approval.get("semantic_match") is True
                    and approval.get("publication_authorized") is True)
        def asset_data(asset, channel=None):
            return {"url": self.asset_url(item, channel), "dimensions": asset.get("dimensions"),
                    "format": asset.get("mime_type"), "sha256": asset["sha256"]}
        return {
            "news_id": news_id, "review_id": review_id, "date": item.get("fecha_prevista"),
            "title": editorial["payloads"].get("wordpress", {}).get("title") or news_id,
            "summary": item["contenido_markdown"].split("\n\n", 1)[0][:700],
            "news_revision": editorial["news_revision"], "image_revision": editorial["image_revision"],
            "approved": approved, "authorized_channels": approval.get("channels", []) if approved else [],
            "image": asset_data(image),
            "variants": {channel: asset_data(asset, channel)
                         for channel, asset in image.get("variants", {}).items()},
            "blocked_channels": image.get("blocked_channels", {}),
            **{key: value for key, value in self.publication_summary(item).items()
               if key in ("published", "unpublished")},
        }

    async def reconcile(self, news_id, results, actor):
        from core.editorial_http import reconcile_many
        item = await self.queue.get_item(news_id)
        flow.active(item)
        saved = await self.queue.transition(news_id, item["version"],
                                            lambda current: reconcile_many(current, results, actor))
        return {"estado": saved.get("estado"), "canales": saved.get("canales"),
                "reconciled": [entry.get("channel") for entry in results]}

    async def verify_review_assets(self, editorial, channels=None):
        image = editorial["image"]
        assets = [image] + [asset for channel, asset in image.get("variants", {}).items()
                            if channels is None or channel in channels]
        for asset in assets:
            await self.queue.read_asset(asset)

    async def accept_and_publish(self, item, channels, actor, observation):
        news_id = item["id"]
        e = item["editorial"]
        flow.check(all(c in self.context for c in channels), "Hay un canal elegido que no está disponible.")
        wp = item.get("canales", {}).get("wordpress", {})
        if "wordpress" not in channels and wp.get("estado") != "publicado":
            dependent = [c for c in channels if "[WORDPRESS_URL]" in e["payloads"].get(c, {}).get("text", "")]
            flow.check(not dependent, "Selecciona WordPress o desmarca los canales que enlazan al artículo.")
        await self.verify_review_assets(e, channels)

        def accept(current):
            flow.check(not current["editorial"].get("publication_job"),
                       "Esta revisión ya fue aceptada. Consulta el resultado.")
            flow.approve(current, e["review_id"], actor, observation, True, True, channels)
            current["editorial"]["publication_job"] = {"state": "running", "started_at": flow.now(), "errors": {}}

        await self.queue.transition(news_id, item["version"], accept)
        errors = {}
        for channel in sorted(channels, key=lambda channel: channel != "wordpress"):
            try:
                await self.publish(news_id, e["news_revision"], e["image_revision"], channel, actor)
            except flow.EditorialError as exc:
                errors[channel] = str(exc)
            except Exception:
                errors[channel] = "No se pudo confirmar el resultado. Comprueba el estado antes de reintentar."

        def finish(current):
            editor = current["editorial"]
            flow.check(editor["review_id"] == e["review_id"], "La revisión cambió durante la publicación.")
            editor["publication_job"].update(state="finished", errors=errors, finished_at=flow.now())

        for _ in range(5):
            current = await self.queue.get_item(news_id)
            try:
                return self.publication_summary(await self.queue.transition(news_id, current["version"], finish))
            except QueueConflictError:
                continue
        return self.publication_summary(await self.queue.get_item(news_id))

    @staticmethod
    def publication_summary(item):
        e = item["editorial"]
        job = e.get("publication_job") or {}
        state = job.get("state", "waiting")
        if state == "running":
            started = datetime.fromisoformat(job["started_at"])
            if (datetime.now(timezone.utc) - started).total_seconds() > 900:
                state = "interrupted"
        chosen = set((e.get("approval") or {}).get("channels", []))
        published = {}
        remaining = {}
        for channel, payload in e["payloads"].items():
            record = item.get("canales", {}).get(channel, {})
            if record.get("estado") in ("publicado", "publicada"):
                external_id = str(record["id"]) if record.get("id") else None
                url = record.get("url")
                if not url and external_id:
                    if channel == "linkedin" and external_id.startswith(("urn:li:share:", "urn:li:ugcPost:")):
                        url = f"https://www.linkedin.com/feed/update/{external_id}/"
                    elif channel == "facebook":
                        segments = external_id.split("_")
                        if len(segments) == 2 and all(segment.isdecimal() for segment in segments):
                            page, post = segments
                            url = f"https://www.facebook.com/{page}/posts/{post}"
                        elif external_id.isdecimal():
                            url = f"https://www.facebook.com/{external_id}"
                published[channel] = {"url": url, "id": external_id}
                continue
            attempt = e.get("attempts", {}).get(channel, {})
            reason = job.get("errors", {}).get(channel)
            if attempt.get("state") in ("reserved", "uncertain"):
                reason = "Resultado incierto. Comprueba el canal antes de reintentar."
            elif not reason:
                reason = "Pendiente de confirmación." if channel in chosen else "Canal sin autorizar."
            remaining[channel] = {"payload": payload, "reason": reason}
        return {"news_id": item["id"], "state": state,
                "published": published, "unpublished": remaining}

    async def publication_status(self, news_id, review_id):
        item = await self.queue.get_item(news_id)
        flow.check(item.get("editorial", {}).get("review_id") == review_id,
                   "Esta revisión ya no es la vigente.")
        return self.publication_summary(item)

    def asset_url(self, item, channel=None):
        e = item["editorial"]
        asset = flow.image_for_channel(e, channel)
        token = mint("editorial-asset:" + item["id"] + ":" + asset["sha256"], int(time.time()) + 3600)
        return self.base_url + "/editorial-asset/" + token

    async def publish(self, news_id, news_revision, image_revision, channel, actor, dry_run=False):
        item = await self.queue.get_item(news_id)
        flow.validate(item, news_revision, image_revision, channel)
        flow.check(channel in self.context and self.base_url, "Canal/base URL no configurado.")
        payload = dict(item["editorial"]["payloads"][channel])
        if (channel != "wordpress" and not item["editorial"].get("publication_job")
                and "wordpress" in item["editorial"]["payloads"]):
            flow.check(item.get("canales", {}).get("wordpress", {}).get("estado") == "publicado",
                       "Publica y confirma WordPress primero.")
        if any("[WORDPRESS_URL]" in value for value in payload.values()):
            wp = item.get("canales", {}).get("wordpress", {})
            flow.check(wp.get("estado") == "publicado" and wp.get("url", "").startswith("https://"),
                       "Falta URL WordPress confirmada; no se publican placeholders.")
            payload = {key: value.replace("[WORDPRESS_URL]", wp["url"]) for key, value in payload.items()}
        if channel in LIMITS and "dimensions" in item["editorial"]["image"]:
            flow.check(text_length(channel, payload["text"]) <= LIMITS[channel],
                       f"{channel}: el texto con el enlace definitivo supera el límite del canal.")
        await self.queue.read_asset(flow.image_for_channel(item["editorial"], channel))
        if dry_run:
            return {"dry_run": True, "validated": True, "news_id": news_id, "channel": channel}
        def reservation(current):
            flow.reserve(current, news_revision, image_revision, channel, actor)
            current["editorial"]["attempts"][channel]["rendered_payload"] = payload
            current["editorial"]["attempts"][channel]["rendered_payload_hash"] = flow.digest(payload)
        item = await self.queue.transition(news_id, item["version"], reservation)
        # Any exception/cancellation after reservation is uncertain, never automatically replayed.
        try:
            result = await self._dispatch(channel, payload, self.asset_url(item, channel))
        except Exception:
            result = {"success": False, "error": "API externa incierta; reconciliar manualmente."}
        if channel == "instagram" and result.get("success") and isinstance(result.get("data"), dict):
            receipt = result["data"]
            if receipt.get("media_id") and not receipt.get("permalink"):
                try:
                    media = await asyncio.wait_for(self.context[channel].get_media(10), timeout=5)
                    receipt["permalink"] = next(
                        (post.permalink for post in media if str(post.id) == str(receipt["media_id"])), None,
                    )
                except Exception:
                    pass  # The confirmed media ID is sufficient even when lookup fails.
        for _ in range(5):
            current = await self.queue.get_item(news_id)
            try:
                saved = await self.queue.transition(news_id, current["version"],
                                                    lambda value: flow.finish(value, channel, result))
                return {"attempt": saved["editorial"]["attempts"][channel], "canales": saved["canales"]}
            except QueueConflictError:
                continue
        # Return evidence so an operator can reconcile even if GCS cannot save the receipt.
        return {"reconciliation_required": True, "external_result": result,
                "attempt_key": item["editorial"]["attempts"][channel]["key"]}

    async def _dispatch(self, channel, payload, image_url):
        # Existing clients use connection-only retries on non-idempotent publication calls.
        if channel == "wordpress":
            from tools.wordpress_tools import publish_post
            return await publish_post(self.context[channel], payload["title"], payload["content"], image_url=image_url)
        if channel == "linkedin":
            from tools.linkedin_tools import publish_post
            return await publish_post(self.context[channel], self.context["linkedin_person_urn"], payload["text"], image_url)
        if channel == "x":
            from tools.x_tools import post_to_x
            return await post_to_x(self.context[channel], payload["text"])
        if channel == "threads":
            published = await self.context[channel].publish_thread_details(
                payload["text"], allow_ambiguous_recovery=False)
            return {"success": True, "data": {"thread_id": published.thread_id, "permalink": published.permalink}}
        import importlib
        module = importlib.import_module("tools." + channel + "_tools")
        return await module.publish_post(self.context[channel], payload["text"], image_url)


async def result_of(awaitable):
    try:
        return {"success": True, "data": await awaitable, "error": None}
    except Exception as exc:
        # No response bodies, signed links or platform credentials in failures.
        message = str(exc) if isinstance(exc, (flow.EditorialError, QueueConflictError)) else type(exc).__name__
        return {"success": False, "data": None, "error": message}
