import logging
import os
import sys

import pytest
import yaml

from aardvark_jd import db, paths
from aardvark_jd import todoist_sync as todoist_sync_module
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_id import add_id
from aardvark_jd.initialiser import initialiser
from aardvark_jd.add_project import add_project
from aardvark_jd.rename import rename
from aardvark_jd.set_emoji import set_emoji
from aardvark_jd.todoist_client import TodoistApiError
from aardvark_jd.todoist_sync import todoist_sync

log = logging.getLogger("test_todoist_sync")
log.addHandler(logging.NullHandler())


@pytest.fixture(autouse=True)
def _pin_darwin_platform(monkeypatch):
    # A PROJECT'S DESCRIPTION HOLDS A HOOKMARK LINK, WHICH IS MACOS-ONLY. ELSEWHERE THE
    # DESCRIPTION IS EMPTY AND NEVER WRITTEN, SO PIN THE PLATFORM.
    monkeypatch.setattr(sys, "platform", "darwin")


class FakeTodoistClient(object):
    """*records every project created and every description written, without any HTTP calls*"""

    def __init__(self, apiToken):
        self.apiToken = apiToken
        self._counter = 0
        self.projects = []  # (id, name, parentId)
        self.descriptionsSet = []  # (projectId, description)
        self.renames = []  # (projectId, name)
        self.renameError = None
        self.describeError = None

    def _next_id(self):
        self._counter += 1
        return f"proj-{self._counter}"

    def list_projects(self):
        return [{"id": pid, "name": name, "parent_id": parent} for pid, name, parent in self.projects]

    def create_project(self, name, parentId=None, description=None):
        projectId = self._next_id()
        self.projects.append((projectId, name, parentId))
        if description is not None:
            self.descriptionsSet.append((projectId, description))
        return projectId

    def update_project_description(self, projectId, description):
        if self.describeError:
            raise self.describeError
        self.descriptionsSet.append((projectId, description))

    def rename_project(self, projectId, name):
        if self.renameError:
            raise self.renameError
        self.renames.append((projectId, name))
        self.projects = [
            (pid, name if pid == projectId else oldName, parent) for pid, oldName, parent in self.projects
        ]

    @staticmethod
    def project_url(projectId):
        return f"https://app.todoist.com/app/project/{projectId}"


@pytest.fixture
def dbConn(tmp_path):
    settingsPath = str(tmp_path / "settings.yaml")
    with open(settingsPath, "w") as stream:
        yaml.safe_dump({"version": 1, "system": {"name": None, "root_path": None}}, stream)
    rootPath = initialiser(
        log=log, systemName="Test", parentPath=str(tmp_path), pathToSettingsFile=settingsPath
    ).get()
    conn = db.get_connection(paths.find_db_path(rootPath))
    yield conn
    conn.close()


@pytest.fixture
def todoistSettings(dbConn):
    rootPath = os.path.dirname(db.get_system_folder(dbConn, "root.index")["folder_path"])
    return {
        "todoist": {"enabled": True, "api_token": "fake-token"},
        "system": {"name": "Test", "root_path": rootPath},
    }


@pytest.fixture
def fakeClient(monkeypatch):
    client = FakeTodoistClient(apiToken="fake-token")
    monkeypatch.setattr(todoist_sync_module, "TodoistClient", lambda apiToken, budget=None, announce=None: client)
    return client


def test_todoist_sync_requires_enabled(dbConn):
    with pytest.raises(ValueError):
        todoist_sync(log=log, dbConn=dbConn, settings={"todoist": {"enabled": False}}).get()


def test_todoist_sync_requires_api_token(dbConn):
    with pytest.raises(ValueError):
        todoist_sync(log=log, dbConn=dbConn, settings={"todoist": {"enabled": True}}).get()


def test_todoist_sync_mirrors_areas_and_categories_under_the_system_root(dbConn, todoistSettings, fakeClient):
    add_area(log=log, dbConn=dbConn, domain="areas", title="Health", description="d1").get()
    add_category(log=log, dbConn=dbConn, domain="areas", areaRef="A10", title="Doctors", description="d2").get()

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    byName = {name: (pid, parent) for pid, name, parent in fakeClient.projects}
    rootId, _ = byName["Test"]
    areasRootId, areasRootParent = byName["03 AREAS🧭"]
    assert areasRootParent == rootId

    areaId, areaParent = next((pid, parent) for name, (pid, parent) in byName.items() if name.startswith("A10-19 health"))
    assert areaParent == areasRootId

    categoryId, categoryParent = next((pid, parent) for name, (pid, parent) in byName.items() if name.startswith("A11 doctors"))
    assert categoryParent == areaId

    # no ID level under areas - only areas and categories are mirrored there
    assert not any(name.startswith("A11.") for name in byName)


