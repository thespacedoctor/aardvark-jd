# PYTEST FIXTURES IMPORTED BY NAME LOOK LIKE UNUSED IMPORTS AND REDEFINITIONS.
# ruff: noqa: F401, F811
"""*a full sync ends by refreshing the Todoist descriptions that the Craft step left out of date*"""

import logging
import sys

import pytest

from aardvark_jd import background_sync, db
from aardvark_jd import craft_sync as craft_sync_module
from aardvark_jd import todoist_sync as todoist_sync_module
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_project import add_project
from aardvark_jd.craft_client import CraftApiError
from aardvark_jd.rename import rename
from aardvark_jd.tests.test_craft_sync import FakeCraftClient, craftSettings, dbConn
from aardvark_jd.tests.test_todoist_sync import FakeTodoistClient
from aardvark_jd.todoist_client import TodoistApiError

log = logging.getLogger("test_final_todoist_pass")
log.addHandler(logging.NullHandler())


@pytest.fixture(autouse=True)
def _pin_darwin_platform(monkeypatch):
    # THE HOOKMARK LINK IS MACOS-ONLY, SO PIN THE PLATFORM.
    monkeypatch.setattr(sys, "platform", "darwin")


@pytest.fixture
def craftClient(monkeypatch):
    client = FakeCraftClient(apiUrl="https://craft.example", apiToken="fake-token")
    monkeypatch.setattr(craft_sync_module, "CraftClient", lambda apiUrl, apiToken, budget=None, announce=None: client)
    return client


@pytest.fixture
def todoistClient(monkeypatch):
    client = FakeTodoistClient(apiToken="fake-token")
    monkeypatch.setattr(todoist_sync_module, "TodoistClient", lambda apiToken, budget=None, announce=None: client)
    return client


@pytest.fixture
def settings(craftSettings):
    return {**craftSettings, "todoist": {"enabled": True, "api_token": "fake-token"}}


@pytest.fixture
def full_sync(dbConn, settings, craftClient, todoistClient):
    """*run every connected mirror once, as `craft_sync`, `--wait` and the background sync all do*"""
    return lambda: background_sync.run_mirrors(log, dbConn, settings)


@pytest.fixture
def project(dbConn):
    """*the `todoist_links` key of a project that has never been synced*"""
    add_area(log=log, dbConn=dbConn, domain="projects", title="Work", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Clients", description="d").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Launch", templateName="blank").get()
    return str(db.get_id(dbConn, "projects", 11, 10)["id_id"])


def _live_description(dbConn, todoistClient, idKey):
    projectId = db.get_todoist_link(dbConn, "id", idKey)["todoist_project_id"]
    return [text for pid, text in todoistClient.descriptionsSet if pid == projectId][-1]


def _craft_folder_id(craftClient, namePrefix):
    return next(folderId for folderId, name, _parent in craftClient.folders if name.startswith(namePrefix))


def _rename(dbConn):
    rename(log=log, dbConn=dbConn, ref="P11.10", title="Relaunch", interactive=False).get()


def test_a_new_project_links_to_craft_after_one_sync(dbConn, craftClient, todoistClient, full_sync, project):
    failures, abandoned = full_sync()

    assert (failures, abandoned) == ([], False)
    folderId = _craft_folder_id(craftClient, "P11.10 launch")
    assert f"folderId={folderId}&" in _live_description(dbConn, todoistClient, project)


def test_a_renamed_project_links_to_its_new_craft_folder_after_one_sync(
    dbConn, craftClient, todoistClient, full_sync, project,
):
    full_sync()
    oldFolderId = _craft_folder_id(craftClient, "P11.10 launch")
    projectsBefore = [pid for pid, _name, _parent in todoistClient.projects]
    _rename(dbConn)

    failures, _abandoned = full_sync()

    assert failures == []
    newFolderId = _craft_folder_id(craftClient, "P11.10 relaunch")
    assert oldFolderId in craftClient.foldersDeleted
    description = _live_description(dbConn, todoistClient, project)
    assert f"folderId={newFolderId}&" in description
    assert f"folderId={oldFolderId}&" not in description
    # THE PASS WRITES DESCRIPTIONS AND NOTHING ELSE
    assert [pid for pid, _name, _parent in todoistClient.projects] == projectsBefore
    assert len(todoistClient.renames) == 1


def test_a_craft_link_corrected_for_an_unmoved_folder_reaches_todoist_in_the_same_sync(
    dbConn, craftClient, todoistClient, full_sync, project,
):
    """*Craft can give a new folder a different permanent ID some time after creating it*"""
    full_sync()
    firstId = _craft_folder_id(craftClient, "P11.10 launch")
    craftClient.folders = [
        ("settled-id" if folderId == firstId else folderId, name, parent)
        for folderId, name, parent in craftClient.folders
    ]
    craftClient.documents = [
        (documentId, title, "settled-id" if folderId == firstId else folderId)
        for documentId, title, folderId in craftClient.documents
    ]

    full_sync()

    assert "folderId=settled-id&" in _live_description(dbConn, todoistClient, project)


