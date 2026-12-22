"""*adopting ID folders that were renamed by hand, and refusing the cases that are not clear*"""

import hashlib
import io
import logging
import os
import sqlite3
import sys
import unicodedata

import pytest
import yaml

from aardvark_jd import adopt as adopt_module
from aardvark_jd import change_dir, db, dropbox_client, hand_renames, locate, paths
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_id import add_id
from aardvark_jd.add_project import add_project
from aardvark_jd.adopt import adopt
from aardvark_jd.archive import archive
from aardvark_jd.initialiser import initialiser
from aardvark_jd.rename import rename
from aardvark_jd.search import search

log = logging.getLogger("test_adopt")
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
    for title in ("Cardiologist", "Dentist"):
        add_id(log=log, dbConn=conn, domain="areas", categoryRef="A11", title=title, description="d3").get()
    yield conn
    conn.close()


@pytest.fixture
def unreadable():
    """*take away every permission on a folder, and give them back afterwards*"""
    locked = []

    def lock(folderPath):
        os.chmod(folderPath, 0)
        locked.append(folderPath)
        if os.access(folderPath, os.R_OK):
            pytest.skip("this user can read every folder")

    yield lock
    for folderPath in locked:
        os.chmod(folderPath, 0o755)


def _adopt(dbConn, ref=None, interactive=False):
    return adopt(log=log, dbConn=dbConn, ref=ref, interactive=interactive).get()


def _row(dbConn, itemNumber=10, domain="areas"):
    return db.get_id(dbConn, domain, 11, itemNumber)


def _by_hand(dbConn, newName, itemNumber=10, domain="areas"):
    """*rename an ID's folder the way Finder does, behind aardvark's back*"""
    oldPath = _row(dbConn, itemNumber, domain)["folder_path"]
    newPath = f"{os.path.dirname(oldPath)}/{newName}"
    os.rename(oldPath, newPath)
    return newPath


def _names_beside(folderPath):
    return sorted(os.listdir(os.path.dirname(folderPath)))


def _root(dbConn):
    return os.path.dirname(db.get_system_folder(dbConn, "root.index")["folder_path"])


def _snapshot(dbConn):
    """*the bytes of every file in the system, the index included, and the name of every folder*"""
    snapshot = {}
    for parent, folderNames, fileNames in os.walk(_root(dbConn)):
        for name in folderNames:
            snapshot[os.path.join(parent, name)] = "folder"
        for name in fileNames:
            if os.path.islink(os.path.join(parent, name)):
                snapshot[os.path.join(parent, name)] = "link"
                continue
            with open(os.path.join(parent, name), "rb") as stream:
                snapshot[os.path.join(parent, name)] = hashlib.sha256(stream.read()).hexdigest()
    return snapshot


def _assert_scan_and_ref_change_nothing(dbConn, message, ref="A11.10"):
    """*the same unclear case, asked for by ref and found by a scan*"""
    before = _snapshot(dbConn)
    assert any(path.endswith("aardvark.db") for path in before)

    with pytest.raises(ValueError, match=message) as excInfo:
        _adopt(dbConn, ref)
    adopted, notAdopted, _warnings = _adopt(dbConn)

    assert adopted == []
    assert str(excInfo.value) in [str(problem) for problem in notAdopted]
    assert _snapshot(dbConn) == before
    return notAdopted


# ---------------------------------------------------------------- the clear cases

def test_adopting_a_renamed_folder_updates_the_index_and_normalizes_the_folder(dbConn):
    before = _row(dbConn)
    with open(f"{before['folder_path']}/notes.txt", "w") as stream:
        stream.write("kept")
    db.upsert_dropbox_link(dbConn, before["folder_path"], "https://dropbox.example/old")
    _by_hand(dbConn, "A11.10 Heart Clinic")

    adopted, notAdopted, warnings = _adopt(dbConn, "a11.10")

    after = _row(dbConn)
    assert [(item.code, item.folderPath) for item in adopted] == [("A11.10", after["folder_path"])]
    assert (notAdopted, warnings) == ([], [])
    assert (after["title"], after["folder_name"]) == ("Heart Clinic", "A11.10_heart_clinic")
    assert after["folder_path"] == f"{os.path.dirname(before['folder_path'])}/A11.10_heart_clinic"
    assert "A11.10_heart_clinic" in _names_beside(after["folder_path"])
    assert "A11.10 Heart Clinic" not in _names_beside(after["folder_path"])
    assert os.path.isfile(f"{after['folder_path']}/notes.txt")
    assert db.get_dropbox_link(dbConn, before["folder_path"]) is None
    for column in ("id_id", "category_id", "ac_number", "item_number", "description"):
        assert after[column] == before[column]


