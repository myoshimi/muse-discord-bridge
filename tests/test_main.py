import json

from muse_discord_bridge import __main__ as entry


def test_invalid_configuration_exits_2_without_echoing_values(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setenv("DISCORD_FORUM_CHANNEL_ID", "secret-looking-value")
    assert entry.main() == 2
    out = capsys.readouterr().out
    record = json.loads(out.splitlines()[-1])
    assert record["msg"] == "invalid configuration"
    assert "DISCORD_BOT_TOKEN is required" in record["problems"]
    assert "secret-looking-value" not in out
