import logging
import os

import pytest
import yaml

from aardvark_jd import db, paths
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_id import add_id
from aardvark_jd.add_project import add_project
from aardvark_jd.initialiser import initialiser
from aardvark_jd.rename import rename
from aardvark_jd.search import search

log = logging.getLogger("test_rename")
log.addHandler(logging.NullHandler())


@pytest.fixture
def dbConn(tmp_path):
    settingsPath = str(tmp_path / "settings.yaml")
    with open(settingsPath, "w") as stream:
        yaml.safe_dump({"version": 1, "system": {"name": None, "root_path": None}}, stream)
    rootPath = initialiser(
        log=log, systemName="Test", parentPath=str(tmp_path), pathToSettingsFile=settingsPath,
    ).get()
    conn = db.get_connection(paths.find_db_path(rootPath))
    add_area(log=log, dbConn=conn, domain="areas", title="Health", description="d1").get()
    add_category(log=log, dbConn=conn, domain="areas", areaRef="A10", title="Doctors", description="d2").get()
    add_id(log=log, dbConn=conn, domain="areas", categoryRef="A11", title="Cardiologist", description="Dr Smith").get()
    yield conn
    conn.close()


def _rename(dbConn, ref, title, **kwargs):
    return rename(log=log, dbConn=dbConn, ref=ref, title=title, interactive=False, **kwargs).get()


def _snapshot(dbConn):
    """*every index row a rename could touch, plus every folder on disk*"""
    rows = [
        tuple(row) for table in ("areas", "categories", "ids", "system_folders", "dropbox_links")
        for row in dbConn.execute(f"SELECT * FROM {table}").fetchall()
    ]
    rootPath = os.path.dirname(db.get_system_folder(dbConn, "root.index")["folder_path"])
    onDisk = sorted(
        os.path.join(parent, name) for parent, names, _files in os.walk(rootPath) for name in names
    )
    return rows, onDisk


def test_rename_updates_the_folder_and_every_index_field(dbConn):
    before = db.get_id(dbConn, "areas", 11, 10)
    with open(f"{before['folder_path']}/notes.txt", "w") as stream:
        stream.write("kept")

    code, folderPath, details = _rename(dbConn, "A11.10", "Heart Clinic")

    after = db.get_id(dbConn, "areas", 11, 10)
    assert code == "A11.10"
    assert details == {"corrections": [], "suggestions": []}
    assert after["title"] == "Heart Clinic"
    assert after["folder_name"] == "A11.10_heart_clinic"
    assert after["folder_path"] == folderPath
    assert os.path.basename(folderPath) == "A11.10_heart_clinic"
    assert os.path.isfile(f"{folderPath}/notes.txt")
    assert not os.path.exists(before["folder_path"])
    # THE CODE, DESCRIPTION AND ROW IDENTITY DO NOT CHANGE
    for column in ("id_id", "category_id", "ac_number", "item_number", "description"):
        assert after[column] == before[column]


def test_rename_repoints_paths_indexed_beneath_the_folder(dbConn):
    oldPath = db.get_id(dbConn, "areas", 11, 10)["folder_path"]
    db.insert_system_folder(dbConn, "test.nested", "inner", f"{oldPath}/inner")

    _code, folderPath, _details = _rename(dbConn, "A11.10", "Heart Clinic")

    assert db.get_system_folder(dbConn, "test.nested")["folder_path"] == f"{folderPath}/inner"


def test_search_finds_the_new_title_and_not_the_old_one(dbConn):
    _rename(dbConn, "A11.10", "Heart Clinic")

    found = search(log=log, dbConn=dbConn, terms=["clinic"]).get()
    assert [(row["code"], row["title"]) for row in found] == [("A11.10", "Heart Clinic")]
    assert not search(log=log, dbConn=dbConn, terms=["cardiologist"]).get()


def test_rename_accepts_a_project_and_a_lower_case_ref(dbConn):
    add_area(log=log, dbConn=dbConn, domain="projects", title="Launches", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Website", description="d").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Relaunch", templateName="blank").get()

    code, folderPath, _details = _rename(dbConn, "p11.10", "Second Launch")

    assert code == "P11.10"
    assert os.path.isfile(f"{folderPath}/README.md")
    assert db.get_id(dbConn, "projects", 11, 10)["title"] == "Second Launch"


@pytest.mark.parametrize("ref,message", [
    ("A10-19", "IDs only"),
    ("A11", "IDs only"),
    ("root.areas", "IDs only"),
    ("", "IDs only"),
    ("A11.00", "reserved"),
    ("A11.09", "reserved"),
    ("A11.55", "no ID 'A11.55'"),
])
def test_refused_refs_change_nothing(dbConn, ref, message):
    before = _snapshot(dbConn)
    with pytest.raises(ValueError, match=message):
        _rename(dbConn, ref, "Heart Clinic")
    assert _snapshot(dbConn) == before