def test_cd_open_search_rename_and_archive_work_after_an_adoption(dbConn):
    _by_hand(dbConn, "A11.10 Heart Clinic")
    with pytest.raises(ValueError):
        change_dir.resolve_path(dbConn, "A11.10")

    _adopt(dbConn, "A11.10")

    folderPath = _row(dbConn)["folder_path"]
    assert change_dir.resolve_path(dbConn, "A11.10") == folderPath
    entityType, _key, _path, label = locate.entity_for_path(dbConn, folderPath)
    assert (entityType, label) == ("id", "Heart Clinic")
    assert [row["code"] for row in search(log=log, dbConn=dbConn, terms=["clinic"]).get()] == ["A11.10"]
    assert not search(log=log, dbConn=dbConn, terms=["cardiologist"]).get()

    _code, renamedPath, _details = rename(
        log=log, dbConn=dbConn, ref="A11.10", title="Heart unit", interactive=False,
    ).get()
    assert os.path.isdir(renamedPath)
    _code, archivedPath, _warnings = archive(log=log, dbConn=dbConn, ref="A11.10", settings={}).get()
    assert os.path.isdir(archivedPath)


def test_a_project_is_adopted_too(dbConn):
    add_area(log=log, dbConn=dbConn, domain="projects", title="Launches", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Website", description="d").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Relaunch", templateName="blank").get()
    _by_hand(dbConn, "P11.10_Second_Launch", domain="projects")

    adopted, _notAdopted, _warnings = _adopt(dbConn)

    assert [item.code for item in adopted] == ["P11.10"]
    assert _row(dbConn, domain="projects")["title"] == "Second Launch"


@pytest.mark.parametrize("folderName,title,normalized", [
    ("A11.10_heart_clinic", "heart clinic", "A11.10_heart_clinic"),
    ("A11.10_Heart  Clinic ", "Heart Clinic", "A11.10_heart_clinic"),
    ("a11.10 Heart Clinic", "Heart Clinic", "A11.10_heart_clinic"),
    ("A.11.10 Heart Clinic", "Heart Clinic", "A11.10_heart_clinic"),
    ("A11.10 2 Clinics", "2 Clinics", "A11.10_2_clinics"),
    ("A11.10 - Heart Clinic", "Heart Clinic", "A11.10_heart_clinic"),
    ("A11.10-Heart-Clinic", "Heart-Clinic", "A11.10_heart-clinic"),
    ("A11.10. Heart Clinic", "Heart Clinic", "A11.10_heart_clinic"),
    ("A11.10: \u2013 \u2014_Heart Clinic", "Heart Clinic", "A11.10_heart_clinic"),
    (unicodedata.normalize("NFD", "A11.10 Café"), "Café", "A11.10_café"),
])
def test_the_title_comes_from_the_folder_name(dbConn, folderName, title, normalized):
    _by_hand(dbConn, folderName)
    _adopt(dbConn, "A11.10")
    assert (_row(dbConn)["title"], _row(dbConn)["folder_name"]) == (title, normalized)
    assert os.path.isdir(_row(dbConn)["folder_path"])


@pytest.mark.parametrize("folderName", ["A11.10 cardiologist", "A11.10_CARDIOLOGIST"])
def test_the_same_slug_keeps_the_stored_title(dbConn, folderName):
    _by_hand(dbConn, folderName)

    adopted, _notAdopted, _warnings = _adopt(dbConn)

    assert [item.code for item in adopted] == ["A11.10"]
    assert _row(dbConn)["title"] == "Cardiologist"
    assert "A11.10_cardiologist" in _names_beside(_row(dbConn)["folder_path"])


