from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clients.gcs_queue_client import GCSQueueClient, GCSQueueError, QueueConflictError
from core import editorial as flow
from core.editorial_http import EditorialHTTP, reconcile
from tools.editorial_tools import EditorialService, download_image, guard_generic
from tools.gcs_temp_storage_tools import upload_temp_image
from tools.chatgpt_file_tools import ChatGPTFile


class Bucket:
    def __init__(self):
        self.values = {}
        self.lock = threading.Lock()
        self.counter = 0

    def blob(self, name, generation=None):
        return Blob(self, name, generation)


class Blob:
    def __init__(self, bucket, name, generation=None):
        self.bucket, self.name, self.generation = bucket, name, generation

    def reload(self):
        with self.bucket.lock:
            if self.name not in self.bucket.values:
                raise NotFound("missing")
            self.generation = self.bucket.values[self.name][0]

    def upload_from_string(self, data, content_type=None, if_generation_match=None):
        with self.bucket.lock:
            previous = self.bucket.values.get(self.name, (0, b""))[0]
            if if_generation_match is not None and previous != if_generation_match:
                raise PreconditionFailed("CAS")
            self.bucket.counter += 1
            self.generation = self.bucket.counter
            self.bucket.values[self.name] = (self.generation, data.encode() if isinstance(data, str) else data)

    def download_as_bytes(self, if_generation_match=None):
        with self.bucket.lock:
            if self.name not in self.bucket.values:
                raise NotFound("missing")
            gen, data = self.bucket.values[self.name]
            if if_generation_match is not None and gen != if_generation_match:
                raise PreconditionFailed("CAS read")
            return data

    def download_as_text(self, **kwargs):
        return self.download_as_bytes(**kwargs).decode()


@pytest.fixture
def queue():
    client = GCSQueueClient("fake")
    bucket = Bucket()
    client._bucket = lambda: bucket
    return client


async def ready(queue, news_id="nvidia", approved=True):
    item = await queue.create_item(news_id, 1, "2026-10-08", "NVIDIA DGX Spark", None, "editor")
    service = EditorialService(queue, {"facebook": object(), "threads": object()}, "https://test.example")
    item = await service.prepare(news_id, item["version"], {"facebook": {"text": "NVIDIA"},
                                                          "threads": {"text": "NVIDIA"}}, "editor")
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(buf, "PNG")
    asset = await queue.store_asset(news_id, buf.getvalue(), "image/png", "https://chatgpt.com/s/nvidia")
    item = await queue.transition(news_id, item["version"],
                                 lambda current: flow.bind(current, current["editorial"]["generation_id"], asset, "visual"))
    if approved:
        item = await queue.transition(news_id, item["version"], lambda current: flow.approve(
            current, current["editorial"]["review_id"], "Dani", "Veo el ordenador NVIDIA DGX Spark",
            True, True, ["facebook", "threads"]))
    return service, item