@pytest.mark.parametrize("title", [
    "", "   ", "Heart/Clinic", "/",
    "Heart\nClinic", "Heart\x1b[2JClinic", "Heart\x00Clinic", "Heart\x7fClinic", "Heart\tClinic",
    "Heart\u202eClinic", "Heart\u2028Clinic", "Heart\ud800Clinic",
    "x" * 249, "é" * 124 + "x",
])
def test_invalid_titles_change_nothing(dbConn, title):
    before = _snapshot(dbConn)
    with pytest.raises(ValueError, match="title"):
        _rename(dbConn, "A11.10", title)
    assert _snapshot(dbConn) == before


@pytest.mark.parametrize("title", ["x" * 248, "é" * 124, "Dr 👩\u200d⚕️", "Heart\u00a0clinic"])
def test_long_and_unicode_titles_that_fit_are_accepted(dbConn, title):
    """*`A11.10_` is 7 bytes, so 248 more fill a 255-byte folder name exactly*"""
    _code, folderPath, _details = _rename(dbConn, "A11.10", title)
    assert os.path.isdir(folderPath)
    assert db.get_id(dbConn, "areas", 11, 10)["title"] == title


@pytest.mark.parametrize("corrected", ["Heart/Clinic", "Heart\x1bClinic", "x" * 300, ""])
def test_a_title_the_spell_check_makes_invalid_changes_nothing(dbConn, monkeypatch, corrected):
    from aardvark_jd import spell_check

    monkeypatch.setattr(
        spell_check, "checked_title_details",
        lambda *args, **kwargs: {"title": corrected, "corrections": [], "suggestions": []},
    )
    before = _snapshot(dbConn)
    with pytest.raises(ValueError, match="title"):
        _rename(dbConn, "A11.10", "Heart Clinic")
    assert _snapshot(dbConn) == before


def test_a_capitals_only_change_updates_the_title_and_keeps_the_folder(dbConn):
    before = db.get_id(dbConn, "areas", 11, 10)
    db.upsert_dropbox_link(dbConn, before["folder_path"], "https://dropbox.example/kept")

    _code, folderPath, _details = _rename(dbConn, "A11.10", "CARDIOLOGIST")

    # A SECOND CONNECTION SEES ONLY WHAT WAS COMMITTED
    rootPath = os.path.dirname(db.get_system_folder(dbConn, "root.index")["folder_path"])
    otherConn = db.get_connection(paths.find_db_path(rootPath))
    assert db.get_id(otherConn, "areas", 11, 10)["title"] == "CARDIOLOGIST"
    otherConn.close()
    assert folderPath == before["folder_path"]
    assert os.path.isdir(folderPath)
    assert db.get_dropbox_link(dbConn, folderPath)["dropbox_url"] == "https://dropbox.example/kept"


def test_a_failed_folder_rename_restores_the_title_name_and_path(dbConn, monkeypatch):
    before = db.get_id(dbConn, "areas", 11, 10)
    db.upsert_dropbox_link(dbConn, before["folder_path"], "https://dropbox.example/kept")

    def refuse(_source, _destination):
        raise PermissionError("folder is locked")

    monkeypatch.setattr(os, "rename", refuse)
    with pytest.raises(ValueError, match="folder is locked"):
        _rename(dbConn, "A11.10", "Heart Clinic")

    after = db.get_id(dbConn, "areas", 11, 10)
    for column in ("title", "folder_name", "folder_path"):
        assert after[column] == before[column]
    assert os.path.isdir(before["folder_path"])
    assert search(log=log, dbConn=dbConn, terms=["cardiologist"]).get()
    assert db.get_dropbox_link(dbConn, before["folder_path"])


def test_an_existing_folder_at_the_new_name_is_never_overwritten(dbConn):
    before = db.get_id(dbConn, "areas", 11, 10)
    os.makedirs(f"{os.path.dirname(before['folder_path'])}/A11.10_heart_clinic")

    with pytest.raises(ValueError, match="already exists"):
        _rename(dbConn, "A11.10", "Heart Clinic")
    assert db.get_id(dbConn, "areas", 11, 10)["title"] == "Cardiologist"


def test_rename_forgets_dropbox_links_at_and_below_the_old_path(dbConn):
    oldPath = db.get_id(dbConn, "areas", 11, 10)["folder_path"]
    parentPath = os.path.dirname(oldPath)
    for path in (oldPath, f"{oldPath}/inner", parentPath):
        db.upsert_dropbox_link(dbConn, path, "https://dropbox.example/x")

    _rename(dbConn, "A11.10", "Heart Clinic")

    assert db.get_dropbox_link(dbConn, oldPath) is None
    assert db.get_dropbox_link(dbConn, f"{oldPath}/inner") is None
    assert db.get_dropbox_link(dbConn, parentPath) is not None


def test_rename_reports_suspect_tokens_the_way_add_id_does(dbConn):
    _code, _path, details = _rename(dbConn, "A11.10", "Aadvark notes")
    assert details["corrections"] == []
    assert [suggestion["token"] for suggestion in details["suggestions"]] == ["Aadvark"]
