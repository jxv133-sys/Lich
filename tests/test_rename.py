"""Installs and projects from before the rename to Lich keep working."""

from lich.contract import Contract
from lich.settings_page import OVERRIDES_FILE, migrate_overrides
from lich.web import App
from lich.config import Settings


def test_old_project_state_is_moved(tmp_path):
    c = Contract.from_dict({"goal": "g", "milestones": [{"title": "M", "check": "true"}]})
    c.save(tmp_path / "p")
    (tmp_path / "p" / ".lich").rename(tmp_path / "p" / ".supervisor")   # an old project
    assert Contract.load(tmp_path / "p").goal == "g"
    assert (tmp_path / "p" / ".lich" / "contract.json").exists()
    assert not (tmp_path / "p" / ".supervisor").exists()


def test_old_ui_settings_are_kept(tmp_path):
    (tmp_path / ".supervisor-settings.toml").write_text("[limits]\nstall_turns = 9\n")
    app = App(Settings(), tmp_path, config_path=tmp_path / "lich.toml")
    assert (tmp_path / OVERRIDES_FILE).exists() and app.settings.limits.stall_turns == 9
    migrate_overrides(tmp_path / OVERRIDES_FILE)  # idempotent


def test_old_config_file_is_still_found(tmp_path, monkeypatch):
    from lich.cli import default_config
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LICH_CONFIG", raising=False); monkeypatch.delenv("SUPERVISOR_CONFIG", raising=False)
    assert default_config() == "lich.toml"
    (tmp_path / "supervisor.toml").write_text("")
    assert default_config() == "supervisor.toml"
    (tmp_path / "lich.toml").write_text("")
    assert default_config() == "lich.toml"
    monkeypatch.setenv("SUPERVISOR_CONFIG", "/x/old.toml")
    assert default_config() == "/x/old.toml"


def test_old_openhands_settings_are_ignored_not_errors(tmp_path):
    from lich.config import Settings

    cfg = tmp_path / "lich.toml"
    cfg.write_text('[agent]\nengine = "openhands"\nserver_image = "x"\nbackend = "local"\n')
    assert Settings.load(cfg).backend == "local"


def test_no_openhands_imports():
    import pathlib, re

    for f in pathlib.Path(__file__).parent.parent.joinpath("lich").glob("*.py"):
        assert not re.search(r"^\s*(from|import) openhands", f.read_text(), re.M), f.name