def test_a_stored_title_that_starts_with_a_separator_is_kept(dbConn):
    add_id(log=log, dbConn=dbConn, domain="areas", categoryRef="A11", title="-20 freezer", description="d").get()
    _by_hand(dbConn, "A11.12_-20_FREEZER", itemNumber=12)
    _adopt(dbConn, "A11.12")
    assert (_row(dbConn, 12)["title"], _row(dbConn, 12)["folder_name"]) == ("-20 freezer", "A11.12_-20_freezer")


def test_a_capitals_only_rename_is_detected_and_keeps_its_dropbox_link(dbConn):
    """*on a case-insensitive disk the recorded path still opens, so only a listing shows it*"""
    before = _row(dbConn)
    db.upsert_dropbox_link(dbConn, before["folder_path"], "https://dropbox.example/kept")
    _by_hand(dbConn, "A11.10_Cardiologist")
    assert _adopt(dbConn, "A11.10")[0]
    assert "A11.10_cardiologist" in _names_beside(before["folder_path"])
    assert _row(dbConn)["folder_path"] == before["folder_path"]
    assert db.get_dropbox_link(dbConn, before["folder_path"])


def test_a_folder_that_differs_only_in_unicode_form_is_not_a_rename(dbConn):
    add_id(log=log, dbConn=dbConn, domain="areas", categoryRef="A11", title="Café", description="d").get()
    composed = _row(dbConn, 12)["folder_path"]
    os.rename(composed, unicodedata.normalize("NFD", composed))
    if not os.path.isdir(composed):
        pytest.skip("this disk treats the two forms as different names")
    assert _adopt(dbConn) == ([], [], [])


def test_a_scan_adopts_the_clear_cases_and_lists_the_rest(dbConn):
    _by_hand(dbConn, "A11.10 Heart Clinic")
    os.mkdir(_by_hand(dbConn, "A11.11 Teeth", itemNumber=11) + " copy")

    adopted, notAdopted, _warnings = _adopt(dbConn)

    assert [item.code for item in adopted] == ["A11.10"]
    assert [problem.code for problem in notAdopted] == ["A11.11"]
    assert _row(dbConn, 11)["title"] == "Dentist"


def test_a_scan_adopts_every_id_that_still_has_a_folder_with_its_code(dbConn):
    _by_hand(dbConn, "A11.10 Heart Clinic")
    _by_hand(dbConn, "A11.11 Teeth", itemNumber=11)
    adopted, notAdopted, _warnings = _adopt(dbConn)
    assert ([item.code for item in adopted], notAdopted) == (["A11.10", "A11.11"], [])


@pytest.mark.parametrize("ref", [None, "A11.10"])
def test_nothing_renamed_means_nothing_changed(dbConn, ref):
    before = _snapshot(dbConn)
    assert _adopt(dbConn, ref) == ([], [], [])
    assert _snapshot(dbConn) == before


# ---------------------------------------------------------------- the unclear cases

@pytest.mark.parametrize("ref,message", [
    ("A10-19", "IDs only"), ("A11", "IDs only"), ("root.areas", "IDs only"),
    ("A11.05", "reserved"), ("A11.55", "no ID 'A11.55'"),
])
def test_refused_refs_change_nothing(dbConn, ref, message):
    before = _snapshot(dbConn)
    with pytest.raises(ValueError, match=message):
        _adopt(dbConn, ref)
    assert _snapshot(dbConn) == before


@pytest.mark.parametrize("folderName", ["cardiologist", "Cardiologist", "A11.12_cardiologist"])
def test_a_changed_or_removed_code_is_reported(dbConn, folderName):
    _by_hand(dbConn, folderName)
    problems = _assert_scan_and_ref_change_nothing(dbConn, "code was changed or removed")
    assert [(problem.kind, problem.folderNames) for problem in problems] == [("code_changed", [folderName])]
    assert "A11.10" in str(problems[0])