def test_a_sync_with_nothing_out_of_date_writes_nothing_to_todoist(
    dbConn, todoistClient, full_sync, project,
):
    add_area(log=log, dbConn=dbConn, domain="areas", title="Health", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="areas", areaRef="A10", title="Doctors", description="d").get()
    full_sync()
    todoistClient.descriptionsSet.clear()

    full_sync()

    assert todoistClient.descriptionsSet == []


def test_only_the_project_whose_link_changed_gets_an_extra_write(
    dbConn, todoistClient, full_sync, project,
):
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Other", templateName="blank").get()
    full_sync()
    todoistClient.descriptionsSet.clear()
    _rename(dbConn)

    full_sync()

    renamedId = db.get_todoist_link(dbConn, "id", project)["todoist_project_id"]
    # ONE WRITE FOR THE NEW FOLDER PATH, THEN ONE FOR THE NEW CRAFT LINK
    assert [pid for pid, _text in todoistClient.descriptionsSet] == [renamedId, renamedId]


def test_areas_and_categories_link_to_craft_after_one_sync(dbConn, todoistClient, full_sync):
    add_area(log=log, dbConn=dbConn, domain="areas", title="Health", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="areas", areaRef="A10", title="Doctors", description="d").get()

    full_sync()

    latest = dict(todoistClient.descriptionsSet)
    assert len(latest) == 2
    assert all("craftdocs://openfolder" in text for text in latest.values())


def test_a_craft_sync_that_fails_part_way_still_updates_the_links_it_changed(
    dbConn, craftClient, todoistClient, full_sync, project, monkeypatch,
):
    full_sync()
    _rename(dbConn)

    def refuse(documentId, markdown, position="end"):
        raise CraftApiError("craft API POST /blocks failed (500): boom", method="POST", path="/blocks", statusCode=500)

    monkeypatch.setattr(craftClient, "add_block", refuse)

    failures, _abandoned = full_sync()

    assert [mirror for mirror, _reason, _cls in failures] == ["craft"]
    newFolderId = _craft_folder_id(craftClient, "P11.10 relaunch")
    assert f"folderId={newFolderId}&" in _live_description(dbConn, todoistClient, project)


def test_a_failed_pass_leaves_the_craft_move_in_place_and_the_next_sync_repairs_the_link(
    dbConn, craftClient, todoistClient, full_sync, project, monkeypatch,
):
    full_sync()
    _rename(dbConn)
    realDescribe = todoistClient.update_project_description
    oldFolderId = _craft_folder_id(craftClient, "P11.10 launch")

    def refuse_once_craft_has_moved(projectId, description):
        if oldFolderId in craftClient.foldersDeleted:
            raise TodoistApiError("todoist API POST failed (500): boom", statusCode=500)
        realDescribe(projectId, description)

    monkeypatch.setattr(todoistClient, "update_project_description", refuse_once_craft_has_moved)

    failures, _abandoned = full_sync()

    assert [mirror for mirror, _reason, _cls in failures] == ["todoist"]
    assert [row["mirror"] for row in db.drifted_mirrors(dbConn)] == ["todoist"]
    newFolderId = _craft_folder_id(craftClient, "P11.10 relaunch")
    assert db.get_craft_link(dbConn, "id", project)["craft_folder_id"] == newFolderId

    monkeypatch.setattr(todoistClient, "update_project_description", realDescribe)
    assert full_sync() == ([], False)
    assert f"folderId={newFolderId}&" in _live_description(dbConn, todoistClient, project)
    assert db.drifted_mirrors(dbConn) == []


def test_a_todoist_sync_on_its_own_does_not_run_the_pass(dbConn, settings, todoistClient, project, monkeypatch):
    """*only a full sync runs the pass, so `todoist_sync` and `connect_todoist` must not*"""
    monkeypatch.setattr(
        todoist_sync_module.todoist_sync, "refresh_descriptions", lambda self: pytest.fail("the final pass ran"),
    )

    summary = todoist_sync_module.todoist_sync(log=log, dbConn=dbConn, settings=settings).get()

    assert summary["projects_created"] > 0


def test_the_pass_does_not_retry_a_project_todoist_just_refused(
    dbConn, todoistClient, full_sync, project, monkeypatch,
):
    """*a second refusal would replace the warning, which says what to do, with a plain failure*"""
    full_sync()
    _rename(dbConn)
    refusal = TodoistApiError("todoist API POST failed (403): forbidden", statusCode=403)
    todoistClient.renameError = refusal
    todoistClient.describeError = refusal

    failures, _abandoned = full_sync()

    assert [(mirror, cls) for mirror, _reason, cls in failures] == [("todoist", "not-renamed")]
