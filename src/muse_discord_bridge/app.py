"""Assembles the bridge from its parts and runs it until it is told to stop.

Exit status: 0 after SIGTERM / SIGINT; 2 when Discord refuses the settings (the token,
or the Message Content Intent is not enabled, or, when replies go through a webhook, the
forum channel cannot be seen or Manage Webhooks is missing), which restarting cannot fix;
also 2, before Discord is reached, when the database belongs to another forum or instance
name (#68); 1 for any other failure, including a bridge startup that failed and a
database that cannot be opened or read (#74).
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import discord

from muse_discord_bridge import health
from muse_discord_bridge.bridge import Bridge, Timing
from muse_discord_bridge.config import Settings
from muse_discord_bridge.discord_io.access import AccessPolicy
from muse_discord_bridge.discord_io.backfill import Backfill, ThreadStateSync
from muse_discord_bridge.discord_io.bot import BridgeBot, DiscordClientPort
from muse_discord_bridge.discord_io.profile import ProfileSync
from muse_discord_bridge.discord_io.webhook_poster import WebhookPort, WebhookSetupError
from muse_discord_bridge.muse.client import MuseClient
from muse_discord_bridge.store import Binding, BindingMismatchError, Store, StoreError

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_BAD_SETTINGS = 2

# What opening or reading the database at startup can raise: the store's own errors, SQLite's
# (``database is locked`` after the busy timeout, I/O errors, a file that is not a database),
# and the file system's (the directory cannot be made).
_DATABASE_ERRORS = (StoreError, sqlite3.Error, OSError)


async def run(settings: Settings, *, bot_factory: Callable[..., Any] = BridgeBot) -> int:
    """Run the bridge. Returns the process exit status."""
    try:
        store = Store(settings.db_path)
    except _DATABASE_ERRORS as exc:
        _log_database_error("could not open the database", exc)
        return EXIT_FAILURE
    try:
        code = _bind_database(settings, store)
        if code is not None:
            return code
        return await _run(settings, store, bot_factory)
    finally:
        store.close()


async def _run(settings: Settings, store: Store, bot_factory: Callable[..., Any]) -> int:
    # The cursors are read now, before Discord starts delivering posts (issue #13). A thread
    # an earlier run left unread keeps its old cursor (#48).
    backfill_max_age = timedelta(hours=settings.backfill_max_age_hours)
    try:
        store.prune_thread_titles()
        cursors = store.backfill_cursors(backfill_max_age)
    except _DATABASE_ERRORS as exc:
        _log_database_error("could not read the database", exc)
        return EXIT_FAILURE

    muse = MuseClient(settings.musegadget_socket, ack_timeout_s=settings.muse_ack_timeout_s)
    bridge: Bridge | None = None
    webhook_port: WebhookPort | None = None

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    started = False
    startup_failed = False
    bad_settings = False
    profile_task: asyncio.Task[None] | None = None

    async def on_first_ready() -> None:
        nonlocal started, startup_failed, bad_settings, profile_task
        assert bridge is not None
        # Not once stopping: a READY that comes after a SIGTERM would leave a task behind
        # that the shutdown has already passed by (#70).
        if profile.enabled and not stop.is_set():
            # In the background: Discord may hold a profile change back for a long time
            # (rate limits), and the read back and the bridge must not wait for it (#65).
            profile_task = asyncio.create_task(profile.run())
        try:
            if webhook_port is not None:
                await webhook_port.prepare()
            # Before start: the posts read back are held, and start queues them in turn.
            # Threads closed or deleted while down first (#38): the read back then does not
            # reopen them, and start() does not subscribe to them.
            await thread_state.run()
            await backfill.run()
            await bridge.start()
            started = True
        except WebhookSetupError as exc:
            log.error("replies cannot go through a webhook", extra={"hint": exc.hint})
            bad_settings = True
            stop.set()
        except Exception:
            # discord.py would log this and go on, leaving a bridge that relays nothing.
            log.exception("the bridge could not start")
            startup_failed = True
            stop.set()

    bot = bot_factory(
        forum_channel_id=settings.discord_forum_channel_id,
        policy=AccessPolicy.from_settings(settings),
        on_forum_message=lambda msg: bridge.handle_message(msg),
        on_first_ready=on_first_ready,
        on_thread_update=lambda thread_id, **state: bridge.handle_thread_update(thread_id, **state),
        on_thread_delete=lambda thread_id: bridge.handle_thread_delete(thread_id),
    )
    discord_port: DiscordClientPort | WebhookPort = DiscordClientPort(
        bot, forum_channel_id=settings.discord_forum_channel_id
    )
    if settings.post_via_webhook:
        discord_port = webhook_port = WebhookPort(
            bot,
            discord_port,
            forum_channel_id=settings.discord_forum_channel_id,
            muse_name=muse.muse_name,
        )
    bridge = Bridge(
        store,
        muse,
        discord_port,
        send_max_attempts=settings.send_max_attempts,
        record_events_path=settings.record_events_path,
        subscription_idle=(
            timedelta(hours=settings.subscription_idle_hours)
            if settings.subscription_idle_hours > 0
            else None
        ),
        edit_corrections=settings.edit_corrections,
        relay_muse_user_messages=settings.relay_muse_user_messages,
        sync_thread_title=settings.sync_thread_title,
        sync_muse_side_chats=settings.sync_muse_side_chats,
        side_chat_marker=settings.side_chat_marker,
        timing=Timing(reply_wait_on_stop_s=settings.stop_reply_wait_s),
    )
    backfill = Backfill(
        bot,
        forum_channel_id=settings.discord_forum_channel_id,
        cursors=cursors,
        on_unread=store.record_backfill_unread,
        on_read=store.clear_backfill_unread,
        on_forum_message=lambda msg: bridge.handle_message(msg),
        on_thread_update=lambda thread_id, **state: bridge.handle_thread_update(thread_id, **state),
        max_messages=settings.backfill_max_messages,
        max_age=backfill_max_age,
        retry=Timing().send_retry,
        max_attempts=settings.send_max_attempts,
        timeout_s=settings.backfill_timeout_s,
        stopping=stop,
    )

    thread_state = ThreadStateSync(
        bot,
        forum_channel_id=settings.discord_forum_channel_id,
        thread_ids=lambda: store.thread_ids_to_check(with_synced=settings.sync_muse_side_chats),
        on_thread_update=lambda thread_id, **state: bridge.handle_thread_update(thread_id, **state),
        on_thread_delete=lambda thread_id: bridge.handle_thread_delete(thread_id),
        retry=Timing().send_retry,
        max_attempts=settings.send_max_attempts,
        timeout_s=settings.backfill_timeout_s,
        stopping=stop,
    )

    profile = ProfileSync(
        bot,
        state=store,
        avatar_source=settings.bot_avatar,
        name_from_muse=settings.bot_name_from_muse,
        muse_name=muse.muse_name,
        webhook=webhook_port,
    )

    def status() -> str:
        if not started:
            return "starting"
        return "ready" if bot.gateway_connected else "discord-disconnected"

    signals = (signal.SIGTERM, signal.SIGINT)
    for signum in signals:
        loop.add_signal_handler(signum, stop.set)
    discord_task = asyncio.create_task(bot.start(settings.discord_bot_token))
    stop_task = asyncio.create_task(stop.wait())
    try:
        try:
            async with health.serve(settings.health_socket, status):
                await asyncio.wait({discord_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        except OSError:
            # bind() failed before yielding to the login task. Do not contact Discord
            # with a conflicting or unusable health socket.
            discord_task.cancel()
            log.error(
                "could not open the health socket", extra={"hint": "check BRIDGE_HEALTH_SOCKET"}
            )
            bad_settings = True
        if bad_settings:
            code = EXIT_BAD_SETTINGS
        elif startup_failed:
            code = EXIT_FAILURE
        elif stop.is_set():
            log.info("stopping on a signal")
            code = EXIT_OK
        else:
            code = _discord_outcome(discord_task)
    finally:
        # While the bridge waits for Muse replies (#64), a second SIGTERM / Ctrl-C ends the
        # wait; the shutdown goes on as usual after it.
        for signum in signals:
            loop.add_signal_handler(signum, bridge.cut_reply_wait_short)
        stop_task.cancel()
        try:
            if profile_task is not None:
                profile_task.cancel()
                await asyncio.gather(profile_task, return_exceptions=True)
            # Sends and posts in flight still need Discord; close it after the bridge. With
            # the client ended already, no reply could be posted: do not wait for any.
            await bridge.stop(wait_for_replies=not discord_task.done())
        finally:
            for signum in signals:
                loop.remove_signal_handler(signum)
        await bot.close()
        if not discord_task.done():
            discord_task.cancel()
        await asyncio.gather(discord_task, return_exceptions=True)
    log.info("stopped", extra={"exit_status": code})
    return code


def _bind_database(settings: Settings, store: Store) -> int | None:
    """Tie the database to the forum and instance name of ``settings`` (#68).

    Returns the exit status to stop with, after logging why, or None to go on. A database
    of others (two bridges sharing one, or a forum changed with the old mapping still in
    it) stops with 2, which restarting cannot fix.
    """
    current = Binding(settings.discord_forum_channel_id, settings.instance_name)
    bound = {"forum_channel_id": current.forum_channel_id, "instance_name": current.instance_name}
    try:
        first = store.binding() is None
        replaced = store.bind(current, rebind=settings.rebind_forum)
    except BindingMismatchError as exc:
        if exc.recorded.forum_channel_id == current.forum_channel_id:
            # Same forum: most likely BRIDGE_INSTANCE_NAME was added, changed or removed.
            hint = (
                "only the instance name differs (BRIDGE_INSTANCE_NAME); if the change is "
                "intended, start once with BRIDGE_REBIND_FORUM=true; if another bridge uses "
                "this database, give each bridge its own BRIDGE_DB_PATH"
            )
        else:
            hint = (
                "give each bridge its own BRIDGE_DB_PATH; if the change is intended, "
                "start once with BRIDGE_REBIND_FORUM=true"
            )
        log.error(
            "the database belongs to another forum or instance",
            extra={
                "recorded_forum_channel_id": exc.recorded.forum_channel_id,
                "recorded_instance_name": exc.recorded.instance_name,
                **bound,
                "hint": hint,
            },
        )
        return EXIT_BAD_SETTINGS
    except _DATABASE_ERRORS as exc:
        _log_database_error("could not open the database", exc)
        return EXIT_FAILURE
    if replaced is not None:
        log.warning(
            "the database was bound to this forum again",
            extra={
                "recorded_forum_channel_id": replaced.forum_channel_id,
                "recorded_instance_name": replaced.instance_name,
                **bound,
                "hint": "remove BRIDGE_REBIND_FORUM before the next start",
            },
        )
    elif settings.rebind_forum:
        log.warning("BRIDGE_REBIND_FORUM is set; remove it", extra={"hint": "it is for one start"})
    if first:
        log.info("the database is now bound to this forum", extra=bound)
    return None


def _log_database_error(message: str, exc: BaseException) -> None:
    """One ERROR line, without a traceback, for a database that failed at startup (#74).

    SQLite's messages name the condition (``database is locked``, ``disk I/O error``), never
    what the file holds."""
    log.error(message, extra={"error_type": type(exc).__name__, "error": repr(exc)})


def _discord_outcome(task: asyncio.Task[Any]) -> int:
    """The exit status for a Discord client that ended on its own."""
    if task.cancelled():
        log.error("the discord client was cancelled")
        return EXIT_FAILURE
    exc = task.exception()
    # Never log the exception's text for login: keep anything token-like out of the logs.
    if isinstance(exc, discord.LoginFailure):
        log.error("discord login failed", extra={"hint": "check DISCORD_BOT_TOKEN"})
        return EXIT_BAD_SETTINGS
    if isinstance(exc, discord.PrivilegedIntentsRequired):
        log.error(
            "discord refused the privileged intents",
            extra={"hint": "enable Message Content Intent in the Developer Portal"},
        )
        return EXIT_BAD_SETTINGS
    if exc is not None:
        log.error("the discord client failed", exc_info=exc)
        return EXIT_FAILURE
    log.error("the discord client stopped by itself")
    return EXIT_FAILURE