def test_a_new_code_that_belongs_to_another_id_is_a_conflict(dbConn):
    _by_hand(dbConn, "A11.11_cardiologist")
    problems = _assert_scan_and_ref_change_nothing(dbConn, "belongs to 'Dentist'")
    assert [problem.kind for problem in problems] == ["code_changed"]


def test_a_new_code_that_is_reserved_is_a_conflict(dbConn):
    _by_hand(dbConn, "A11.05_cardiologist")
    _assert_scan_and_ref_change_nothing(dbConn, "reserved")


def test_an_id_never_takes_over_the_folder_of_another_missing_id(dbConn):
    """*`A11.11` is gone and the cardiologist's folder carries its code, so neither ID is clear*"""
    os.rmdir(_row(dbConn, 11)["folder_path"])
    _by_hand(dbConn, "A11.11_cardiologist")

    _assert_scan_and_ref_change_nothing(dbConn, "belongs to 'Dentist'")
    problems = _assert_scan_and_ref_change_nothing(dbConn, "Cardiologist", ref="A11.11")

    assert sorted(problem.code for problem in problems) == ["A11.10", "A11.11"]


def test_a_scan_does_not_guess_when_a_sibling_has_lost_its_folder(dbConn):
    """*the cardiologist's folder was given the dentist's code and a new title, and the dentist's own is gone*"""
    os.rmdir(_row(dbConn, 11)["folder_path"])
    _by_hand(dbConn, "A11.11_gamma")
    before = _snapshot(dbConn)

    adopted, notAdopted, _warnings = _adopt(dbConn)

    assert adopted == []
    assert [(problem.code, problem.kind) for problem in notAdopted] == [
        ("A11.10", "missing"), ("A11.11", "code_changed"),
    ]
    assert "A11.10" in str(notAdopted[1]) and "`aardvark adopt A11.11`" in str(notAdopted[1])
    assert _snapshot(dbConn) == before


def test_a_ref_adopts_although_a_sibling_has_lost_its_folder(dbConn):
    """*the user has named the ID, and a sibling that was deleted for good must not block it*"""
    os.rmdir(_row(dbConn, 11)["folder_path"])
    _by_hand(dbConn, "A11.10 Heart Clinic")
    adopted, _notAdopted, _warnings = _adopt(dbConn, "A11.10")
    assert [item.code for item in adopted] == ["A11.10"]
    assert _row(dbConn)["title"] == "Heart Clinic"


def test_a_scan_adopts_an_unchanged_title_although_a_sibling_has_lost_its_folder(dbConn):
    os.rmdir(_row(dbConn, 11)["folder_path"])
    _by_hand(dbConn, "A11.10 Cardiologist")
    assert [item.code for item in _adopt(dbConn)[0]] == ["A11.10"]


@pytest.mark.parametrize("isBroken", [False, True])
def test_a_link_is_never_adopted(dbConn, tmp_path, isBroken):
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.rmdir(_row(dbConn)["folder_path"])
    os.symlink(target, f"{os.path.dirname(_row(dbConn)['folder_path'])}/A11.10 Heart Clinic")
    if isBroken:
        target.rmdir()
    problems = _assert_scan_and_ref_change_nothing(dbConn, "is a link")
    assert [problem.kind for problem in problems] == ["link"]


@pytest.mark.parametrize("isBroken", [False, True])
def test_a_recorded_folder_that_is_a_link_is_in_place(dbConn, tmp_path, isBroken):
    """*a broken link is one whose target is, for example, on a disk that is offline*"""
    folderPath = _row(dbConn)["folder_path"]
    os.rename(folderPath, tmp_path / "elsewhere")
    os.symlink(tmp_path / "elsewhere", folderPath)
    if isBroken:
        os.rmdir(tmp_path / "elsewhere")
    before = _snapshot(dbConn)
    assert _adopt(dbConn) == ([], [], [])
    assert _adopt(dbConn, "A11.10") == ([], [], [])
    assert hand_renames.survey(dbConn).leftAlone == frozenset()
    assert _snapshot(dbConn) == before


