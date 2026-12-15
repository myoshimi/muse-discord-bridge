import json
import logging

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


def test_a_dotenv_in_the_working_directory_is_read(monkeypatch, capsys, tmp_path):
    # Only the working directory (and above) is searched, not the installed package's
    # directory (#28).
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("LOG_LEVEL=BOGUS\n")
    monkeypatch.delenv("LOG_LEVEL", raising=False)  # restored after the test
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)

    assert entry.main() == 2

    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert any(problem.startswith("LOG_LEVEL") for problem in record["problems"])


def test_the_instance_name_is_on_the_log_lines(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "token-value")
    monkeypatch.setenv("DISCORD_FORUM_CHANNEL_ID", "123")
    monkeypatch.setenv("BRIDGE_ALLOWED_USER_IDS", "500")
    monkeypatch.setenv("BRIDGE_INSTANCE_NAME", "muse-b")
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    async def run(settings):
        logging.getLogger("muse_discord_bridge.app").info("ran")
        return 0

    monkeypatch.setattr(entry.app, "run", run)
    assert entry.main() == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["msg"] for r in records] == ["starting", "ran"]
    assert all(r["instance"] == "muse-b" for r in records)