def test_native_image_and_one_click_publication_summary(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")

    async def scenario():
        service = EditorialService(queue, {c: object() for c in ("wordpress", "facebook", "threads")},
                                   "https://test.example")
        item = await queue.create_item("single", 1, "2026-12-15",
                                       "Texto privado\n\n## Prompt de imagen\nUna hoja verde\n\n## Facebook\nTexto",
                                       None, "editor")
        payloads = {"wordpress": {"title": "Una hoja", "content": "<p>Una hoja</p>"},
                    "facebook": {"text": "Una hoja [WORDPRESS_URL]"},
                    "threads": {"text": "Texto no elegido"}}
        item = await service.prepare("single", item["version"], payloads, "editor", require_visual_prompt=True)
        assert item["editorial"]["visual_prompt"] == "Una hoja verde"
        stream = io.BytesIO()
        Image.new("RGB", (400, 400), "green").save(stream, "PNG")
        data = stream.getvalue()
        file = ChatGPTFile(file_id="file_test", download_url="https://files.oaiusercontent.com/image?sig=private")
        with patch("tools.chatgpt_file_tools._download_file", AsyncMock(return_value=(data, "image/png"))):
            item = await service.bind_chat_image("single", item["version"], item["editorial"]["generation_id"],
                                                 file, "editor")
        assert item["editorial"]["image"]["sha256"] == hashlib.sha256(data).hexdigest()
        assert item["editorial"]["image"]["source_url"] == "ChatGPT Images"
        success = {"wordpress": {"id": 13, "status": "publish", "url": "https://news.example/leaf"},
                   "facebook": {"post_id": "fb-1", "url": "https://social.example/leaf"}}
        async def dispatch(channel, payload, _url):
            if channel == "facebook":
                assert payload["text"] == "Una hoja https://news.example/leaf"
            return {"success": True, "data": success[channel]}
        service._dispatch = AsyncMock(side_effect=dispatch)
        review = await service.review_link("single", publish_on_accept=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(EditorialHTTP(None, service)),
                                     base_url=service.base_url) as browser:
            page = await browser.get(review["review_url"])
            assert page.status_code == 200 and "Aceptar y publicar" in page.text
            assert page.headers["referrer-policy"] == "strict-origin"
            service._dispatch.assert_not_awaited()
            form = {"version": item["version"], "action": "publish_selected", "channel": ["facebook", "wordpress"]}
            assert (await browser.post(review["review_url"], data=form)).status_code == 409
            contradictory = {**form, "channel": ["facebook"]}
            assert (await browser.post(review["review_url"], data=contradictory,
                                       headers={"Origin": service.base_url})).status_code == 409
            response = await browser.post(review["review_url"], data=form, headers={"Origin": service.base_url})
            assert response.status_code == 200, response.text
            assert (await browser.post(review["review_url"], data=form,
                                       headers={"Origin": service.base_url})).status_code == 200
        assert [call.args[0] for call in service._dispatch.await_args_list] == ["wordpress", "facebook"]
        report = await service.publication_status("single", review["review_id"])
        assert report["state"] == "finished"
        assert set(report["published"]) == {"wordpress", "facebook"}
        assert report["unpublished"]["threads"]["payload"] == {"text": "Texto no elegido"}
    asyncio.run(scenario())


def test_one_click_can_publish_an_independent_channel_without_wordpress(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")

    async def scenario():
        service, item = await ready(queue, approved=False)
        item = await queue.transition("nvidia", item["version"], lambda current: flow.begin(current, {
            "wordpress": {"title": "Una hoja", "content": "<p>Una hoja</p>"},
            "facebook": {"text": "Texto independiente"},
        }, "editor"))
        data = io.BytesIO()
        Image.new("RGB", (480, 480), "green").save(data, "PNG")
        e = item["editorial"]
        item = await service.bind_bytes(item, e["generation_id"], data.getvalue(), "fixture", "editor")
        service._dispatch = AsyncMock(return_value={"success": True, "data": {"post_id": "fb-1"}})
        report = await service.accept_and_publish(item, ["facebook"], "Dani", "")
        assert set(report["published"]) == {"facebook"}
        assert report["unpublished"]["wordpress"]["payload"]["title"] == "Una hoja"
        assert [call.args[0] for call in service._dispatch.await_args_list] == ["facebook"]
    asyncio.run(scenario())


@pytest.mark.parametrize("heading", ["Prompt de imagen", "Prompt visual (EN)"])
def test_visual_prompt_uses_only_the_named_section(heading):
    markdown = f'# Noticia\nTexto privado\n\n## {heading}\n```text\nA green leaf\n```\n\n## Facebook\nTexto aparte'
    assert flow.visual_prompt_from_news(markdown) == "A green leaf"


def test_inline_state_observes_legacy_approval_without_publishing(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")

    async def scenario():
        service, item = await ready(queue, approved=False)
        service._dispatch = AsyncMock()
        link = await service.review_link("nvidia")
        review_id = link["review_id"]
        condition = await service.review_state("nvidia", review_id)
        assert not condition["approved"]
        assert condition["image"]["sha256"] == item["editorial"]["image"]["sha256"]
        with pytest.raises(flow.EditorialError, match="revisión cambió"):
            await service.review_state("nvidia", "stale")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(EditorialHTTP(None, service)),
                                     base_url=service.base_url) as browser:
            response = await browser.get(link["review_url"], params={"channel": "threads"})
            assert 'value="threads" checked' in response.text
            assert 'value="facebook" checked' not in response.text
            preview = await browser.get(condition["image"]["url"])
            assert hashlib.sha256(preview.content).hexdigest() == condition["image"]["sha256"]
            response = await browser.post(link["review_url"], data={
                "version": item["version"], "action": "approve", "channel": "threads"})
            assert response.status_code == 200
        after = await service.review_state("nvidia", review_id)
        assert after["approved"] and after["authorized_channels"] == ["threads"]
        service._dispatch.assert_not_awaited()
    asyncio.run(scenario())


def test_two_concurrent_agents_make_only_one_external_call(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, _ = await ready(queue)
        calls = []
        async def dispatch(*args):
            calls.append(args)
            await asyncio.sleep(.02)
            return {"success": True, "data": {"post_id": "123"}}
        service._dispatch = dispatch
        results = await asyncio.gather(*(service.publish("nvidia", 1, 1, "facebook", "agent")
                                         for _ in range(2)), return_exceptions=True)
        assert len(calls) == 1
        assert sum(isinstance(r, Exception) for r in results) == 1
        assert (await queue.get_item("nvidia"))["canales"]["facebook"]["id"] == "123"
    asyncio.run(scenario())


def test_gcs_cas_rejects_same_generation_and_preserves_hash(queue):
    async def scenario():
        _, item = await ready(queue)
        await queue.transition("nvidia", item["version"], lambda i: i.update(notas="first"))
        with pytest.raises(QueueConflictError):
            await queue.transition("nvidia", item["version"], lambda i: i.update(notas="second"))
        assert (await queue.get_item("nvidia"))["notas"] == "first"
    asyncio.run(scenario())


def test_kolibri_bytes_cannot_be_reused_for_other_news(queue):
    async def scenario():
        await queue.store_asset("kolibri", b"same-real-bytes", "image/png", "https://chatgpt.com/s/a")
        with pytest.raises(GCSQueueError, match="otra noticia"):
            await queue.store_asset("nvidia", b"same-real-bytes", "image/png", "https://chatgpt.com/s/b")
    asyncio.run(scenario())


def test_changed_asset_bytes_block_publish(queue):
    async def scenario():
        service, item = await ready(queue)
        asset = item["editorial"]["image"]
        queue._bucket().values[asset["object_name"]] = (asset["generation"], b"wrong-image")
        service._dispatch = AsyncMock()
        with pytest.raises(GCSQueueError, match="Hash"):
            await service.publish("nvidia", 1, 1, "facebook", "agent")
        service._dispatch.assert_not_called()
    asyncio.run(scenario())


def test_share_import_accepts_original_and_rejects_unfurl_before_downloading_it():
    prefix = "https://chatgpt.com/backend-api/estuary/public_content/enc/"
    direct = prefix + base64.urlsafe_b64encode(json.dumps({"id": "m_abc/file_xyz"}).encode()).decode()
    unfurl = prefix + base64.urlsafe_b64encode(json.dumps({"id": "m_abc:sediment://file_xyz#unfurl"}).encode()).decode()
    buffer = io.BytesIO()
    Image.new("RGB", (480, 480), "blue").save(buffer, "PNG")
    original = buffer.getvalue()
    calls = []

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if url == direct:
            return httpx.Response(200, content=original, headers={"content-type": "image/png"})
        if url.endswith("/original"):
            return httpx.Response(200, text=f'<img src="{unfurl}"><img src="{direct}">',
                                  headers={"content-type": "text/html"})
        if url.endswith("/preview"):
            return httpx.Response(200, text=f'<img src="{unfurl}">',
                                  headers={"content-type": "text/html"})
        raise AssertionError("El importador intentó descargar un recurso inesperado.")

    async def scenario():
        client = AsyncMock()
        client.upload_temp_image.return_value = {"size_bytes": len(original)}
        real_async_client = httpx.AsyncClient
        with patch("httpx.AsyncClient", side_effect=lambda **opts: real_async_client(
            transport=httpx.MockTransport(handler), **opts
        )):
            assert await download_image("https://chatgpt.com/s/original") == (original, "image/png")
            with pytest.raises(flow.EditorialError, match="vista previa"):
                await download_image("https://chatgpt.com/s/preview")
            with pytest.raises(flow.EditorialError, match="vista previa"):
                await download_image(unfurl)
            assert (await upload_temp_image(client, image_url="https://chatgpt.com/s/original"))["success"]
            rejected = await upload_temp_image(client, image_url="https://chatgpt.com/s/preview")
            assert not rejected["success"] and "vista previa" in rejected["error"]
        assert unfurl not in calls
        client.upload_temp_image.assert_awaited_once()
        assert client.upload_temp_image.call_args.args[0] == original
    asyncio.run(scenario())


def test_browser_and_publish_receive_identical_approved_variant_and_text(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")

    async def scenario():
        service = EditorialService(queue, {"facebook": object(), "instagram": object()}, "https://test.example")
        item = await queue.create_item("variant", 1, "2026-10-08", "Texto original", None, "editor")
        item = await service.prepare("variant", item["version"], {
            "instagram": {"text": "**Texto** con [enlace](https://site.test/a)"},
            "facebook": {"text": "**Texto**"},
        }, "editor")
        buffer = io.BytesIO()
        Image.new("RGB", (800, 800), "teal").save(buffer, "PNG")
        original = buffer.getvalue()
        item = await service.bind_bytes(item, item["editorial"]["generation_id"], original, "generated:test", "editor")
        asset = item["editorial"]["image"]
        jpeg = asset["variants"]["instagram"]
        app = EditorialHTTP(None, service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=service.base_url) as browser:
            link = (await service.review_link("variant"))["review_url"]
            preview = await browser.get(link)
            assert preview.status_code == 200 and service.asset_url(item, "instagram") in preview.text
            assert "Texto con enlace (https://site.test/a)" in preview.text
            assert "**Texto**" not in preview.text
            reviewed_jpeg = await browser.get(service.asset_url(item, "instagram"))
            assert reviewed_jpeg.headers["content-type"] == "image/jpeg"
            assert hashlib.sha256(reviewed_jpeg.content).hexdigest() == jpeg["sha256"]
            assert (await browser.get(service.asset_url(item, "facebook"))).content == original
            approved = await browser.post(link, data={"action": "approve", "version": item["version"],
                                                       "channel": ["facebook", "instagram"]})
            assert approved.status_code == 200
            queue.list_items = AsyncMock(return_value=[{"id": "variant"}])
            await guard_generic(queue, True, "Texto personal")
            with pytest.raises(flow.EditorialError, match="Contenido de cola"):
                await guard_generic(queue, True, "**Texto**")

            async def dispatch(channel, payload, url):
                assert channel == "instagram"
                assert payload["text"] == "Texto con enlace (https://site.test/a)"
                assert (await browser.get(url)).content == reviewed_jpeg.content
                return {"success": True, "data": {"media_id": "mock-instagram"}}

            service._dispatch = AsyncMock(side_effect=dispatch)
            await service.publish("variant", 1, 1, "instagram", "agent")
            service._dispatch.assert_awaited_once()
            with pytest.raises(flow.EditorialError, match="ya publicado"):
                await service.publish("variant", 1, 1, "instagram", "agent")
            assert "facebook" not in (await queue.get_item("variant"))["editorial"]["attempts"]
            queue._bucket().values[jpeg["object_name"]] = (jpeg["generation"], b"corrupted")
            assert (await browser.get(service.asset_url(item, "instagram"))).status_code == 409
            assert (await browser.get(service.asset_url(item, "facebook"))).content == original
    asyncio.run(scenario())


def test_unsupported_vertical_disables_only_instagram_approval(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")

    async def scenario():
        service = EditorialService(queue, {"facebook": object(), "instagram": object()}, "https://test.example")
        item = await queue.create_item("vertical", 1, "2026-10-08", "Texto original", None, "editor")
        item = await service.prepare("vertical", item["version"],
                                     {channel: {"text": "Texto"} for channel in service.context}, "editor")
        buffer = io.BytesIO()
        Image.new("RGB", (450, 800), "gold").save(buffer, "PNG")
        item = await service.bind_bytes(item, item["editorial"]["generation_id"],
                                        buffer.getvalue(), "generated:test", "editor")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(EditorialHTTP(None, service)),
                                     base_url=service.base_url) as browser:
            link = (await service.review_link("vertical"))["review_url"]
            assert 'value="instagram" disabled' in (await browser.get(link)).text
            for channels, status in ((["instagram"], 409), (["facebook"], 200)):
                response = await browser.post(link, data={"action": "approve", "version": item["version"],
                                                          "channel": channels})
                assert response.status_code == status
    asyncio.run(scenario())


def test_historical_approval_dispatches_original_payload_without_renormalizing(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")

    async def scenario():
        service, item = await ready(queue, approved=False)

        def historical_approval(current):
            e = current["editorial"]
            e["payloads"]["facebook"]["text"] = "**NVIDIA**"
            e["payload_hash"] = flow.digest(e["payloads"])
            flow.approve(current, e["review_id"], "Dani", "", True, True, ["facebook"])

        legacy = await queue.transition("nvidia", item["version"], historical_approval)
        service._dispatch = AsyncMock(return_value={"success": True, "data": {"post_id": "mock-facebook"}})
        await service.publish("nvidia", 1, 1, "facebook", "agent")
        service._dispatch.assert_awaited_once()
        assert service._dispatch.call_args.args[1] == {"text": "**NVIDIA**"}
        persisted = await queue.get_item("nvidia")
        assert persisted["editorial"]["approval"]["snapshot"] == legacy["editorial"]["approval"]["snapshot"]
    asyncio.run(scenario())


def test_updates_invalidate_approval_and_cannot_forge_publication(queue):
    async def scenario():
        service, item = await ready(queue)
        updated = await queue.update_item("nvidia", item["version"], "editor", contenido_markdown="Claude")
        assert updated["news_revision"] == 2
        assert updated["editorial"]["approval"] is None
        with pytest.raises(flow.EditorialError):
            await service.publish("nvidia", 1, 1, "facebook", "agent")
        with pytest.raises(GCSQueueError):
            await queue.update_item("nvidia", updated["version"], "agent", estado="publicada")
    asyncio.run(scenario())


def test_uncertain_blocks_edits_and_requires_human_reconciliation(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, _ = await ready(queue)
        service._dispatch = AsyncMock(side_effect=TimeoutError())
        result = await service.publish("nvidia", 1, 1, "facebook", "agent")
        assert result["attempt"]["state"] == "uncertain"
        current = await queue.get_item("nvidia")
        with pytest.raises(flow.EditorialError):
            await queue.update_item("nvidia", current["version"], "agent", contenido_markdown="changed")
        with pytest.raises(flow.EditorialError):
            await service.publish("nvidia", 1, 1, "facebook", "agent")
        service._dispatch.assert_awaited_once()
        reconciled = await queue.transition("nvidia", current["version"], lambda i: reconcile(i, "facebook", "Dani",
            "Comprobado personalmente en Facebook, ID 123", True, "123", "https://facebook.com/123"))
        assert reconciled["canales"]["facebook"]["id"] == "123"
    asyncio.run(scenario())


def test_inaccessible_chatgpt_url_blocks_binding(queue):
    async def scenario():
        service, item = await ready(queue, approved=False)
        with patch("tools.editorial_tools.download_image", AsyncMock(side_effect=ValueError("403"))):
            with pytest.raises(ValueError):
                await service.bind("nvidia", item["version"], item["editorial"]["generation_id"],
                                   "https://chatgpt.com/s/unavailable", "agent")
        assert (await queue.get_item("nvidia"))["editorial"]["approval"] is None
    asyncio.run(scenario())


def test_ambiguous_today_and_published_news_stop(queue):
    async def scenario():
        service = EditorialService(queue)
        queue.list_items = AsyncMock(return_value=[{"id": "a", "fecha_prevista": "2026-10-08"},
                                                  {"id": "b", "fecha_prevista": "2026-10-08"}])
        with pytest.raises(flow.EditorialError, match="inequívoca"):
            await service.resolve("2026-10-08")
    asyncio.run(scenario())


def test_generic_unrelated_still_works_and_known_editorial_rejected(queue):
    async def scenario():
        _, item = await ready(queue)
        queue.list_items = AsyncMock(return_value=[{"id": "nvidia"}])
        await guard_generic(queue, True, "Una publicación personal ajena a la cola")
        await guard_generic(None, False, "anything")
        with pytest.raises(flow.EditorialError):
            await guard_generic(queue, False, "anything")
        with pytest.raises(flow.EditorialError):
            await guard_generic(queue, True, "NVIDIA")
        with pytest.raises(flow.EditorialError):
            await guard_generic(queue, True, "other", item["editorial"]["image"]["source_url"])
    asyncio.run(scenario())


def test_human_page_requires_visual_and_publication_confirmation(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, item = await ready(queue, approved=False)
        link = (await service.review_link("nvidia"))["review_url"]
        app = EditorialHTTP(None, service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test.example") as client:
            page = await client.get(link)
            assert page.status_code == 200
            for channel in ("facebook", "threads"):
                assert f'name="channel" value="{channel}" checked'.encode() in page.content
            assert b'name="actor" placeholder="Tu nombre (opcional)"' in page.content
            assert b'name="observation"' in page.content
            assert b'name="viewport"' in page.content and b"prefers-color-scheme:dark" in page.content
            assert b'name="actor" placeholder="Tu nombre" required' not in page.content
            assert b'name="observation" required' not in page.content
            incomplete = await client.post(link, data={"version": item["version"], "actor": "Dani"})
            assert incomplete.status_code == 409
            assert (await service.queue.get_item("nvidia"))["editorial"]["approval"] is None
            accepted = await client.post(link, data={"version": item["version"], "semantic_match": "yes",
                "authorized": "yes", "channel": ["facebook", "threads"]})
            assert accepted.status_code == 200
            approved = (await service.queue.get_item("nvidia"))["editorial"]["approval"]
            assert approved["channels"] == ["facebook", "threads"]
            assert approved["actor"] == "Aprobación desde revisión web"
            assert approved["visual_observation"] == ""
            assert "vuelve al chat".encode() in accepted.content.lower()
            assert (await client.post(link, data={"version": item["version"]})).status_code == 409
            assert (await client.get(service.asset_url(item))).content.startswith(b"\x89PNG")
    asyncio.run(scenario())


def test_single_approve_button_is_enough(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, item = await ready(queue, approved=False)
        link = (await service.review_link("nvidia"))["review_url"]
        app = EditorialHTTP(None, service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test.example") as client:
            page = await client.get(link)
            assert b'name="action" value="approve"' in page.content
            assert b'name="semantic_match"' not in page.content and b'name="authorized"' not in page.content
            accepted = await client.post(link, data={"version": item["version"], "action": "approve",
                                                     "channel": ["threads"]})
            assert accepted.status_code == 200 and b"Threads" in accepted.content
        approval = (await service.queue.get_item("nvidia"))["editorial"]["approval"]
        assert approval["channels"] == ["threads"] and approval["publication_authorized"] is True
    asyncio.run(scenario())


def test_reconcile_several_channels_in_one_form_submission(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, _ = await ready(queue)
        service._dispatch = AsyncMock(side_effect=TimeoutError())
        await service.publish("nvidia", 1, 1, "facebook", "agent")
        await service.publish("nvidia", 1, 1, "threads", "agent")
        item = await queue.get_item("nvidia")
        link = (await service.review_link("nvidia"))["review_url"]
        app = EditorialHTTP(None, service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test.example") as client:
            page = await client.get(link)
            assert b"Conciliar canales" in page.content and b'name="outcome_facebook"' in page.content
            assert "La aprobación sigue vigente".encode() in page.content  # no approve button while locked
            saved = await client.post(link, data={
                "version": item["version"], "action": "reconcile",
                "outcome_facebook": "absent", "url_facebook": "",
                "outcome_threads": "published", "url_threads": "https://www.threads.com/@dani/post/DeeBgWjDBJe"})
            assert saved.status_code == 200, saved.text
        item = await queue.get_item("nvidia")
        assert "facebook" not in item["editorial"]["attempts"]  # released for a new attempt
        assert item["canales"]["threads"]["id"] == "DeeBgWjDBJe"
        assert len(item["reconciliations"]) == 2
    asyncio.run(scenario())


def test_reconcile_tool_records_external_publication_and_closes_news(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, _ = await ready(queue)
        service._dispatch = AsyncMock(return_value={"success": True, "data": {"post_id": "fb-1"}})
        await service.publish("nvidia", 1, 1, "facebook", "agent")
        # Threads was never attempted by the server (published by hand): only the URL is needed.
        result = await service.reconcile("nvidia", [
            {"channel": "threads", "outcome": "published", "url": "https://www.threads.com/@dani/post/ABC123"}], "")
        assert result["canales"]["threads"]["id"] == "ABC123"
        assert result["estado"] == "publicada"
        with pytest.raises(flow.EditorialError):
            await service.reconcile("nvidia", [{"channel": "threads", "outcome": "published",
                                                "url": "https://x"}], "agent")
    asyncio.run(scenario())


def test_reconcile_requires_https_url_and_existing_attempt_for_absent(queue):
    async def scenario():
        service, _ = await ready(queue)
        with pytest.raises(flow.EditorialError, match="URL"):
            await service.reconcile("nvidia", [{"channel": "facebook", "outcome": "published", "url": ""}], "a")
        with pytest.raises(flow.EditorialError, match="intento"):
            await service.reconcile("nvidia", [{"channel": "facebook", "outcome": "absent"}], "a")
        with pytest.raises(flow.EditorialError):
            await service.reconcile("nvidia", [], "a")
        assert "reconciliations" not in await queue.get_item("nvidia")
    asyncio.run(scenario())


def test_external_id_derived_from_permalinks():
    from core.editorial_http import derive_external_id
    assert derive_external_id("x", "https://x.com/EseDeTe/status/2110291835042287662") == "2110291835042287662"
    assert derive_external_id("threads", "https://www.threads.com/@d/post/DeeBgWjDBJe") == "DeeBgWjDBJe"
    assert derive_external_id("linkedin", "https://es.linkedin.com/posts/s_gemini-activity-7515746204731826178-7c-1"
                              ) == "urn:li:activity:7515746204731826178"
    assert derive_external_id("facebook", "https://facebook.com/p/1") == "https://facebook.com/p/1"


def test_local_or_untrusted_source_rejected_without_request():
    async def scenario():
        for url in ("http://127.0.0.1/image", "https://evil.example/image", "https://chatgpt.com@127.0.0.1/x"):
            with pytest.raises(flow.EditorialError):
                await download_image(url)
    asyncio.run(scenario())

def test_bind_own_temp_image_to_news(queue, monkeypatch):
    from core.temp_image_tokens import mint
    import time
    monkeypatch.setenv('MCP_AUTH_TOKEN', 'test-key')
    async def scenario():
        item = await queue.create_item('local-image', 1, '2026-10-27', 'OpenAI Google Cloud', None, 'editor')
        buf = io.BytesIO()
        Image.new('RGB', (8, 8), 'blue').save(buf, 'JPEG')
        temp = AsyncMock()
        temp.download_temp_image.return_value = (buf.getvalue(), 'image/jpeg')
        service = EditorialService(queue, {'gcs_temp_storage': temp}, 'https://test.example')
        item = await service.prepare(item['id'], item['version'], {'facebook': {'text': 'OpenAI Google Cloud'}}, 'editor')
        url = 'https://test.example/temp-image/' + mint('tmp/local.jpg', int(time.time()) + 600)
        bound = await service.bind(item['id'], item['version'], item['editorial']['generation_id'], url, 'editor')
        temp.download_temp_image.assert_awaited_once_with('tmp/local.jpg')
        assert bound['editorial']['image']['sha256'] == flow.hashlib.sha256(buf.getvalue()).hexdigest()
        assert bound['editorial']['approval'] is None
    asyncio.run(scenario())

@pytest.mark.parametrize('kind', ['expired', 'tampered', 'chunks', 'other-origin', 'query', 'not-image'])
def test_temp_image_binding_rejects_invalid_sources(monkeypatch, kind):
    from core.temp_image_tokens import mint
    import time
    monkeypatch.setenv('MCP_AUTH_TOKEN', 'test-key')
    async def scenario():
        temp = AsyncMock()
        temp.download_temp_image.return_value = (b'not an image', 'image/jpeg')
        service = EditorialService(None, {'gcs_temp_storage': temp}, 'https://test.example')
        name = 'tmp/_chunks/upload/000000' if kind == 'chunks' else 'tmp/local.jpg'
        token = mint(name, int(time.time()) + (-10 if kind == 'expired' else 600))
        if kind == 'tampered': token = token.split('.')[0] + '.invalid'
        origin = 'https://evil.example' if kind == 'other-origin' else 'https://test.example'
        url = origin + '/temp-image/' + token + ('?x=1' if kind == 'query' else '')
        with pytest.raises(Exception):
            await service._download_bound_image(url)
        if kind != 'not-image': temp.download_temp_image.assert_not_awaited()
    asyncio.run(scenario())

@pytest.mark.parametrize('url', ['https://other.example/image.jpg', 'https://chatgpt.com.evil.example/image.jpg'])
def test_image_origin_error_lists_allowed_sources_without_fetching(url):
    async def scenario():
        service = EditorialService(None, base_url='https://test.example')
        with patch('tools.editorial_tools.httpx.AsyncClient') as http:
            with pytest.raises(flow.EditorialError) as error:
                await service._download_bound_image(url)
            message = str(error.value)
            for expected in ('Imagen bloqueada', 'chatgpt.com', 'oaiusercontent.com', 'wordpress.com',
                             'wp.com', 'subdominios', 'https://test.example/temp-image/', 'firmados', 'adjunta'):
                assert expected in message
            http.assert_not_called()
    asyncio.run(scenario())


@pytest.mark.parametrize("uncertain", [False, True])
def test_manual_publication_without_url_is_audited_and_closes_news(queue, monkeypatch, uncertain):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, _ = await ready(queue)
        await service.reconcile("nvidia", [{"channel": "facebook", "outcome": "published",
                                          "url": "https://facebook.com/posts/fb-1"}], "agent")
        before = await queue.get_item("nvidia")
        if uncertain:
            service._dispatch = AsyncMock(side_effect=TimeoutError())
            await service.publish("nvidia", 1, 1, "threads", "agent")
        service._dispatch = AsyncMock(side_effect=AssertionError("Reconciliation must not publish"))
        result = await service.reconcile("nvidia", [{
            "channel": "threads", "outcome": "published_manual", "confirmed_by": "Danilo",
            "evidence": "Lo publiqué a mano; confirmo expresamente que está publicado."}], "codex")
        assert result["estado"] == "publicada"
        assert result["canales"]["facebook"] == before["canales"]["facebook"]
        channel = result["canales"]["threads"]
        assert channel["estado"] == "publicado"
        assert channel["id"] is None and channel["url"] is None
        assert channel["publication_method"] == "manual"
        assert channel["verification"] == "user_confirmation"
        assert channel["confirmed_by"] == "Danilo" and channel["recorded_by"] == "codex"
        assert channel["evidence"].startswith("Lo publiqué a mano") and channel["confirmed_at"]
        saved = await queue.get_item("nvidia")
        receipt = saved["reconciliations"][-1]
        assert receipt["confirmed_by"] == "Danilo" and receipt["actor"] == "codex"
        assert receipt["method"] == "manual_user" and receipt["at"]
        attempt = saved["editorial"]["attempts"]["threads"]
        assert attempt["state"] == "confirmed"
        assert attempt["result"]["data"]["manual_confirmation"] == receipt
        assert bool(receipt["attempt"]) == uncertain
        with pytest.raises(flow.EditorialError):
            await service.reconcile("nvidia", [{"channel": "threads", "outcome": "published_manual",
                "confirmed_by": "Danilo", "evidence": "Confirmado"}], "codex")
    asyncio.run(scenario())


@pytest.mark.parametrize("changes", [
    {"confirmed_by": ""}, {"confirmed_by": "   "}, {"evidence": ""}, {"evidence": "   "},
    {"url": "http://threads.com/@d/post/ABC"},
    {"channel": "unprepared"},
])
def test_invalid_manual_confirmation_is_atomic(queue, changes):
    async def scenario():
        service, _ = await ready(queue)
        before = await queue.get_item("nvidia")
        entry = {"channel": "threads", "outcome": "published_manual", "confirmed_by": "Danilo",
                 "evidence": "Confirmo publicación manual", **changes}
        with pytest.raises(flow.EditorialError):
            await service.reconcile("nvidia", [
                {"channel": "facebook", "outcome": "published", "url": "https://facebook.com/posts/1"},
                entry], "codex")
        assert await queue.get_item("nvidia") == before
    asyncio.run(scenario())


def test_review_form_accepts_explicit_manual_publication_without_url(queue, monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-key")
    async def scenario():
        service, item = await ready(queue)
        link = (await service.review_link("nvidia"))["review_url"]
        app = EditorialHTTP(None, service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test.example") as client:
            response = await client.post(link, data={
                "version": item["version"], "action": "reconcile", "outcome_threads": "published_manual",
                "confirmed_by": "Danilo", "evidence": "Confirmo que lo publiqué a mano"})
            assert response.status_code == 200, response.text
        saved = await queue.get_item("nvidia")
        assert saved["canales"]["threads"]["confirmed_by"] == "Danilo"
        assert saved["canales"]["threads"]["id"] is None
        assert saved["canales"].get("facebook", {}).get("estado") != "publicado"
        assert saved["estado"] != "publicada"
    asyncio.run(scenario())


def test_manual_publication_preserves_optional_permalink(queue):
    async def scenario():
        service, _ = await ready(queue)
        result = await service.reconcile("nvidia", [{
            "channel": "threads", "outcome": "published_manual", "confirmed_by": "Danilo",
            "evidence": "I confirm I published it manually", "url": "https://www.threads.com/@d/post/ABC"}], "codex")
        channel = result["canales"]["threads"]
        assert channel["id"] == "ABC" and channel["url"] == "https://www.threads.com/@d/post/ABC"
        assert channel["verification"] == "user_confirmation"
        from core.editorial_http import render_review
        saved = await queue.get_item("nvidia")
        document = render_review(saved, "https://test.example/asset").decode()
        from html.parser import HTMLParser
        class Inputs(HTMLParser):
            def __init__(self):
                super().__init__()
                self.inputs = []
            def handle_starttag(self, tag, attrs):
                if tag == "input":
                    self.inputs.append(dict(attrs))
        parsed = Inputs()
        parsed.feed(document)
        control = next(i for i in parsed.inputs if i.get("name") == "channel" and i.get("value") == "threads")
        assert "disabled" in control and "checked" not in control
    asyncio.run(scenario())