def test_a_file_with_the_code_is_not_a_folder_to_adopt(dbConn):
    folderPath = _by_hand(dbConn, "A11.10 Heart Clinic")
    with open(f"{os.path.dirname(folderPath)}/A11.10 notes.txt", "w") as stream:
        stream.write("not a folder")
    assert _adopt(dbConn, "A11.10")[0]
    assert _row(dbConn)["title"] == "Heart Clinic"


def test_two_folders_with_the_code_are_both_listed(dbConn):
    second = _by_hand(dbConn, "A11.10 Heart Clinic").replace("Clinic", "Unit")
    os.mkdir(second)
    problems = _assert_scan_and_ref_change_nothing(dbConn, "2 folders")
    assert problems[0].kind == "duplicate"
    assert problems[0].folderNames == ["A11.10 Heart Clinic", "A11.10 Heart Unit"]


def test_an_extra_folder_beside_the_recorded_one_is_only_a_warning(dbConn):
    os.mkdir(f"{os.path.dirname(_row(dbConn)['folder_path'])}/A11.10 copy")
    before = _snapshot(dbConn)
    for ref in ("A11.10", None):
        adopted, notAdopted, warnings = _adopt(dbConn, ref)
        assert (adopted, notAdopted) == ([], [])
        assert len(warnings) == 1
        assert "A11.10_cardiologist" in warnings[0] and "A11.10 copy" in warnings[0]
    assert _snapshot(dbConn) == before


def test_no_matching_folder_is_reported_and_the_row_is_kept(dbConn):
    parentPath = os.path.dirname(_row(dbConn)["folder_path"])
    os.rmdir(_row(dbConn)["folder_path"])
    with open(f"{parentPath}/A11.10 notes.txt", "w") as stream:
        stream.write("a file is not a folder")
    os.mkdir(f"{parentPath}/A11.100 something else")
    problems = _assert_scan_and_ref_change_nothing(dbConn, "no folder")
    assert [problem.kind for problem in problems] == ["missing"]
    assert _row(dbConn)["title"] == "Cardiologist"


def test_normalizing_never_collides_with_an_existing_item(dbConn):
    folderPath = _by_hand(dbConn, "A11.10 Heart Clinic")
    with open(f"{os.path.dirname(folderPath)}/A11.10_heart_clinic", "w") as stream:
        stream.write("in the way")
    problems = _assert_scan_and_ref_change_nothing(dbConn, "already")
    assert [problem.kind for problem in problems] == ["name_taken"]


def test_normalizing_does_not_replace_a_link_to_the_folder_itself(dbConn):
    folderPath = _by_hand(dbConn, "A11.10 Heart Clinic")
    os.symlink(folderPath, f"{os.path.dirname(folderPath)}/A11.10_heart_clinic")
    _assert_scan_and_ref_change_nothing(dbConn, "2 folders")


@pytest.mark.parametrize("folderName", ["A11.10", "A11.10_", "A11.10 Heart\x1bClinic"])
def test_a_folder_name_without_a_usable_title_is_refused(dbConn, folderName):
    _by_hand(dbConn, folderName)
    problems = _assert_scan_and_ref_change_nothing(dbConn, "title")
    assert [problem.kind for problem in problems] == ["invalid_title"]


@pytest.mark.parametrize("level", ["category", "area", "domain"])
def test_a_renamed_parent_is_reported_once(dbConn, level):
    recordedPath = {
        "category": db.get_category(dbConn, "areas", 11)["folder_path"],
        "area": db.get_area(dbConn, "areas", 10)["folder_path"],
        "domain": db.get_system_folder(dbConn, "root.areas")["folder_path"],
    }[level]
    os.rename(recordedPath, f"{os.path.dirname(recordedPath)}/renamed by hand")
    problems = _assert_scan_and_ref_change_nothing(dbConn, "is missing")
    assert [problem.kind for problem in problems] == ["parent_missing"]
    assert os.path.basename(recordedPath) in str(problems[0])


