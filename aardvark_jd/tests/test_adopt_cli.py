# PYTEST FIXTURES IMPORTED BY NAME LOOK LIKE UNUSED IMPORTS AND REDEFINITIONS.
# ruff: noqa: F401, F811
"""*`aardvark adopt` from the command line: its output, its exit code and its handoff to the sync*"""

import json
import logging
import os

import pytest
from docopt import docopt

from aardvark_jd import background_sync, change_dir, cl_utils, completion
from aardvark_jd.tests.test_cl_utils import (
    _seededSystem, connectedSystem, fakeCraftClient, isolatedHome,
)


@pytest.fixture(autouse=True)
def _keep_loggers_enabled():
    """*a command's logging setup disables the loggers of other test modules, so enable them again*"""
    enabled = [
        logger for logger in logging.root.manager.loggerDict.values()
        if isinstance(logger, logging.Logger) and not logger.disabled
    ]
    yield
    for logger in enabled:
        logger.disabled = False


def _run(*words):
    cl_utils.main(docopt(cl_utils.__doc__, list(words)))


def _exit_code(*words):
    with pytest.raises(SystemExit) as excInfo:
        _run(*words)
    return excInfo.value.code


def _category_path(home):
    return next(
        os.path.join(parent, name) for parent, names, _files in os.walk(home)
        for name in names if name.startswith("A11_")
    )


def _by_hand(home, oldName, newName):
    parentPath = _category_path(home)
    os.rename(f"{parentPath}/{oldName}", f"{parentPath}/{newName}")


@pytest.fixture
def renamedByHand(isolatedHome, capsys):
    """*two IDs, one of them renamed in Finder*"""
    _seededSystem(isolatedHome, capsys)
    _by_hand(isolatedHome, "A11.10_cardiologist", "A11.10 Heart Clinic")
    return isolatedHome


@pytest.fixture
def syncs(monkeypatch):
    """*count the syncs a command starts, without running one*"""
    started = {"background": 0, "foreground": 0, "failures": []}

    def spawn(pathToSettingsFile=None, log=None):
        started["background"] += 1
        return 4321

    def run(log, dbConn, settings, announce=None):
        started["foreground"] += 1
        return started["failures"], False

    monkeypatch.setattr(background_sync, "spawn_detached", spawn)
    monkeypatch.setattr(background_sync, "run_mirrors", run)
    return started


@pytest.mark.parametrize("command", [
    ["adopt"], ["adopt", "A11.10"], ["adopt", "--json", "-w"], ["adopt", "A11.10", "--json", "--wait"],
])
def test_docopt_parses_adopt(command):
    assert docopt(cl_utils.__doc__, command)["adopt"] is True


@pytest.mark.parametrize("ref", [[], ["A11.10"]])
def test_adopt_prints_the_code_and_the_new_folder(renamedByHand, capsys, ref):
    _run("adopt", *ref)
    out = capsys.readouterr().out.strip()
    assert out.startswith("A11.10  ")
    assert out.endswith("A11.10_heart_clinic")
    assert change_dir.emit(["A11.10"]) == 0


def test_a_scan_with_an_unclear_case_adopts_the_rest_and_exits_non_zero(renamedByHand, capsys):
    _by_hand(renamedByHand, "A11.11_dentist", "A11.11 Teeth")
    os.mkdir(f"{_category_path(renamedByHand)}/A11.11 Teeth copy")
    assert _exit_code("adopt") == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("A11.10  ")
    assert "A11.11 was not adopted" in captured.err


def test_adopt_says_when_there_is_nothing_to_do(isolatedHome, capsys):
    _seededSystem(isolatedHome, capsys)
    _run("adopt")
    assert "every ID folder matches the index" in capsys.readouterr().out
    _run("adopt", "a11.10")
    assert "A11.10 already matches its folder" in capsys.readouterr().out


def test_an_extra_folder_is_a_warning_and_not_a_failure(isolatedHome, capsys):
    _seededSystem(isolatedHome, capsys)
    os.mkdir(f"{_category_path(isolatedHome)}/A11.10 copy")
    _run("adopt")
    assert "A11.10 copy" in capsys.readouterr().err


@pytest.mark.parametrize("ref", ["A11", "A11.05", "A11.55"])
def test_a_refused_ref_exits_non_zero(isolatedHome, capsys, ref):
    _seededSystem(isolatedHome, capsys)
    assert _exit_code("adopt", ref) == 1
    assert capsys.readouterr().err.startswith("error: ")


def test_json_lists_what_was_adopted_and_what_was_not(renamedByHand, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(
        "builtins.input", lambda *_args: (_ for _ in ()).throw(AssertionError("must not prompt")),
    )
    _by_hand(renamedByHand, "A11.11_dentist", "A11.11 Teeth")
    os.mkdir(f"{_category_path(renamedByHand)}/A11.11 Teeth copy")

    assert _exit_code("adopt", "--json") == 1

    result = json.loads(capsys.readouterr().out)["result"]
    assert (result["action"], result["sync"], result["warnings"]) == ("adopt", "none", [])
    assert [(entity["code"], entity["title"]) for entity in result["entities"]] == [("A11.10", "Heart Clinic")]
    assert result["entities"][0]["folder_path"].endswith("A11.10_heart_clinic")
    problem, = result["not_adopted"]
    assert (problem["code"], problem["kind"], problem["folders"]) == (
        "A11.11", "duplicate", ["A11.11 Teeth", "A11.11 Teeth copy"],
    )
    assert "A11.11" in problem["message"]


def test_json_with_a_ref_that_is_not_clear_is_an_error_envelope(renamedByHand, capsys):
    _by_hand(renamedByHand, "A11.11_dentist", "dentist")
    assert _exit_code("adopt", "A11.11", "--json") == 1
    assert "A11.11 was not adopted" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_no_terminal_means_no_prompt(renamedByHand, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "builtins.input", lambda *_args: (_ for _ in ()).throw(AssertionError("must not prompt")),
    )
    _run("adopt")
    assert "A11.10_heart_clinic" in capsys.readouterr().out


def test_adopt_hands_sync_over_only_when_something_was_adopted(connectedSystem, syncs, capsys):
    for command in (
        ["add_area", "A", "Health", "d"], ["add_category", "A10", "Doctors", "d"],
        ["add_id", "A11", "Cardiologist", "d"],
    ):
        _run(*command)
    syncs["background"] = 0

    _run("adopt")
    assert (syncs["background"], syncs["foreground"]) == (0, 0)

    _by_hand(connectedSystem, "A11.10_cardiologist", "A11.10 Heart Clinic")
    _run("adopt")
    assert (syncs["background"], syncs["foreground"]) == (1, 0)

    _by_hand(connectedSystem, "A11.10_heart_clinic", "A11.10 Heart Unit")
    _run("adopt", "A11.10", "--wait")
    assert (syncs["background"], syncs["foreground"]) == (1, 1)

    _by_hand(connectedSystem, "A11.10_heart_unit", "A11.10 Heart Ward")
    syncs["failures"] = [("craft", "429 rate limited", "rate-limited")]
    capsys.readouterr()
    assert _exit_code("adopt", "--json", "--wait") == 1
    result = json.loads(capsys.readouterr().out)["result"]
    assert (result["sync"], result["entities"][0]["title"]) == ("waited", "Heart Ward")


def test_adopt_completes_ids_only(isolatedHome, capsys):
    _seededSystem(isolatedHome, capsys)
    values = [value for value, *_rest in completion.candidates(["av", "adopt", ""], 2)]
    assert values == ["A11.10", "A11.11"]
