import os
import stat

import pytest
from hyperliquid.api import API

from hyperagent import app as app_module
from hyperagent import config
from hyperagent.core import client as client_module
from hyperagent.core import risk as risk_module
from hyperagent.onboarding import wizard
from hyperagent.onboarding.validators import verify_agent_pairing

AGENT_KEY = "0x" + "11" * 32
AGENT = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
MAIN = "0x" + "Ab" * 20


@pytest.fixture
def user_role(monkeypatch):
    calls = []

    def set_reply(reply):
        def post(self, path, payload=None):
            calls.append((self.base_url, path, payload))
            if isinstance(reply, Exception):
                raise reply
            return reply
        monkeypatch.setattr(API, "post", post)
        return calls

    return set_reply


def test_approved_agent(user_role):
    calls = user_role({"role": "agent", "data": {"user": MAIN.lower()}})
    assert verify_agent_pairing(AGENT_KEY, MAIN).ok
    assert calls == [("https://api.hyperliquid-testnet.xyz", "/info",
                      {"type": "userRole", "user": AGENT})]


@pytest.mark.parametrize("reply,main,words", [
    ({"role": "missing"}, MAIN, "not approved"),
    ({"role": "user"}, MAIN, "regular account"),
    ({"role": "user"}, AGENT.lower(), "main wallet itself"),
    ({"role": "agent", "data": {"user": "0x" + "cd" * 20}}, MAIN, "different account"),
    (RuntimeError("offline"), MAIN, "Could not check"),
    ({"error": "x"}, MAIN, "Could not check"),
    (None, MAIN, "Could not check"),
])
def test_unusable_key(user_role, reply, main, words):
    user_role(reply)
    res = verify_agent_pairing(AGENT_KEY, main)
    assert not res.ok and words in res.error


def test_save_config_keeps_other_lines(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# mine\nexport HL_MAIN_ADDRESS='old'\nHYPERAGENT_X=1\n"
                    "HL_AGENT_PRIVATE_KEY=a\nHL_AGENT_PRIVATE_KEY=b\n#HL_NETWORK=x\n")
    wizard.save_config({"HL_MAIN_ADDRESS": MAIN, "HL_AGENT_PRIVATE_KEY": "new"}, path)
    assert path.read_text() == (
        "# mine\nHYPERAGENT_X=1\n#HL_NETWORK=x\n"
        f"HL_MAIN_ADDRESS={MAIN}\nHL_AGENT_PRIVATE_KEY=new\n")


def test_config_is_never_readable_by_others(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("A=1\n")
    path.chmod(0o644)
    modes = []
    real = os.replace

    def spy(src, dst):
        modes.append(stat.S_IMODE(os.stat(src).st_mode))
        real(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    old_umask = os.umask(0)
    try:
        wizard.save_config({"HL_AGENT_PRIVATE_KEY": AGENT_KEY}, path)
    finally:
        os.umask(old_umask)
    assert modes == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_load_existing_reads_quoted_and_exported_values(tmp_path):
    path = tmp_path / ".env"
    path.write_text("export HL_MAIN_ADDRESS=\"0xabc\"\n# X=1\nB = 'c=d' \nnoise\n")
    assert wizard.load_existing(path) == {"HL_MAIN_ADDRESS": "0xabc", "B": "c=d"}


def test_setup_edits_the_file_the_next_launch_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(wizard, "default_config_path", lambda: tmp_path / "default")
    env = tmp_path / ".env"
    monkeypatch.setattr(config, "ENV_FILE_PATH", env)

    monkeypatch.setenv("HYPERAGENT_ENV_FILE", str(tmp_path / "custom"))
    assert wizard.active_config_path() == tmp_path / "custom"

    monkeypatch.delenv("HYPERAGENT_ENV_FILE")
    env.write_text("HL_MAIN_ADDRESS=x\n")
    assert wizard.active_config_path() == env
    env.write_text("DATABASE_URL=x\n")  # some other project's .env
    assert wizard.active_config_path() == tmp_path / "default"


def answers(monkeypatch, *replies, key=AGENT_KEY):
    it = iter(replies)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": key)


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setenv("HYPERAGENT_ENV_FILE", str(path))
    # Undone at teardown: the setup flow exports these.
    for name in ("HL_NETWORK", "HL_MAIN_ADDRESS", "HL_AGENT_PRIVATE_KEY", "HL_RECONCILE_ON_BOOT"):
        monkeypatch.setenv(name, "")
    return path


# network, adopt, open browser, main address, save
ANSWERS = ("1", "y", "n", MAIN)


def test_setup_saves_and_every_module_sees_it(env_file, monkeypatch, user_role):
    env_file.write_text("OTHER=1\n")
    user_role({"role": "agent", "data": {"user": MAIN}})
    answers(monkeypatch, *ANSWERS, "y")
    app_module._run_setup_flow(force=True)

    assert "OTHER=1" in env_file.read_text()
    for module in (app_module, client_module, risk_module, wizard):
        assert module.config is config
    assert config.HL_AGENT_PRIVATE_KEY == AGENT_KEY
    assert config.HL_MAIN_ADDRESS == MAIN
    assert config.HL_RECONCILE_ON_BOOT is True
    assert config.ENV_FILE_PATH == env_file


def test_no_module_copies_config_values_at_import():
    # A copy would keep the pre-wizard value after importlib.reload(config).
    root = os.path.dirname(app_module.__file__)
    for folder, _, names in os.walk(root):
        for name in names:
            if name.endswith(".py"):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    assert "from hyperagent.config import" not in f.read(), name


@pytest.mark.parametrize("reply,last", [
    ({"role": "missing"}, "y"),                          # verification fails
    ({"role": "agent", "data": {"user": MAIN}}, "n"),    # user declines
])
def test_cancelled_setup_leaves_the_file_alone(env_file, monkeypatch, user_role, reply, last):
    env_file.write_text("HL_AGENT_PRIVATE_KEY=old\n")
    user_role(reply)
    answers(monkeypatch, *ANSWERS, last)
    with pytest.raises(SystemExit):
        app_module._run_setup_flow(force=True)
    assert env_file.read_text() == "HL_AGENT_PRIVATE_KEY=old\n"