def test_todoist_sync_mirrors_project_ids_flat_under_the_projects_root(dbConn, todoistSettings, fakeClient):
    add_area(log=log, dbConn=dbConn, domain="projects", title="Launches", description="d1").get()
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Website", description="d2").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Relaunch").get()

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    byName = {name: (pid, parent) for pid, name, parent in fakeClient.projects}
    projectsRootId, _ = byName["02 PROJECTS🚀"]

    idProjectId, idParent = next((pid, parent) for name, (pid, parent) in byName.items() if name.startswith("P11.10 relaunch"))
    assert idParent == projectsRootId

    # the intervening project area/category are never mirrored to Todoist
    assert not any(name.startswith("P10-19 launches") for name in byName)
    assert not any(name.startswith("P11 website") for name in byName)


def test_todoist_sync_skips_resources_inbox_archive_and_system_folders(dbConn, todoistSettings, fakeClient):
    add_area(log=log, dbConn=dbConn, domain="resources", title="Reading", description="d1").get()

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    names = {name for _pid, name, _parent in fakeClient.projects}
    assert not any("RESOURCES" in name for name in names)
    assert not any("INBOX" in name for name in names)
    assert not any("ARCHIVE" in name for name in names)
    assert not any("system" in name for name in names)


def test_todoist_sync_description_carries_finder_and_craft_links(dbConn, todoistSettings, fakeClient):
    add_area(log=log, dbConn=dbConn, domain="areas", title="Health", description="d1").get()
    db.upsert_craft_link(dbConn, "area", "1", craftFolderId="folder-1", craftUrl="craftdocs://openfolder?folderId=folder-1")

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    byName = {name: pid for pid, name, _parent in fakeClient.projects}
    areaId = next(pid for name, pid in byName.items() if name.startswith("A10-19 health"))
    description = next(desc for pid, desc in fakeClient.descriptionsSet if pid == areaId)
    assert "Craft" in description
    assert "craftdocs://openfolder?folderId=folder-1" in description


def test_todoist_sync_is_idempotent(dbConn, todoistSettings, fakeClient):
    add_area(log=log, dbConn=dbConn, domain="areas", title="Health", description="d1").get()
    add_category(log=log, dbConn=dbConn, domain="areas", areaRef="A10", title="Doctors", description="d2").get()

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()
    projectsAfterFirst = len(fakeClient.projects)

    summary = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert len(fakeClient.projects) == projectsAfterFirst
    assert summary["projects_created"] == 0
    assert summary["descriptions_updated"] == 0


def test_todoist_sync_adopts_projects_already_in_the_account(dbConn, todoistSettings, fakeClient):
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()
    projectsAfterFirst = list(fakeClient.projects)

    summary = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert summary["projects_created"] == 0
    assert fakeClient.projects == projectsAfterFirst


# ---------------------------------------------------------------------- #
# renaming in place
# ---------------------------------------------------------------------- #

@pytest.fixture
def syncedProject(dbConn, todoistSettings, fakeClient):
    """*an area, a category and a project ID, all mirrored once; returns the project ID's Todoist id*"""
    add_area(log=log, dbConn=dbConn, domain="areas", title="Health", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="areas", areaRef="A10", title="Doctors", description="d").get()
    add_area(log=log, dbConn=dbConn, domain="projects", title="Launches", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Website", description="d").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Relaunch", templateName="blank").get()
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()
    return _linked_project(dbConn)


def _linked_project(dbConn):
    idRow = db.get_id(dbConn, "projects", 11, 10)
    return db.get_todoist_link(dbConn, "id", str(idRow["id_id"]))["todoist_project_id"]


def _rename_relaunch(dbConn):
    rename(log=log, dbConn=dbConn, ref="P11.10", title="Second launch", interactive=False).get()


def _by_id(fakeClient):
    return {pid: (name, parent) for pid, name, parent in fakeClient.projects}


def test_a_renamed_project_keeps_its_todoist_project(dbConn, todoistSettings, fakeClient, syncedProject):
    before = _by_id(fakeClient)

    _rename_relaunch(dbConn)
    summary = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    after = _by_id(fakeClient)
    assert set(after) == set(before)
    assert after[syncedProject] == ("P11.10 second launch", before[syncedProject][1])
    assert _linked_project(dbConn) == syncedProject
    assert summary["projects_created"] == 0
    assert summary["warnings"] == []