def test_an_unreadable_parent_is_reported_once(dbConn, unreadable):
    unreadable(db.get_category(dbConn, "areas", 11)["folder_path"])
    adopted, notAdopted, _warnings = _adopt(dbConn)
    assert adopted == []
    assert [problem.kind for problem in notAdopted] == ["parent_missing"]
    assert "cannot be read" in str(notAdopted[0])


def test_an_error_without_a_text_is_named_by_its_type(dbConn, monkeypatch):
    listFolder = os.scandir

    def refuse(folderPath):
        if os.path.basename(folderPath).startswith("A11_"):
            raise PermissionError
        return listFolder(folderPath)

    monkeypatch.setattr(os, "scandir", refuse)
    assert "cannot be read (PermissionError)" in str(_adopt(dbConn)[1][0])


# ---------------------------------------------------------------- a disk that ignores capitals

@pytest.fixture
def forgivingDisk(monkeypatch):
    """*every path opens, as the recorded one does on macOS after a rename that changes only capitals*"""
    for check in ("exists", "lexists", "isdir"):
        monkeypatch.setattr(os.path, check, lambda _path: True)


def test_a_recorded_name_has_to_match_the_listing_and_not_only_open(forgivingDisk):
    siblingNames = frozenset({"A11.10_Cardiologist"})
    assert hand_renames.recorded_name_on_disk("/x/A11.10_cardiologist", siblingNames) is None
    assert hand_renames.recorded_name_on_disk("/x/A11.10_Cardiologist", siblingNames) == "A11.10_Cardiologist"


@pytest.mark.parametrize("opens", [True, False])
def test_another_unicode_form_counts_only_if_the_recorded_path_opens(monkeypatch, opens):
    monkeypatch.setattr(os.path, "isdir", lambda _path: opens)
    decomposed = unicodedata.normalize("NFD", "A11.10_café")
    found = hand_renames.recorded_name_on_disk("/x/A11.10_café", frozenset({decomposed}))
    assert found == (decomposed if opens else None)


def test_a_survey_finds_a_capitals_only_rename_although_the_recorded_path_opens(dbConn, forgivingDisk):
    _by_hand(dbConn, "A11.10_Cardiologist")
    found = hand_renames.survey(dbConn)
    assert [row["item_number"] for row in found.missingIds.values()] == [10]


def test_a_survey_accepts_another_unicode_form_if_the_recorded_path_opens(dbConn, forgivingDisk):
    add_id(log=log, dbConn=dbConn, domain="areas", categoryRef="A11", title="Café", description="d").get()
    _by_hand(dbConn, unicodedata.normalize("NFD", "A11.12_café"), itemNumber=12)
    assert hand_renames.survey(dbConn).missingIds == {}


def test_a_survey_lists_the_system_root_once(dbConn, monkeypatch):
    listed = []
    listFolder = os.scandir
    monkeypatch.setattr(os, "scandir", lambda folderPath: listed.append(folderPath) or listFolder(folderPath))
    hand_renames.survey(dbConn)
    assert listed.count(_root(dbConn)) == 1
    assert len(listed) == len(set(listed))


def test_an_adoption_reads_the_recorded_paths_once(dbConn, monkeypatch):
    reads = []
    readRows = db.entity_rows_for_path_prefix
    monkeypatch.setattr(db, "entity_rows_for_path_prefix", lambda conn: reads.append(1) or readRows(conn))
    for itemNumber in (10, 11):
        os.rmdir(_row(dbConn, itemNumber)["folder_path"])
    assert len(_adopt(dbConn)[1]) == 2
    assert len(reads) == 1


# ---------------------------------------------------------------- failures and crashes

def test_a_refused_folder_rename_restores_the_index(dbConn, monkeypatch):
    folderPath = _by_hand(dbConn, "A11.10 Heart Clinic")
    before = _row(dbConn)

    def refuse(_source, _destination):
        raise PermissionError("folder is locked")

    monkeypatch.setattr(os, "rename", refuse)
    with pytest.raises(ValueError, match="folder is locked"):
        _adopt(dbConn, "A11.10")

    for column in ("title", "folder_name", "folder_path"):
        assert _row(dbConn)[column] == before[column]
    assert os.path.isdir(folderPath)


