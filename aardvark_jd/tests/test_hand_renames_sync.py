# PYTEST FIXTURES IMPORTED BY NAME LOOK LIKE UNUSED IMPORTS AND REDEFINITIONS.
# ruff: noqa: F401, F811
"""*a sync leaves the mirrored items of a missing folder alone, and says so*"""

import copy
import logging
import os
import shutil
import sys

import pytest

from aardvark_jd import background_sync, db
from aardvark_jd import craft_sync as craft_sync_module
from aardvark_jd import gdrive_sync as gdrive_sync_module
from aardvark_jd import todoist_sync as todoist_sync_module
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_id import add_id
from aardvark_jd.add_project import add_project
from aardvark_jd.adopt import adopt
from aardvark_jd.rename import rename
from aardvark_jd.tests.test_craft_sync import FakeCraftClient, dbConn
from aardvark_jd.tests.test_gdrive_sync import FakeGDriveClient
from aardvark_jd.tests.test_todoist_sync import FakeTodoistClient

log = logging.getLogger("test_hand_renames_sync")
log.addHandler(logging.NullHandler())

_LINK_TABLES = ("craft_links", "gdrive_links", "todoist_links", "dropbox_links")


@pytest.fixture(autouse=True)
def _pin_darwin_platform(monkeypatch):
    # THE HOOKMARK LINK IS MACOS-ONLY, SO PIN THE PLATFORM.
    monkeypatch.setattr(sys, "platform", "darwin")


@pytest.fixture
def mirrors(monkeypatch):
    """*one in-memory account for each mirror*"""
    clients = {
        "craft": FakeCraftClient(apiUrl="https://craft.example", apiToken="fake-token"),
        "gdrive": FakeGDriveClient(),
        "todoist": FakeTodoistClient(apiToken="fake-token"),
    }
    monkeypatch.setattr(craft_sync_module, "CraftClient", lambda **_kwargs: clients["craft"])
    monkeypatch.setattr(gdrive_sync_module, "GDriveClient", lambda **_kwargs: clients["gdrive"])
    monkeypatch.setattr(todoist_sync_module, "TodoistClient", lambda **_kwargs: clients["todoist"])
    return clients


@pytest.fixture
def settings(dbConn):
    return {
        "system": {
            "name": "Test",
            "root_path": os.path.dirname(db.get_system_folder(dbConn, "root.index")["folder_path"]),
        },
        "craft": {"enabled": True, "api_url": "https://craft.example", "api_token": "fake-token"},
        "gdrive": {"enabled": True, "client_id": "c", "client_secret": "s", "refresh_token": "r"},
        "todoist": {"enabled": True, "api_token": "fake-token"},
    }


@pytest.fixture
def full_sync(dbConn, settings, mirrors):
    return lambda: background_sync.run_mirrors(log, dbConn, settings)[0]


@pytest.fixture
def seeded(dbConn):
    """*two IDs in an area, and two projects*"""
    for domain, letter, area, category in (
        ("areas", "A", "Health", "Doctors"), ("projects", "P", "Work", "Clients"),
    ):
        add_area(log=log, dbConn=dbConn, domain=domain, title=area, description="d").get()
        add_category(
            log=log, dbConn=dbConn, domain=domain, areaRef=f"{letter}10", title=category, description="d",
        ).get()
    for title in ("Cardiologist", "Dentist"):
        add_id(log=log, dbConn=dbConn, domain="areas", categoryRef="A11", title=title, description="d").get()
    for title in ("Launch", "Website"):
        add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle=title, templateName="blank").get()
    return dbConn


def _by_hand(dbConn, domain, newName):
    oldPath = db.get_id(dbConn, domain, 11, 10)["folder_path"]
    os.rename(oldPath, f"{os.path.dirname(oldPath)}/{newName}")


def _state(dbConn, mirrors):
    """*everything the three accounts hold, and every link the index has to them*"""
    craft, gdrive, todoist = mirrors["craft"], mirrors["gdrive"], mirrors["todoist"]
    return copy.deepcopy((
        craft.folders, craft.documents, craft._documentContent, craft.foldersDeleted,
        gdrive.folders, gdrive.renames, gdrive.moves,
        todoist.projects, todoist.descriptionsSet, todoist.renames,
        [
            {key: row[key] for key in row.keys() if key != "synced_at"}
            for table in _LINK_TABLES for row in dbConn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")
        ],
    ))


