"""A stand-in for the bridge's ``DiscordPort``: Discord as the bridge core sees it.

It records posts and reactions, serves messages to re-read, and can be scripted
to fail or to hold posts back::

    port = FakeDiscordPort()
    port.messages[msg.message_id] = msg                # what fetch_message returns
    port.script_post(DiscordError("503", permanent=False))  # next post raises this
    port.hold_posts()                                  # posts wait until release_posts()
    port.script_typing(DiscordError("403", permanent=True))  # next typing trigger raises
    port.attachments[url] = b"..."                     # what read_attachment returns
    await port.wait_posts(2)                           # at least 2 chunks posted
    port.gone.add(message_id)                          # deleted by a moderator: edits miss it
    port.shown[message_id]                             # what a posted message shows now
    port.script_rename(DiscordError("403", permanent=True))  # next thread rename raises
    await port.wait_renames(1)                         # (thread_id, name) of each rename
    port.script_create_thread(DiscordError("403", permanent=True))  # next thread raises
    port.hold_create_thread()                          # threads wait until released
    await port.wait_created_threads(1)                 # (name, content) of each new thread

IDs are small fake numbers.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from muse_discord_bridge.bridge import DiscordError, NewThread
from muse_discord_bridge.discord_io.models import ForumMessage


@dataclass(frozen=True)
class Post:
    thread_id: int
    content: str
    message_id: int
    nonce: str = field(default="", compare=False)
    username: str | None = field(default=None, compare=False)


class FakeDiscordPort:
    def __init__(self) -> None:
        self.messages: dict[int, ForumMessage] = {}
        self.posts: list[Post] = []
        self.reactions: list[tuple[int, int, str]] = []
        self.fetches: list[int] = []
        self.edits: list[tuple[int, int, str]] = []  # (thread_id, message_id, content)
        self.deletes: list[int] = []
        self.shown: dict[int, str] = {}  # message ID -> what it shows, after edits and deletes
        self.gone: set[int] = set()  # messages someone else deleted
        # read_attachment serves these by URL (an exception is raised instead);
        # an unknown URL is a 404.
        self.attachments: dict[str, bytes | BaseException] = {}
        self.attachment_reads: list[str] = []
        self.nonces: list[str] = []  # of every post attempt, failed ones included
        self._post_script: deque[BaseException] = deque()
        self._fetch_script: deque[BaseException] = deque()
        self._edit_script: deque[BaseException] = deque()
        self._delete_script: deque[BaseException] = deque()
        self._released = asyncio.Event()
        self._released.set()
        self._ids = itertools.count(70000)
        self._changed = asyncio.Condition()
        self.posting = 0  # posts waiting in hold_posts()
        self.typings: list[int] = []  # thread of every typing trigger, failed ones included
        self._typing_script: deque[BaseException] = deque()
        self.renames: list[tuple[int, str]] = []  # (thread_id, name) of each rename that went
        self.rename_attempts = 0  # failed ones included
        self._rename_script: deque[BaseException] = deque()
        self.created_threads: list[tuple[str, str]] = []  # (name, content) of each new thread
        self.created_thread_ids: list[int] = []
        self.create_thread_attempts = 0  # failed ones included
        self._create_thread_script: deque[BaseException] = deque()
        self._create_released = asyncio.Event()
        self._create_released.set()
        self._thread_ids = itertools.count(3000)

    # -- scripting

    def script_post(self, *errors: BaseException) -> None:
        """The next posts raise these, in order (then posts succeed again)."""
        self._post_script.extend(errors)

    def script_fetch(self, *errors: BaseException) -> None:
        self._fetch_script.extend(errors)

    def script_typing(self, *errors: BaseException) -> None:
        self._typing_script.extend(errors)

    def script_edit(self, *errors: BaseException) -> None:
        self._edit_script.extend(errors)

    def script_delete(self, *errors: BaseException) -> None:
        self._delete_script.extend(errors)

    def script_rename(self, *errors: BaseException) -> None:
        self._rename_script.extend(errors)

    def script_create_thread(self, *errors: BaseException) -> None:
        self._create_thread_script.extend(errors)

    def hold_create_thread(self) -> None:
        self._create_released.clear()

    def release_create_thread(self) -> None:
        self._create_released.set()

    def hold_posts(self) -> None:
        self._released.clear()

    def release_posts(self) -> None:
        self._released.set()

    # -- DiscordPort

    async def fetch_message(self, thread_id: int, message_id: int) -> ForumMessage | None:
        self.fetches.append(message_id)
        if self._fetch_script:
            raise self._fetch_script.popleft()
        return self.messages.get(message_id)

    async def post(
        self, thread_id: int, content: str, *, nonce: str, username: str | None = None
    ) -> int:
        self.nonces.append(nonce)
        self.posting += 1
        await self._notify()
        try:
            await self._released.wait()
        finally:
            self.posting -= 1
        if self._post_script:
            raise self._post_script.popleft()
        message_id = next(self._ids)
        self.posts.append(Post(thread_id, content, message_id, nonce, username))
        self.shown[message_id] = content
        await self._notify()
        return message_id

    async def edit_message(self, thread_id: int, message_id: int, content: str) -> bool:
        if self._edit_script:
            raise self._edit_script.popleft()
        if message_id in self.gone or message_id not in self.shown:
            return False
        self.edits.append((thread_id, message_id, content))
        self.shown[message_id] = content
        await self._notify()
        return True

    async def delete_message(self, thread_id: int, message_id: int) -> None:
        if self._delete_script:
            raise self._delete_script.popleft()
        self.deletes.append(message_id)
        self.shown.pop(message_id, None)
        await self._notify()

    async def add_reaction(self, thread_id: int, message_id: int, emoji: str) -> None:
        self.reactions.append((thread_id, message_id, emoji))
        await self._notify()

    async def typing(self, thread_id: int) -> None:
        self.typings.append(thread_id)
        await self._notify()
        if self._typing_script:
            raise self._typing_script.popleft()

    async def read_attachment(self, url: str) -> bytes:
        self.attachment_reads.append(url)
        found = self.attachments.get(url)
        if found is None:
            raise DiscordError("discord answered HTTP 404 (NotFound)", permanent=True)
        if isinstance(found, BaseException):
            raise found
        return found

    async def rename_thread(self, thread_id: int, name: str) -> None:
        self.rename_attempts += 1
        await self._notify()
        if self._rename_script:
            raise self._rename_script.popleft()
        self.renames.append((thread_id, name))
        await self._notify()

    async def create_thread(self, name: str, content: str) -> NewThread:
        self.create_thread_attempts += 1
        await self._notify()
        await self._create_released.wait()
        if self._create_thread_script:
            raise self._create_thread_script.popleft()
        thread_id = next(self._thread_ids)
        self.created_threads.append((name, content))
        self.created_thread_ids.append(thread_id)
        await self._notify()
        return NewThread(thread_id=thread_id, forum_channel_id=100, guild_id=10)

    # -- waiting

    async def wait_posts(self, count: int = 1, *, within_s: float = 2.0) -> list[Post]:
        await self._wait_for(lambda: len(self.posts) >= count, within_s)
        return self.posts

    async def wait_edits(self, count: int = 1, *, within_s: float = 2.0) -> list[Any]:
        await self._wait_for(lambda: len(self.edits) >= count, within_s)
        return self.edits

    async def wait_reactions(self, count: int = 1, *, within_s: float = 2.0) -> list[Any]:
        await self._wait_for(lambda: len(self.reactions) >= count, within_s)
        return self.reactions

    async def wait_posting(self, count: int = 1, *, within_s: float = 2.0) -> None:
        await self._wait_for(lambda: self.posting >= count, within_s)

    async def wait_typings(self, count: int = 1, *, within_s: float = 2.0) -> list[int]:
        await self._wait_for(lambda: len(self.typings) >= count, within_s)
        return self.typings

    async def wait_renames(self, count: int = 1, *, within_s: float = 2.0) -> list[Any]:
        await self._wait_for(lambda: len(self.renames) >= count, within_s)
        return self.renames

    async def wait_rename_attempts(self, count: int = 1, *, within_s: float = 2.0) -> None:
        await self._wait_for(lambda: self.rename_attempts >= count, within_s)

    async def wait_created_threads(self, count: int = 1, *, within_s: float = 2.0) -> list[Any]:
        await self._wait_for(lambda: len(self.created_threads) >= count, within_s)
        return self.created_threads

    async def wait_create_thread_attempts(self, count: int = 1, *, within_s: float = 2.0) -> None:
        await self._wait_for(lambda: self.create_thread_attempts >= count, within_s)

    async def _wait_for(self, predicate: Any, within_s: float) -> None:
        async with asyncio.timeout(within_s), self._changed:
            await self._changed.wait_for(predicate)

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()
