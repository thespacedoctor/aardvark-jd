"""
*The `rename` flow's Python scripts, run the way the workflow runs them*

Each script is a separate process: argv, environment and stdin in, Script
Filter JSON out. Alfred itself is not involved.
"""

import json
import logging
import os
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from aardvark_jd import db, json_output, paths
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_id import add_id
from aardvark_jd.alfred import items
from aardvark_jd.initialiser import initialiser
from aardvark_jd.rename import rename

log = logging.getLogger("test_alfred_rename_scripts")
log.addHandler(logging.NullHandler())

PACKAGE_ROOT = Path(str(files("aardvark_jd")))
SCRIPTS = PACKAGE_ROOT / "resources" / "alfred" / "scripts"

ENTITY = {
    "id": "areas:A11.10", "row_key": "1", "type": "id", "domain": "areas", "code": "A11.10",
    "title": "Heart clinic, ward 2", "description": "", "emoji": "",
    "folder_path": "/root/A11.10_heart_clinic", "archived": False,
    "urls": {
        "finder": None, "craft": "craftdocs://old-folder", "todoist": "todoist://project",
        "drive": "https://drive/x", "dropbox": None,
    },
}


def _run(script, *argv, variables=None, stdin=""):
    """*run one script with only the given workflow variables, and return its items*"""
    # NO REAL HOME, SO A SCRIPT CANNOT PICK UP THE USER'S OWN SETTINGS.
    environment = {
        "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(PACKAGE_ROOT.parent), "HOME": os.devnull,
    }
    completed = subprocess.run(
        [sys.executable, str(SCRIPTS / script), *argv],
        input=stdin, env={**environment, **(variables or {})},
        capture_output=True, text=True, check=True, timeout=60,
    )
    return json.loads(completed.stdout)["items"]


@pytest.fixture
def dbConn(tmp_path):
    settingsPath = tmp_path / "settings.yaml"
    settingsPath.write_text(yaml.safe_dump({"version": 1, "system": {"name": None, "root_path": None}}))
    rootPath = initialiser(
        log=log, systemName="Test", parentPath=str(tmp_path), pathToSettingsFile=str(settingsPath),
    ).get()
    conn = db.get_connection(paths.find_db_path(rootPath))
    add_area(log=log, dbConn=conn, domain="areas", title="Health", description="").get()
    add_category(log=log, dbConn=conn, domain="areas", areaRef="A10", title="Doctors", description="").get()
    add_id(log=log, dbConn=conn, domain="areas", categoryRef="A11", title="Cardiologist", description="").get()
    yield conn
    conn.close()


def _refusal(dbConn, title):
    with pytest.raises(ValueError) as refused:
        rename(log=log, dbConn=dbConn, ref="A11.10", title=title, interactive=False).get()
    return json_output.error_envelope(refused.value)


# --------------------------------------------------------- the title step

def test_the_current_title_from_the_pick_reaches_the_title_step():
    pick = items.rename_payload({
        "aardvark_json": json_output.AARDVARK_JSON_VERSION,
        "system": {"root_path": "/root"}, "entities": [ENTITY],
    })["items"][0]

    step = _run("rename_arguments.py", pick["arg"], variables=pick["variables"])

    assert step[0]["title"] == "Current title: Heart clinic, ward 2"
    assert step[0]["autocomplete"] == "Heart clinic, ward 2"


def test_the_empty_title_step_shows_the_message_the_cli_refuses_with(dbConn):
    step = _run("rename_arguments.py", "  ", variables={"current_title": "Cardiologist"})

    assert step[1]["title"] == _refusal(dbConn, "  ")["error"]["message"] == "the new title is empty"
    assert step[1]["valid"] is False


# --------------------------------------------------------- the confirmation

def test_the_confirmation_reads_rename_as_typed_and_mentions_only_the_title():
    screen = _run("rename_confirm.py", variables={"title": "Aadvark notes, old"})

    assert [row["title"] for row in screen] == [
        "Rename as typed", "Use «Aardvark» instead of «Aadvark»",
    ]
    assert [row["subtitle"] for row in screen] == ["title = «Aadvark notes, old»", "title = «Aardvark notes, old»"]


# --------------------------------------------------------- the success screen

def test_the_success_screen_shows_the_new_title_and_no_craft_row():
    result = {"aardvark_json": 1, "result": {"action": "rename", "entity": ENTITY}}

    screen = _run("rename_success.py", stdin=json.dumps(result))

    assert screen[0]["title"] == "A11.10  Heart clinic, ward 2"
    assert [row["variables"]["mirror"] for row in screen[2:]] == ["todoist", "drive", "dropbox"]
    assert not [row for row in screen if "Craft" in row["title"] or row["arg"] == ENTITY["urls"]["craft"]]


@pytest.mark.parametrize("title, message", [
    ("Heart/clinic", "the new title 'Heart/clinic' contains '/', which a folder name cannot hold"),
    ("Heart\tclinic", r"the new title 'Heart\tclinic' contains a control or other non-printable character"),
    ("x" * 300, "the new title is too long - its folder name would be 307 bytes, and the limit is 255"),
])
def test_a_refused_title_becomes_one_error_row_with_the_clis_message(dbConn, title, message):
    screen = _run("rename_success.py", stdin=json.dumps(_refusal(dbConn, title)))

    assert [row["title"] for row in screen] == [message]
    assert screen[0]["valid"] is False