@pytest.mark.parametrize("diedBeforeTheMove", [True, False])
def test_adopting_again_repairs_a_crash_around_the_folder_rename(dbConn, monkeypatch, diedBeforeTheMove):
    """*killing the process skips every handler, so the crash is not an `Exception`*"""
    class killed(BaseException):
        pass

    moveFolder = os.rename

    def die(source, destination):
        if not diedBeforeTheMove:
            moveFolder(source, destination)
        raise killed()

    recordedPath = _row(dbConn)["folder_path"]
    db.upsert_dropbox_link(dbConn, recordedPath, "https://dropbox.example/old")
    _by_hand(dbConn, "A11.10 Heart Clinic")
    monkeypatch.setattr(os, "rename", die)
    with pytest.raises(killed):
        _adopt(dbConn, "A11.10")
    dbConn.rollback()
    monkeypatch.setattr(os, "rename", moveFolder)

    _adopted, notAdopted, _warnings = _adopt(dbConn, "A11.10")

    assert notAdopted == []
    assert _row(dbConn)["title"] == "Heart Clinic"
    assert "A11.10_heart_clinic" in _names_beside(_row(dbConn)["folder_path"])
    assert db.get_dropbox_link(dbConn, recordedPath) is None
    assert _adopt(dbConn) == ([], [], [])


def test_a_database_error_leaves_no_half_made_change(dbConn, monkeypatch):
    # THE NAME IS STANDARD ALREADY, SO ONLY THE INDEX HAS TO CHANGE
    _by_hand(dbConn, "A11.10_heart_clinic")
    before = _snapshot(dbConn)

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "delete_dropbox_links_with_prefix", locked)
    with pytest.raises(sqlite3.OperationalError):
        _adopt(dbConn, "A11.10")

    assert not dbConn.in_transaction
    assert _snapshot(dbConn) == before


def test_a_sync_makes_a_forgotten_dropbox_link_again(dbConn, tmp_path):
    """*so losing the cached links when the folder rename is refused does no harm*"""
    class fake_dropbox:
        def shared_link(self, dropboxPath):
            return f"https://dropbox.example{dropboxPath}"

    folderPath = _row(dbConn)["folder_path"]
    assert db.get_dropbox_link(dbConn, folderPath) is None
    url = dropbox_client.url_for_path(dbConn, fake_dropbox(), str(tmp_path), folderPath, log)
    assert url.endswith("/A11.10_cardiologist")
    assert db.get_dropbox_link(dbConn, folderPath)["dropbox_url"] == url


# ---------------------------------------------------------------- the prompt

def test_the_prompt_offers_the_title_and_accepts_an_edit(dbConn, monkeypatch):
    offered = []

    def answer(_code, title):
        offered.append(title)
        return "Cardiac clinic"

    monkeypatch.setattr(adopt_module, "_edit_title", answer)
    _by_hand(dbConn, "A11.10 Heart Clinic")
    _adopt(dbConn, "A11.10", interactive=True)
    assert offered == ["Heart Clinic"]
    assert _row(dbConn)["title"] == "Cardiac clinic"
    assert _row(dbConn)["folder_name"] == "A11.10_cardiac_clinic"


@pytest.mark.parametrize("replies,title", [([""], "Heart Clinic"), (["a/b", "Heart Unit"], "Heart Unit")])
def test_return_accepts_the_title_and_an_invalid_one_is_asked_again(dbConn, monkeypatch, replies, title):
    answers = iter(replies)
    monkeypatch.setattr("builtins.input", lambda *_args: next(answers))
    _by_hand(dbConn, "A11.10 Heart Clinic")
    _adopt(dbConn, "A11.10", interactive=True)
    assert _row(dbConn)["title"] == title