def _craft_folder_id(mirrors, name):
    return next(folderId for folderId, folderName, _parent in mirrors["craft"].folders if folderName == name)


def test_a_missing_id_is_left_alone_in_every_mirror_and_reported(seeded, mirrors, full_sync):
    assert full_sync() == []
    # A SECOND SYNC GIVES TODOIST THE CRAFT LINKS THAT THE FIRST ONE CREATED
    full_sync()
    before = _state(seeded, mirrors)
    _by_hand(seeded, "projects", "P11.10 Relaunch")

    failures = full_sync()

    assert _state(seeded, mirrors) == before
    assert [mirror for mirror, _reason, _class in failures] == ["gdrive", "todoist", "craft"]
    for row in db.drifted_mirrors(seeded):
        assert "`aardvark adopt P11.10`" in row["last_failure_reason"]
        assert row["last_failure_class"] == background_sync.NOT_RENAMED


def test_an_id_that_todoist_does_not_mirror_is_no_warning_there(seeded, full_sync):
    _by_hand(seeded, "areas", "A11.10 Heart Clinic")
    assert [mirror for mirror, _reason, _class in full_sync()] == ["gdrive", "craft"]


def test_a_missing_id_that_was_never_synced_is_not_created(seeded, mirrors, full_sync):
    _by_hand(seeded, "projects", "P11.10 Relaunch")
    full_sync()
    assert not any("P11.10" in name for _id, name, _parent in mirrors["craft"].folders)
    assert not any("P11.10" in title for _id, title, _parent in mirrors["craft"].documents)
    assert not any("P11.10" in name for name, _parent in mirrors["gdrive"].folders.values())
    assert not any("P11.10" in name for _id, name, _parent in mirrors["todoist"].projects)
    # ITS NEIGHBOR IS STILL SYNCED
    assert any("P11.11 website" == name for _id, name, _parent in mirrors["todoist"].projects)


def test_a_missing_id_stays_in_the_index_document_of_its_category(seeded, mirrors, full_sync):
    """*even when the document has to be rewritten because a neighbor changed*"""
    full_sync()
    folderId = _craft_folder_id(mirrors, "A11.10 cardiologist")
    _by_hand(seeded, "areas", "A11.10 Heart Clinic")
    rename(log=log, dbConn=seeded, ref="A11.11", title="Orthodontist", interactive=False).get()

    full_sync()

    listing = next(
        body for body in reversed(mirrors["craft"].index_bodies()) if "A11.11 orthodontist" in body
    )
    assert f"[A11.10 cardiologist](craftdocs://openfolder?folderId={folderId}&" in listing


def test_a_missing_id_keeps_a_craft_move_that_is_not_finished(seeded, mirrors, full_sync):
    """*finishing the move deletes a folder, so it waits until the ID is adopted*"""
    full_sync()
    craft = mirrors["craft"]
    deleteFolder = craft.delete_folder

    def die(_folderId):
        raise RuntimeError("killed")

    craft.delete_folder = die
    rename(log=log, dbConn=seeded, ref="A11.10", title="Heart unit", interactive=False).get()
    full_sync()
    craft.delete_folder = deleteFolder
    idFolders = [folder for folder in craft.folders if folder[1].startswith("A11.10 ")]
    assert sorted(name for _id, name, _parent in idFolders) == ["A11.10 cardiologist", "A11.10 heart unit"]

    _by_hand(seeded, "areas", "A11.10 Heart Clinic")
    full_sync()
    assert [folder for folder in craft.folders if folder[1].startswith("A11.10 ")] == idFolders

    adopt(log=log, dbConn=seeded, interactive=False).get()
    full_sync()
    assert [name for _id, name, _parent in craft.folders if name.startswith("A11.10 ")] == ["A11.10 heart clinic"]


