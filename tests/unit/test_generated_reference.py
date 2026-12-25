"""``scripts/generate_api_docs.py --check``: which outdated pages fail, and what it says.

The rendering is replaced, because griffe is not installed with the test dependencies.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "generate_api_docs.py"


class Repository:
    def __init__(self, root: Path, script: ModuleType) -> None:
        self.root, self.script = root, script

    def write(self, name: str, source: str | None = None, page: str | None = None) -> None:
        """Change what the source says for page ``name``, the committed page, or both."""
        if source is not None:
            (self.root / "lauren" / name).write_text(source, encoding="utf-8")
        if page is not None:
            (self.root / "docs" / "generated-reference" / name).write_text(page, encoding="utf-8")

    def git(self, *args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        subprocess.run(["git", *identity, *args], cwd=self.root, check=True, capture_output=True)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")


@pytest.fixture
def repository(tmp_path, monkeypatch) -> Repository:
    monkeypatch.setitem(sys.modules, "griffe", ModuleType("griffe"))
    spec = importlib.util.spec_from_file_location("generate_api_docs_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(script, "OUTPUT_DIR", tmp_path / "docs" / "generated-reference")
    monkeypatch.setattr(
        script,
        "render",
        lambda root: {name: (root / "lauren" / name).read_text() for name in ("a.md", "b.md")},
    )
    for directory in ("lauren", "docs/generated-reference", "scripts"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "scripts" / "generate_api_docs.py").write_text("one")
    repo = Repository(tmp_path, script)
    repo.git("init", "-q")
    repo.write("a.md", "a", "a")
    repo.write("b.md", "b", "b")
    repo.commit()
    return repo


def test_current_pages_pass(repository, capsys):
    assert repository.script.main(["--check"]) == 0
    assert "2 files" in capsys.readouterr().out


def test_an_outdated_page_fails_and_names_the_command(repository, capsys):
    repository.write("b.md", source="new")
    assert repository.script.main(["--check"]) == 1
    error = capsys.readouterr().err
    assert "b.md" in error and "a.md" not in error
    assert "nox -s reference" in error
    assert repository.script.main([]) == 0
    assert repository.script.main(["--check"]) == 0


def test_with_a_base_only_the_pages_changed_since_count(repository, capsys):
    repository.write("b.md", source="left behind")
    repository.commit()
    repository.write("a.md", "new", "new")
    repository.commit()
    assert repository.script.main(["--check"]) == 1
    capsys.readouterr()
    assert repository.script.main(["--check", "--base", "HEAD^1"]) == 0
    assert "already out of date in HEAD^1: b.md" in capsys.readouterr().out


@pytest.mark.parametrize("change", [{"source": "new"}, {"page": "edited by hand"}])
def test_with_a_base_a_page_that_the_change_breaks_fails(repository, change):
    repository.write("a.md", **change)
    repository.commit()
    assert repository.script.main(["--check", "--base", "HEAD^1"]) == 1


def test_a_change_of_the_generator_checks_every_page(repository):
    repository.write("b.md", source="left behind")
    repository.commit()
    (repository.root / "scripts" / "generate_api_docs.py").write_text("two")
    repository.commit()
    assert repository.script.main(["--check", "--base", "HEAD^1"]) == 1


def test_an_unknown_base_is_an_error(repository):
    repository.write("b.md", source="new")
    with pytest.raises(SystemExit, match="git diff .* failed"):
        repository.script.main(["--check", "--base", "nowhere"])