def test_a_refused_folder_rename_gives_a_message_that_is_safe_to_print(dbConn, monkeypatch):
    def refuse(_source, _target):
        raise OSError("no\x1b[2J access")

    _by_hand(dbConn, "A11.10 Heart Clinic")
    monkeypatch.setattr(os, "rename", refuse)
    _adopted, notAdopted, _warnings = _adopt(dbConn)
    assert notAdopted[0].kind == "not_renamed"
    assert "\x1b" not in str(notAdopted[0])
    assert _row(dbConn)["title"] == "Cardiologist"


def test_a_rejected_title_is_offered_again_as_it_was_typed(dbConn, monkeypatch):
    offered, replies = [], iter(["Heart/Unit", "Heart Unit"])

    def answer(_code, title):
        offered.append(title)
        return next(replies)

    monkeypatch.setattr(adopt_module, "_edit_title", answer)
    _by_hand(dbConn, "A11.10 Heart Clinic")
    _adopt(dbConn, "A11.10", interactive=True)
    assert offered == ["Heart Clinic", "Heart/Unit"]
    assert _row(dbConn)["title"] == "Heart Unit"


@pytest.mark.parametrize("hasReadline", [True, False])
def test_the_prompt_never_shows_a_control_character(dbConn, monkeypatch, hasReadline):
    shown = []

    class fake_readline:
        hook = None

        def set_startup_hook(self, hook=None):
            self.hook = hook

        def insert_text(self, text):
            shown.append(text)

    editor = fake_readline() if hasReadline else None

    def read_line(prompt=""):
        shown.append(prompt)
        if editor and editor.hook:
            editor.hook()
        return ""

    monkeypatch.setattr(adopt_module, "readline", editor)
    monkeypatch.setattr("builtins.input", read_line)
    _by_hand(dbConn, "A11.10 Heart\x1b[2J Clinic")
    _adopt(dbConn, "A11.10", interactive=True)
    assert "\x1b" not in "".join(shown)
    assert "Heart[2J Clinic" in "".join(shown)
    assert _row(dbConn)["title"] == "Heart[2J Clinic"


def test_accepting_the_prompt_keeps_a_stored_title_exactly(dbConn, monkeypatch):
    """*the prompt shows the no-break space as a space, but the title did not change*"""
    rename(log=log, dbConn=dbConn, ref="A11.10", title="Heart\u00a0clinic", interactive=False).get()
    monkeypatch.setattr("builtins.input", lambda *_args: "Heart clinic")
    _by_hand(dbConn, "A11.10_HEART CLINIC")
    _adopt(dbConn, "A11.10", interactive=True)
    assert _row(dbConn)["title"] == "Heart\u00a0clinic"


def test_ending_the_input_at_the_prompt_skips_the_id(dbConn, monkeypatch):
    def end_of_input(*_args):
        raise EOFError

    monkeypatch.setattr("builtins.input", end_of_input)
    _by_hand(dbConn, "A11.10 Heart Clinic")
    before = _snapshot(dbConn)
    _adopted, notAdopted, _warnings = _adopt(dbConn, interactive=True)
    assert [problem.kind for problem in notAdopted] == ["skipped"]
    assert _snapshot(dbConn) == before


def test_no_terminal_means_no_prompt_and_no_spell_check(dbConn, monkeypatch):
    def no_prompt(*_args):
        raise AssertionError("must not prompt")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    _by_hand(dbConn, "A11.10 Aadvark notes")
    _adopt(dbConn, "A11.10", interactive=None)
    assert _row(dbConn)["title"] == "Aadvark notes"


# ---------------------------------------------------------------- `rename`

@pytest.mark.parametrize("title", ["Heart unit", "CARDIOLOGIST"])
def test_rename_suggests_adopt_when_the_recorded_folder_is_missing(dbConn, title):
    _by_hand(dbConn, "A11.10 Heart Clinic")
    before = _snapshot(dbConn)
    with pytest.raises(ValueError, match="aardvark adopt A11.10"):
        rename(log=log, dbConn=dbConn, ref="A11.10", title=title, interactive=False).get()
    assert _snapshot(dbConn) == before