@pytest.mark.parametrize("ref,newName", [
    ("A10", "A10-19 health🎯"), ("A11", "A11 doctors🎯"),
    ("root.areas", "03 AREAS🎯"), ("root.projects", "02 PROJECTS🎯"),
])
def test_set_emoji_then_sync_does_not_duplicate_todoist_projects(
    dbConn, todoistSettings, fakeClient, syncedProject, ref, newName,
):
    """*regression: matching by name alone made a second project and stranded the first one's tasks*"""
    before = _by_id(fakeClient)

    set_emoji(log=log, dbConn=dbConn, ref=ref, newEmoji="🎯").get()
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    after = _by_id(fakeClient)
    assert set(after) == set(before)
    assert [after[pid][0] for pid in before if after[pid] != before[pid]] == [newName]


def test_a_deleted_todoist_project_is_recreated_under_the_new_name(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    fakeClient.projects = [project for project in fakeClient.projects if project[0] != syncedProject]

    _rename_relaunch(dbConn)
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _linked_project(dbConn) != syncedProject
    assert _by_id(fakeClient)[_linked_project(dbConn)][0] == "P11.10 second launch"


def test_a_todoist_project_moved_elsewhere_is_left_alone(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    fakeClient.projects = [
        (pid, name, None if pid == syncedProject else parent) for pid, name, parent in fakeClient.projects
    ]

    _rename_relaunch(dbConn)
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _by_id(fakeClient)[syncedProject] == ("P11.10 relaunch", None)
    assert _by_id(fakeClient)[_linked_project(dbConn)][0] == "P11.10 second launch"


def test_a_name_already_taken_in_todoist_leaves_both_projects_and_warns(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    fakeClient.create_project("P11.10 second launch", parentId=_by_id(fakeClient)[syncedProject][1])
    _rename_relaunch(dbConn)
    before = _by_id(fakeClient)

    summary = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _by_id(fakeClient) == before
    assert _linked_project(dbConn) == syncedProject
    assert len(summary["warnings"]) == 1
    assert "P11.10 second launch" in summary["warnings"][0]


def test_a_refused_todoist_rename_keeps_the_link_and_warns(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    before = _by_id(fakeClient)
    fakeClient.renameError = TodoistApiError("todoist API POST failed (400): " + "x" * 5000, statusCode=400)

    _rename_relaunch(dbConn)
    summary = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _by_id(fakeClient) == before
    assert _linked_project(dbConn) == syncedProject
    assert "400" in summary["warnings"][0]
    assert len(summary["warnings"][0]) < 500


def test_a_changed_system_name_renames_the_root_todoist_project(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    before = _by_id(fakeClient)
    todoistSettings["system"]["name"] = "Renamed"

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    after = _by_id(fakeClient)
    assert set(after) == set(before)
    assert [(before[pid][0], after[pid][0]) for pid in before if after[pid] != before[pid]] == [("Test", "Renamed")]


@pytest.mark.parametrize("statusCode", [401, 429, 500, 503])
def test_an_account_wide_todoist_error_during_a_rename_ends_the_sync(
    dbConn, todoistSettings, fakeClient, syncedProject, statusCode,
):
    """*a dead token or an outage is not something wrong with one project*"""
    fakeClient.renameError = TodoistApiError(f"todoist API POST failed ({statusCode})", statusCode=statusCode)
    _rename_relaunch(dbConn)

    with pytest.raises(TodoistApiError):
        todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _linked_project(dbConn) == syncedProject


def test_a_project_renamed_after_a_failed_first_sync_is_not_duplicated(dbConn, todoistSettings, fakeClient):
    """*the link has to be stored before the description update that can fail*"""
    add_area(log=log, dbConn=dbConn, domain="projects", title="Launches", description="d").get()
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Website", description="d").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Relaunch", templateName="blank").get()
    fakeClient.describeError = TodoistApiError("todoist API POST failed (503)", statusCode=503)
    with pytest.raises(TodoistApiError):
        todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()
    projectId = _linked_project(dbConn)

    fakeClient.describeError = None
    _rename_relaunch(dbConn)
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert [(pid, name) for pid, name, _p in fakeClient.projects if name.startswith("P11.10")] == [
        (projectId, "P11.10 second launch"),
    ]
    assert projectId in [pid for pid, _description in fakeClient.descriptionsSet]


def test_a_recreated_project_gets_its_description_even_if_the_text_is_unchanged(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    """*the old project's stored description must not read as already written to the new one*"""
    fakeClient.projects = [project for project in fakeClient.projects if project[0] != syncedProject]

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    newId = _linked_project(dbConn)
    assert newId != syncedProject
    assert newId in [pid for pid, _description in fakeClient.descriptionsSet]


def test_a_project_linked_to_another_id_is_not_adopted_by_name(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    """*otherwise the two IDs share one project, and rename it back and forth on every sync*"""
    # THE SECOND ID IS IN ANOTHER CATEGORY: TODOIST HOLDS ALL PROJECT IDS IN ONE FLAT LIST
    add_category(log=log, dbConn=dbConn, domain="projects", areaRef="P10", title="Shop", description="d").get()
    add_project(log=log, dbConn=dbConn, categoryRef="P12", projectTitle="Till", templateName="blank").get()
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()
    tillKey = str(db.get_id(dbConn, "projects", 12, 10)["id_id"])
    tillId = db.get_todoist_link(dbConn, "id", tillKey)["todoist_project_id"]
    # BY HAND: THE FIRST PROJECT IS DELETED, AND THE SECOND IS GIVEN ITS NAME
    fakeClient.projects = [
        (pid, "P11.10 relaunch" if pid == tillId else name, parent)
        for pid, name, parent in fakeClient.projects if pid != syncedProject
    ]

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _linked_project(dbConn) != tillId
    assert _by_id(fakeClient)[_linked_project(dbConn)][0] == "P11.10 relaunch"
    assert _by_id(fakeClient)[tillId][0] == "P12.10 till"
    settled = _by_id(fakeClient)
    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()
    assert _by_id(fakeClient) == settled


def test_a_link_left_by_a_removed_entity_does_not_block_adoption(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    idKey = str(db.get_id(dbConn, "projects", 11, 10)["id_id"])
    db.delete_entity_links(dbConn, "id", idKey)
    db.upsert_todoist_link(dbConn, "id", "9999", todoistProjectId=syncedProject)

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _linked_project(dbConn) == syncedProject


@pytest.mark.parametrize("flag", ["is_archived", "is_deleted"])
def test_an_archived_or_deleted_todoist_project_is_not_reused(
    dbConn, todoistSettings, fakeClient, syncedProject, flag, monkeypatch,
):
    realList = fakeClient.list_projects
    monkeypatch.setattr(
        fakeClient, "list_projects",
        lambda: [dict(project, **{flag: project["id"] == syncedProject}) for project in realList()],
    )

    todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert _linked_project(dbConn) != syncedProject


def test_a_read_only_todoist_project_does_not_stop_the_projects_after_it(
    dbConn, todoistSettings, fakeClient, syncedProject, monkeypatch,
):
    add_project(log=log, dbConn=dbConn, categoryRef="P11", projectTitle="Second", templateName="blank").get()
    realDescribe = fakeClient.update_project_description

    def read_only(projectId, description):
        if projectId == syncedProject:
            raise TodoistApiError("todoist API POST failed (403): forbidden", statusCode=403)
        realDescribe(projectId, description)

    monkeypatch.setattr(fakeClient, "update_project_description", read_only)
    fakeClient.renameError = TodoistApiError("todoist API POST failed (403): forbidden", statusCode=403)
    _rename_relaunch(dbConn)

    summary = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()

    assert len(summary["warnings"]) == 1
    warning = summary["warnings"][0]
    assert "P11.10 relaunch" in warning
    assert "its description was not updated" in warning
    assert "you cannot edit this project" in warning
    assert "aardvark connect_todoist" in warning
    assert "try again" not in warning
    assert _linked_project(dbConn) == syncedProject
    secondKey = str(db.get_id(dbConn, "projects", 11, 11)["id_id"])
    secondId = db.get_todoist_link(dbConn, "id", secondKey)["todoist_project_id"]
    assert secondId in [pid for pid, _description in fakeClient.descriptionsSet]

    # ONCE THE PROJECT CAN BE EDITED AGAIN, ITS NAME AND DESCRIPTION BOTH CATCH UP
    fakeClient.renameError = None
    monkeypatch.setattr(fakeClient, "update_project_description", realDescribe)
    fakeClient.descriptionsSet.clear()
    assert todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()["warnings"] == []
    assert _by_id(fakeClient)[syncedProject][0] == "P11.10 second launch"
    assert [pid for pid, _description in fakeClient.descriptionsSet] == [syncedProject]


def test_a_todoist_warning_stays_short_when_the_name_is_very_long(
    dbConn, todoistSettings, fakeClient, syncedProject,
):
    fakeClient.renameError = TodoistApiError("failed (400): " + "y" * 5000, statusCode=400)
    fakeClient.projects = [
        (pid, "P11.10 " + "x" * 5000 if pid == syncedProject else name, parent)
        for pid, name, parent in fakeClient.projects
    ]

    warning = todoist_sync(log=log, dbConn=dbConn, settings=todoistSettings).get()["warnings"][0]

    assert len(warning) < 800
    assert "run `aardvark craft_sync` to try again" in warning
