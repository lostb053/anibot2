"""Kurigram client subclass used as the bot client."""

import logging

from pyrogram import Client

from ..utils.misc import restart_anibot

logger = logging.getLogger(__name__)


class HanabiClient(Client):
    """Extended Kurigram Client managing optional user session and clean restarts."""

    user_client: Client | None = None

    def _display_name(self) -> str:
        me = getattr(self, "me", None)
        return str(
            getattr(me, "first_name", None)
            or getattr(me, "username", None)
            or getattr(self, "name", "anibot")
        )

    async def restart_hanabi(self, update_req: bool = False, hard: bool = False) -> None:
        """Stop clients and replace or signal the running process."""
        await self.stop_hanabi()
        restart_anibot(update_req, hard)

    async def stop_hanabi(self):
        """Stop the optional user client (non-blocking) and then the bot client."""
        if isinstance(self.user_client, Client):
            try:
                await self.user_client.stop(block=False)
            except ConnectionError:
                pass
        try:
            return await self.stop(block=False)
        except ConnectionError:
            return None

    async def start(self, *args, **kwargs):
        """Start the Telegram client and log the authenticated account name."""
        result = await super().start(*args, **kwargs)
        logger.info("Logged in as %s.", self._display_name())
        return result

    async def stop(self, *args, **kwargs):
        """Log out and stop the Telegram client (same arguments as Client.stop)."""
        account_name = self._display_name()
        result = await super().stop(*args, **kwargs)
        logger.info("Logged out from %s.", account_name)
        return result

