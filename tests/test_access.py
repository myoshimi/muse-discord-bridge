from muse_discord_bridge.config import load_settings
from muse_discord_bridge.discord_io.access import AccessPolicy
from tests.fakes.fake_discord import ROLE_ID, USER_ID, FakeMember, FakeRole

OTHER_USER_ID = 501
OTHER_ROLE_ID = 301


def member(*role_ids: int, id: int = USER_ID) -> FakeMember:
    return FakeMember(id=id, roles=[FakeRole(id=r) for r in role_ids])


def user(id: int = USER_ID) -> FakeMember:
    """A plain discord.User: no member information, so no roles."""
    return FakeMember(id=id)


def test_default_policy_allows_nobody():
    policy = AccessPolicy()

    assert policy.allows(member(ROLE_ID)) is False
    assert policy.denial_reason(member(ROLE_ID)) == "author_not_allowed"


def test_allow_everyone_allows_any_author():
    policy = AccessPolicy(allow_everyone=True)

    assert policy.allows(user(OTHER_USER_ID)) is True
    assert policy.denial_reason(user(OTHER_USER_ID)) is None


def test_listed_user_is_allowed():
    policy = AccessPolicy(user_ids=frozenset({USER_ID}))

    assert policy.allows(member(id=USER_ID)) is True
    assert policy.allows(user(USER_ID)) is True
    assert policy.denial_reason(user(USER_ID)) is None


def test_unlisted_user_is_denied():
    policy = AccessPolicy(user_ids=frozenset({USER_ID}))

    assert policy.allows(member(id=OTHER_USER_ID)) is False
    assert policy.denial_reason(member(id=OTHER_USER_ID)) == "author_not_allowed"


def test_member_with_a_listed_role_is_allowed():
    policy = AccessPolicy(role_ids=frozenset({ROLE_ID}))

    assert policy.allows(member(OTHER_ROLE_ID, ROLE_ID, id=OTHER_USER_ID)) is True


def test_member_without_a_listed_role_is_denied():
    policy = AccessPolicy(role_ids=frozenset({ROLE_ID}))

    assert policy.allows(member(OTHER_ROLE_ID, id=OTHER_USER_ID)) is False
    assert policy.allows(member(id=OTHER_USER_ID)) is False


def test_plain_user_cannot_be_allowed_by_role():
    policy = AccessPolicy(role_ids=frozenset({ROLE_ID}))

    assert policy.allows(user(OTHER_USER_ID)) is False


def test_from_settings_copies_the_allowlists():
    settings = load_settings(
        {
            "DISCORD_BOT_TOKEN": "token-value",
            "DISCORD_FORUM_CHANNEL_ID": "100",
            "BRIDGE_ALLOWED_USER_IDS": str(USER_ID),
            "BRIDGE_ALLOWED_ROLE_IDS": str(ROLE_ID),
        }
    )

    policy = AccessPolicy.from_settings(settings)

    assert policy == AccessPolicy(user_ids=frozenset({USER_ID}), role_ids=frozenset({ROLE_ID}))
