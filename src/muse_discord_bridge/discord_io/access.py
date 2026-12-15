"""Whose posts are relayed to Muse (design 9.1, step 1; issue #29).

Muse has a shell on the bridge host (design 3.4), so anyone whose text reaches
Muse can steer that shell. Only authors on the allowlist are relayed: listed
user IDs, members holding a listed role, or everyone when that is explicitly
configured.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from muse_discord_bridge.config import Settings

AUTHOR_NOT_ALLOWED = "author_not_allowed"


@dataclass(frozen=True)
class AccessPolicy:
    user_ids: frozenset[int] = frozenset()
    role_ids: frozenset[int] = frozenset()
    allow_everyone: bool = False

    @classmethod
    def from_settings(cls, settings: Settings) -> AccessPolicy:
        return cls(
            user_ids=settings.allowed_user_ids,
            role_ids=settings.allowed_role_ids,
            allow_everyone=settings.allow_everyone,
        )

    def allows_by_id(self, user_id: int) -> bool:
        """True if `user_id` is allowed whatever roles it holds."""
        return self.allow_everyone or user_id in self.user_ids

    def allows(self, author: Any) -> bool:
        """True if `author` (a `discord.Member` or `discord.User`) may reach Muse.

        A plain `discord.User` carries no roles, so it can only be allowed by
        its user ID.
        """
        if self.allow_everyone or author.id in self.user_ids:
            return True
        roles = getattr(author, "roles", None) or ()
        return any(role.id in self.role_ids for role in roles)

    def denial_reason(self, author: Any) -> str | None:
        """`author_not_allowed` if `author` is not relayed, else None. Meant for logs."""
        return None if self.allows(author) else AUTHOR_NOT_ALLOWED
