"""Pair the receiver app of a bridge with the pairing token the bridge got from it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.providers.sendspin.token_auto_pair import TokenAutoPairer

if TYPE_CHECKING:
    from music_assistant.providers.sendspin.provider import SendspinProvider


class BridgeReceiverAutoPairer(TokenAutoPairer):
    """
    Pair unpaired encrypted bridge clients without user interaction.

    A bridge that launches a receiver app on its device, such as the Sendspin Cast app,
    gets the app's pairing token from it and hands it over here. The app's connection is
    paired with that token as soon as it connects.
    """

    source_label = "the token from its receiver app"

    def __init__(self, provider: SendspinProvider) -> None:
        """Initialize for a Sendspin provider."""
        super().__init__(provider)
        self._tokens: dict[str, str] = {}

    def keep_token(self, client_id: str, token: str) -> None:
        """
        Keep the token of a bridge client's receiver app, and pair the client if it is connected.

        :param client_id: The bridge client id.
        :param token: The pairing token the receiver app reported.
        """
        if self._closed:
            return
        self._tokens[client_id] = token
        self._request_attempt(client_id)

    def forget_token(self, client_id: str) -> None:
        """Forget the token of a bridge client's receiver app."""
        self._tokens.pop(client_id, None)
        self._pending.discard(client_id)

    def on_client_connected(self, client_id: str) -> None:
        """Pair a client that just connected, if its receiver app reported a token."""
        if not self._closed and client_id in self._tokens:
            self._request_attempt(client_id)

    def close(self) -> None:
        """Forget all tokens and stop running attempts for good, as the provider unloads."""
        self._tokens.clear()
        super().close()

    async def _get_token(self, client_id: str) -> str | None:
        """Return the token the client's receiver app reported."""
        return self._tokens.get(client_id)

    def _wants_retry(self, client_id: str) -> bool:
        """Retry only clients whose token is still kept."""
        return client_id in self._tokens