@pytest.mark.parametrize("level", ["category", "area", "domain"])
def test_a_missing_parent_is_reported_once_and_nothing_below_it_changes(seeded, mirrors, full_sync, level):
    full_sync()
    full_sync()
    before = _state(seeded, mirrors)
    folderPath = {
        "category": db.get_category(seeded, "projects", 11)["folder_path"],
        "area": db.get_area(seeded, "projects", 10)["folder_path"],
        "domain": db.get_system_folder(seeded, "root.projects")["folder_path"],
    }[level]
    shutil.move(folderPath, f"{folderPath} moved")

    failures = full_sync()

    assert _state(seeded, mirrors) == before
    assert len(failures) == 3
    for _mirror, reason, _class in failures:
        assert os.path.basename(folderPath) in reason
        assert "items were not" not in reason
        assert "P11.10" not in reason


def test_a_missing_parent_that_was_never_synced_is_not_created(seeded, mirrors, full_sync):
    folderPath = db.get_area(seeded, "areas", 10)["folder_path"]
    shutil.move(folderPath, f"{folderPath} moved")
    full_sync()
    names = [
        *(name for _id, name, _parent in mirrors["craft"].folders),
        *(name for name, _parent in mirrors["gdrive"].folders.values()),
        *(name for _id, name, _parent in mirrors["todoist"].projects),
    ]
    assert not [name for name in names if name.startswith("A1")]
    assert [name for name in names if name.startswith("P10-19")]


def test_an_unreadable_system_root_changes_nothing(seeded, mirrors, settings, full_sync, monkeypatch):
    full_sync()
    full_sync()
    before = _state(seeded, mirrors)
    listFolder = os.scandir

    def offline(folderPath):
        if folderPath == settings["system"]["root_path"]:
            raise OSError(5, "Input/output error")
        return listFolder(folderPath)

    monkeypatch.setattr(os, "scandir", offline)
    failures = full_sync()

    assert _state(seeded, mirrors) == before
    assert len(failures) == 3
    for _mirror, reason, _class in failures:
        assert "the system root" in reason and "Input/output error" in reason


def test_the_sync_after_an_adoption_gives_every_mirror_the_new_title(seeded, mirrors, full_sync):
    full_sync()
    projectId = next(pid for pid, name, _parent in mirrors["todoist"].projects if name == "P11.10 launch")
    driveId = next(fid for fid, (name, _parent) in mirrors["gdrive"].folders.items() if name == "P11.10 launch")
    _by_hand(seeded, "projects", "P11.10 Relaunch")
    full_sync()
    adopt(log=log, dbConn=seeded, ref="P11.10", interactive=False).get()

    assert full_sync() == []

    assert db.drifted_mirrors(seeded) == []
    assert (projectId, "P11.10 relaunch") in [(pid, name) for pid, name, _parent in mirrors["todoist"].projects]
    assert mirrors["gdrive"].folders[driveId][0] == "P11.10 relaunch"
    craftNames = [name for _id, name, _parent in mirrors["craft"].folders]
    assert "P11.10 relaunch" in craftNames and "P11.10 launch" not in craftNames


def test_todoist_writes_no_description_for_a_missing_id(seeded, mirrors, settings, full_sync):
    """*its folder path is out of date, so a link to it would be dead*"""
    full_sync()
    _by_hand(seeded, "projects", "P11.10 Relaunch")
    idRow = db.get_id(seeded, "projects", 11, 10)
    projectId = db.get_todoist_link(seeded, "id", str(idRow["id_id"]))["todoist_project_id"]
    worker = todoist_sync_module.todoist_sync(log=log, dbConn=seeded, settings=settings)
    worker.get()
    mirrors["todoist"].descriptionsSet.clear()
    # A CRAFT LINK THAT CHANGED AFTER THE TODOIST SYNC, AS A LATER PASS WOULD SEE IT
    db.upsert_craft_link(seeded, "id", str(idRow["id_id"]), craftUrl="craftdocs://changed")

    worker._sync_entity("id", str(idRow["id_id"]), projectId, idRow["folder_path"])

    assert mirrors["todoist"].descriptionsSet == []
