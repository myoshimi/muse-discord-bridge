"""discord_io.avatar: reading the bot's avatar from a file or an URL, and checking it.

The images are synthetic: a magic number and some padding, made here. The URLs are served
by a local aiohttp test server over plain HTTP; ``load_avatar`` itself takes only https.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from muse_discord_bridge.discord_io.avatar import (
    AvatarError,
    download_image,
    load_avatar,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 32


@pytest.mark.parametrize("data", [PNG, JPEG, GIF, WEBP])
async def test_a_file_with_an_image_discord_takes_is_read(tmp_path, data):
    path = tmp_path / "avatar.img"
    path.write_bytes(data)
    assert await load_avatar(str(path)) == data


async def test_a_file_that_is_not_such_an_image_is_refused(tmp_path):
    path = tmp_path / "avatar.png"  # the name does not decide; the bytes do
    path.write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    with pytest.raises(AvatarError, match="not a PNG, JPEG, GIF or WebP"):
        await load_avatar(str(path))


async def test_a_file_over_the_size_limit_is_refused(tmp_path):
    path = tmp_path / "avatar.png"
    path.write_bytes(PNG + b"\x00" * 100)
    with pytest.raises(AvatarError, match="larger than"):
        await load_avatar(str(path), max_bytes=len(PNG))


async def test_a_missing_file_is_an_avatar_error(tmp_path):
    with pytest.raises(AvatarError, match="could not read"):
        await load_avatar(str(tmp_path / "missing.png"))


async def test_load_avatar_takes_only_https_urls():
    with pytest.raises(AvatarError, match="https"):
        await load_avatar("http://images.example.com/bot.png")


@pytest.fixture
async def server() -> AsyncIterator[TestServer]:
    async def image(request: web.Request) -> web.StreamResponse:
        return web.Response(body=PNG, content_type="image/png")

    async def big(request: web.Request) -> web.StreamResponse:
        return web.Response(body=PNG + b"\x00" * 1000, content_type="image/png")

    async def chunked(request: web.Request) -> web.StreamResponse:
        # No Content-Length: the size is only known by reading.
        response = web.StreamResponse()
        response.enable_chunked_encoding()
        await response.prepare(request)
        for _ in range(20):
            await response.write(b"\x00" * 100)
        await response.write_eof()
        return response

    async def missing(request: web.Request) -> web.StreamResponse:
        return web.Response(status=404)

    async def moved(request: web.Request) -> web.StreamResponse:
        # A redirect may lead from https:// to http://: it is not followed at all.
        raise web.HTTPFound("/bot.png?sig=secret-signature")

    app = web.Application()
    app.router.add_get("/bot.png", image)
    app.router.add_get("/big.png", big)
    app.router.add_get("/chunked.png", chunked)
    app.router.add_get("/missing.png", missing)
    app.router.add_get("/moved.png", moved)
    async with TestServer(app) as test_server:
        yield test_server


async def test_an_image_is_downloaded(server):
    assert await download_image(str(server.make_url("/bot.png")), max_bytes=1024) == PNG


@pytest.mark.parametrize("path", ["/big.png", "/chunked.png"])
async def test_a_download_over_the_size_limit_is_refused(server, path):
    with pytest.raises(AvatarError, match="larger than"):
        await download_image(str(server.make_url(path)), max_bytes=500)


async def test_an_error_answer_is_an_avatar_error_without_the_query(server):
    url = str(server.make_url("/missing.png")) + "?sig=secret-signature"
    with pytest.raises(AvatarError, match="HTTP 404") as caught:
        await download_image(url, max_bytes=1024)
    assert "secret" not in str(caught.value)


async def test_a_server_that_cannot_be_reached_is_an_avatar_error_without_the_url(server):
    url = str(server.make_url("/bot.png")) + "?sig=secret-signature"
    await server.close()
    with pytest.raises(AvatarError, match="could not download") as caught:
        await download_image(url, max_bytes=1024)
    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None  # aiohttp's error text carries the URL


async def test_a_stalled_download_times_out(server):
    url = str(server.make_url("/bot.png"))
    with pytest.raises(AvatarError, match="timed out"):
        await download_image(url, max_bytes=1024, timeout_s=0.000001)


async def test_a_redirect_is_not_followed(server):
    # aiohttp follows redirects by default, an https:// URL could then be read over http://.
    with pytest.raises(AvatarError, match="redirect") as caught:
        await download_image(str(server.make_url("/moved.png")), max_bytes=1024)
    assert "302" in str(caught.value)
    assert "secret" not in str(caught.value)  # nor where it leads
