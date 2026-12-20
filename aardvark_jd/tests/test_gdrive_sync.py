import logging

import pytest
import yaml

from aardvark_jd import db, gdrive_sync as gdrive_sync_module, paths
from aardvark_jd.add_area import add_area
from aardvark_jd.add_category import add_category
from aardvark_jd.add_id import add_id
from aardvark_jd.gdrive_client import GDriveApiError
from aardvark_jd.gdrive_sync import gdrive_sync
from aardvark_jd.initialiser import initialiser
from aardvark_jd.rename import rename
from aardvark_jd.set_emoji import set_emoji

log = logging.getLogger("test_gdrive_sync")
log.addHandler(logging.NullHandler())


class FakeGDriveClient(object):
    """*an in-memory Drive, recording every folder created without any HTTP calls*"""

    def __init__(self, clientId=None, clientSecret=None, refreshToken=None, budget=None, announce=None):
        # folderId -> (name, parentId)
        self.folders = {}
        self.nextId = 1
        self.listCalls = 0
        self.multiListCalls = 0
        self.moves = []
        self.renames = []
        self.renameError = None

    def seed(self, name, parentId):
        """*pretend a folder already exists in Drive, for adoption tests*"""
        folderId = f"seed-{self.nextId}"
        self.nextId += 1
        self.folders[folderId] = (name, parentId)
        return folderId

    def _children_of(self, parentId):
        return [
            {"id": folderId, "name": name, "parents": [parent],
             "webViewLink": f"https://drive.google.com/drive/folders/{folderId}"}
            for folderId, (name, parent) in self.folders.items()
            if parent == parentId
        ]

    def list_child_folders(self, parentId):
        self.listCalls += 1
        return self._children_of(parentId)

    def list_child_folders_multi(self, parentIds):
        self.multiListCalls += 1
        return {parentId: self._children_of(parentId) for parentId in parentIds}

    def create_folder(self, name, parentId=None):
        folderId = f"new-{self.nextId}"
        self.nextId += 1
        self.folders[folderId] = (name, parentId)
        return folderId, f"https://drive.google.com/drive/folders/{folderId}"

    def move_folder(self, folderId, newParentId, oldParentId):
        name, _parent = self.folders[folderId]
        self.folders[folderId] = (name, newParentId)
        self.moves.append((folderId, newParentId))
        return folderId

    def rename_folder(self, folderId, name):
        if self.renameError:
            raise self.renameError
        _oldName, parentId = self.folders[folderId]
        self.folders[folderId] = (name, parentId)
        self.renames.append((folderId, name))

    @staticmethod
    def folder_url(folderId):
        return f"https://drive.google.com/drive/folders/{folderId}"


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    settingsPath = str(tmp_path / "settings.yaml")
    with open(settingsPath, "w") as stream:
        yaml.safe_dump({"version": 1, "system": {"name": None, "root_path": None}}, stream)
    rootPath = initialiser(
        log=log, systemName="Test", parentPath=str(tmp_path), pathToSettingsFile=settingsPath
    ).get()
    conn = db.get_connection(paths.find_db_path(rootPath))
    add_area(log=log, dbConn=conn, domain="areas", title="Health", description="d1").get()
    add_category(log=log, dbConn=conn, domain="areas", areaRef="A10", title="Doctors", description="d2").get()
    add_id(log=log, dbConn=conn, domain="areas", categoryRef="A11", title="Cardiologist", description="d3").get()

    client = FakeGDriveClient()
    monkeypatch.setattr(
        gdrive_sync_module, "GDriveClient",
        lambda clientId, clientSecret, refreshToken, budget=None, announce=None: client,
    )
    settings = {
        "system": {"name": "Test", "root_path": rootPath},
        "gdrive": {
            "enabled": True, "client_id": "cid",
            "client_secret": "secret", "refresh_token": "refresh",
        },
    }
    yield conn, client, settings
    conn.close()


def _names(client):
    return {name for name, _parent in client.folders.values()}


def test_sync_requires_gdrive_to_be_connected(seeded):
    conn, _client, settings = seeded
    settings["gdrive"]["enabled"] = False
    with pytest.raises(ValueError):
        gdrive_sync(log=log, dbConn=conn, settings=settings)


def test_sync_requires_complete_credentials(seeded):
    conn, _client, settings = seeded
    settings["gdrive"]["refresh_token"] = None
    with pytest.raises(ValueError):
        gdrive_sync(log=log, dbConn=conn, settings=settings)


def test_the_whole_system_lands_under_one_workspace_folder(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    workspaceIds = [
        folderId for folderId, (name, parent) in client.folders.items()
        if parent == "root"
    ]
    assert len(workspaceIds) == 1
    assert client.folders[workspaceIds[0]][0] == "Test"


def test_the_index_folder_is_never_mirrored(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    assert not any(name.startswith("00 INDEX") for name in _names(client))


def test_the_other_four_root_folders_are_mirrored(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    names = _names(client)
    for expected in ("01 INBOX📥", "02 PROJECTS🚀", "03 AREAS🧭", "04 RESOURCES📚", "09 ARCHIVE🗄️"):
        assert expected in names, expected


def test_areas_categories_and_ids_are_mirrored(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    names = _names(client)
    assert any(name.startswith("A10-19") for name in names)
    assert any(name.startswith("A11 ") for name in names)
    assert any(name.startswith("A11.10") for name in names)


def test_only_three_reserved_subfolders_are_mirrored(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    names = _names(client)
    assert any(name.startswith("A11.01 inbox") for name in names)
    assert any(name.startswith("A11.04 templates") for name in names)
    assert any(name.startswith("A11.09 archive") for name in names)
    # THE OTHER SEVEN ARE DOCUMENTS OR SCRATCH SPACE, AND STAY OUT OF DRIVE
    for excluded in ("A11.00", "A11.02", "A11.03", "A11.05", "A11.06", "A11.07", "A11.08"):
        assert not any(name.startswith(excluded) for name in names), excluded


def test_no_documents_are_ever_created(seeded):
    """the Drive mirror is folders only - the fake has no document API at all"""
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    assert not hasattr(client, "documents")


def test_link_rows_are_written(seeded):
    conn, _client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    area = conn.execute("SELECT area_id FROM areas LIMIT 1").fetchone()
    link = db.get_gdrive_link(conn, "area", str(area["area_id"]))
    assert link is not None
    assert link["gdrive_folder_id"]
    assert link["gdrive_url"].startswith("https://drive.google.com/drive/folders/")


def test_sync_is_idempotent(seeded):
    conn, _client, settings = seeded
    first = gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    second = gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    assert first["folders_created"] > 0
    assert second["folders_created"] == 0


def test_a_folder_already_in_drive_is_adopted_not_duplicated(seeded):
    conn, client, settings = seeded
    workspaceId = client.seed("Test", "root")
    client.seed("03 AREAS🧭", workspaceId)

    gdrive_sync(log=log, dbConn=conn, settings=settings).get()

    areasFolders = [
        folderId for folderId, (name, parent) in client.folders.items()
        if name == "03 AREAS🧭"
    ]
    assert len(areasFolders) == 1
    assert areasFolders[0].startswith("seed-")
    link = db.get_gdrive_link(conn, "system_folder", "root.areas")
    assert link["gdrive_folder_id"] == areasFolders[0]


def test_each_parent_is_listed_at_most_once(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    parentsTouched = {parent for _name, parent in client.folders.values()}
    assert client.listCalls <= len(parentsTouched) + 1


def test_the_existing_tree_is_prefetched_level_by_level_not_parent_by_parent(seeded):
    """*the whole-tree walk costs one listing per depth, plus the one root probe*"""
    conn, client, settings = seeded

    gdrive_sync(log=log, dbConn=conn, settings=settings).get()

    # THE TREE IS AT MOST SIX LEVELS DEEP (root > workspace > domain > area >
    # category > id) and the prefetch stops when a level has no children.
    assert client.multiListCalls <= 7
    # THE ONLY PER-PARENT LISTING IS THE ONE THAT FINDS THE WORKSPACE FOLDER
    # UNDER THE DRIVE ROOT, BEFORE THE PREFETCH CAN RUN.
    assert client.listCalls == 1


def test_a_second_run_lists_the_populated_tree_by_depth_not_by_folder(seeded):
    conn, client, settings = seeded
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()
    firstRunMultiCalls = client.multiListCalls

    # THE SECOND RUN'S DRIVE IS FULLY POPULATED (~20 INTERIOR FOLDERS), SO
    # THIS IS WHERE THE OLD ONE-CALL-PER-FOLDER WALK WOULD HAVE COST ~20.
    gdrive_sync(log=log, dbConn=conn, settings=settings).get()

    # STILL ONLY THE ROOT PROBE PER RUN - THE WALK ITSELF NEVER LISTS A PARENT.
    assert client.listCalls == 2
    # THE POPULATED-TREE PREFETCH COSTS ONE LISTING PER DEPTH, NOT PER FOLDER.
    assert client.multiListCalls - firstRunMultiCalls <= 7


# ---------------------------------------------------------------------- #
# renaming in place
# ---------------------------------------------------------------------- #

def _sync(conn, settings):
    return gdrive_sync(log=log, dbConn=conn, settings=settings).get()


def _rename_cardiologist(conn, title="Heart clinic"):
    rename(log=log, dbConn=conn, ref="A11.10", title=title, interactive=False).get()


def _linked_id(conn, entityType="id"):
    key = {
        "id": lambda: db.get_id(conn, "areas", 11, 10)["id_id"],
        "category": lambda: db.get_category(conn, "areas", 11)["category_id"],
        "area": lambda: db.get_area(conn, "areas", 10)["area_id"],
    }[entityType]()
    return db.get_gdrive_link(conn, entityType, str(key))["gdrive_folder_id"]


def test_a_renamed_id_keeps_its_drive_folder(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    folderId, before = _linked_id(conn), dict(client.folders)

    _rename_cardiologist(conn)
    summary = _sync(conn, settings)

    assert client.folders[folderId] == ("A11.10 heart clinic", before[folderId][1])
    assert set(client.folders) == set(before)
    assert _linked_id(conn) == folderId
    assert summary["folders_created"] == 0
    assert summary["warnings"] == []

    _sync(conn, settings)
    assert len(client.renames) == 1


@pytest.mark.parametrize("ref,newName", [
    ("A10", "A10-19 health🎯"), ("A11", "A11 doctors🎯"), ("root.areas", "03 AREAS🎯"),
])
def test_set_emoji_then_sync_does_not_duplicate_drive_folders(seeded, ref, newName):
    """*regression: matching by name alone made a second folder and stranded the first one's contents*"""
    conn, client, settings = seeded
    _sync(conn, settings)
    before = dict(client.folders)

    set_emoji(log=log, dbConn=conn, ref=ref, newEmoji="🎯").get()
    _sync(conn, settings)

    assert set(client.folders) == set(before)
    changed = {folderId for folderId in before if client.folders[folderId] != before[folderId]}
    assert [client.folders[folderId][0] for folderId in changed] == [newName]


def test_a_deleted_drive_folder_is_recreated_under_the_new_name(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    oldFolderId = _linked_id(conn)
    del client.folders[oldFolderId]

    _rename_cardiologist(conn)
    summary = _sync(conn, settings)

    assert _linked_id(conn) != oldFolderId
    assert client.folders[_linked_id(conn)][0] == "A11.10 heart clinic"
    assert summary["folders_created"] == 1


def test_a_drive_folder_moved_elsewhere_is_left_alone(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    movedId = _linked_id(conn)
    elsewhereId = client.seed("Elsewhere", "root")
    client.move_folder(movedId, elsewhereId, None)

    _rename_cardiologist(conn)
    _sync(conn, settings)

    assert client.folders[movedId] == ("A11.10 cardiologist", elsewhereId)
    assert client.folders[_linked_id(conn)][0] == "A11.10 heart clinic"


def test_a_name_already_taken_in_drive_leaves_both_folders_and_warns(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    folderId = _linked_id(conn)
    takenId = client.seed("A11.10 heart clinic", _linked_id(conn, "category"))
    _rename_cardiologist(conn)
    before = dict(client.folders)

    summary = _sync(conn, settings)

    assert client.folders == before
    assert _linked_id(conn) == folderId != takenId
    assert len(summary["warnings"]) == 1
    assert "A11.10 cardiologist" in summary["warnings"][0]
    assert "A11.10 heart clinic" in summary["warnings"][0]


def test_a_refused_drive_rename_keeps_the_link_and_warns(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    folderId, before = _linked_id(conn), dict(client.folders)
    client.renameError = GDriveApiError("google drive PATCH failed (403): " + "x" * 5000, statusCode=403)

    _rename_cardiologist(conn)
    summary = _sync(conn, settings)

    assert client.folders == before
    assert _linked_id(conn) == folderId
    assert "403" in summary["warnings"][0]
    assert len(summary["warnings"][0]) < 500


def test_a_changed_system_name_renames_the_root_drive_folder(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    before = dict(client.folders)
    settings["system"]["name"] = "Renamed"

    _sync(conn, settings)

    assert set(client.folders) == set(before)
    changed = [(before[fid][0], client.folders[fid][0]) for fid in before if client.folders[fid] != before[fid]]
    assert changed == [("Test", "Renamed")]


@pytest.mark.parametrize("error", [
    GDriveApiError("failed (401)", statusCode=401),
    GDriveApiError("failed (429)", statusCode=429),
    GDriveApiError("failed (503)", statusCode=503),
    GDriveApiError("failed (403): rateLimitExceeded", statusCode=403, isAccountWide=True),
    GDriveApiError("failed (403): insufficientPermissions", statusCode=403, isAccountWide=True),
    GDriveApiError("google drive token refresh failed (400): invalid_grant"),
])
def test_an_account_wide_drive_error_during_a_rename_ends_the_sync(seeded, error):
    """*a dead token or a rate limit is not something wrong with one folder*"""
    conn, client, settings = seeded
    _sync(conn, settings)
    folderId = _linked_id(conn)
    client.renameError = error
    _rename_cardiologist(conn)

    with pytest.raises(GDriveApiError):
        _sync(conn, settings)

    assert _linked_id(conn) == folderId


def _add_second_id(conn):
    add_id(log=log, dbConn=conn, domain="areas", categoryRef="A11", title="Dentist", description="d").get()
    return str(db.get_id(conn, "areas", 11, 11)["id_id"])


def test_a_folder_linked_to_another_id_is_not_adopted_by_name(seeded):
    """*otherwise the two IDs share one folder, and rename it back and forth on every sync*"""
    conn, client, settings = seeded
    dentistKey = _add_second_id(conn)
    _sync(conn, settings)
    dentistId = db.get_gdrive_link(conn, "id", dentistKey)["gdrive_folder_id"]
    # BY HAND: THE FIRST FOLDER IS DELETED, AND THE SECOND IS GIVEN ITS NAME
    del client.folders[_linked_id(conn)]
    client.folders[dentistId] = ("A11.10 cardiologist", client.folders[dentistId][1])

    _sync(conn, settings)

    assert _linked_id(conn) != dentistId
    assert client.folders[_linked_id(conn)][0] == "A11.10 cardiologist"
    assert client.folders[dentistId][0] == "A11.11 dentist"
    settled = dict(client.folders)
    _sync(conn, settings)
    assert client.folders == settled


def test_an_unlinked_namesake_is_adopted_when_another_is_linked_elsewhere(seeded):
    conn, client, settings = seeded
    dentistKey = _add_second_id(conn)
    _sync(conn, settings)
    dentistId = db.get_gdrive_link(conn, "id", dentistKey)["gdrive_folder_id"]
    categoryFolderId = client.folders[dentistId][1]
    del client.folders[_linked_id(conn)]
    del client.folders[dentistId]
    handMadeId = client.seed("A11.10 cardiologist", categoryFolderId)
    client.folders[dentistId] = ("A11.10 cardiologist", categoryFolderId)

    _sync(conn, settings)

    assert _linked_id(conn) == handMadeId


def test_a_link_left_by_a_removed_entity_does_not_block_drive_adoption(seeded):
    conn, client, settings = seeded
    _sync(conn, settings)
    folderId = _linked_id(conn)
    db.delete_entity_links(conn, "id", str(db.get_id(conn, "areas", 11, 10)["id_id"]))
    db.upsert_gdrive_link(conn, "id", "9999", gdriveFolderId=folderId)
    db.upsert_gdrive_link(conn, "system_folder", "areas.99.01_inbox", gdriveFolderId=folderId)

    _sync(conn, settings)

    assert _linked_id(conn) == folderId


def test_a_folder_moved_by_hand_to_another_category_can_be_adopted_there(seeded):
    """*its old ID no longer follows it there, so that link is stale and must not block the new one*"""
    conn, client, settings = seeded
    add_category(log=log, dbConn=conn, domain="areas", areaRef="A10", title="Therapy", description="d").get()
    add_id(log=log, dbConn=conn, domain="areas", categoryRef="A12", title="Physio", description="d").get()
    _sync(conn, settings)
    physioKey = str(db.get_id(conn, "areas", 12, 10)["id_id"])
    movedId = db.get_gdrive_link(conn, "id", physioKey)["gdrive_folder_id"]
    del client.folders[_linked_id(conn)]
    client.folders[movedId] = ("A11.10 cardiologist", _linked_id(conn, "category"))

    _sync(conn, settings)

    assert _linked_id(conn) == movedId
    newPhysioId = db.get_gdrive_link(conn, "id", physioKey)["gdrive_folder_id"]
    assert client.folders[newPhysioId][0] == "A12.10 physio"


def test_a_namesake_is_still_found_after_the_linked_folder_is_renamed_away(seeded):
    """*the index holds one folder per name, so renaming that one must not hide the other*"""
    conn, client, settings = seeded
    _sync(conn, settings)
    categoryFolderId, cardiologistId = _linked_id(conn, "category"), _linked_id(conn)
    dentistKey = _add_second_id(conn)
    handMadeId = client.seed("A11.11 dentist", categoryFolderId)
    del client.folders[cardiologistId]
    client.folders[cardiologistId] = ("A11.11 dentist", categoryFolderId)

    _sync(conn, settings)

    assert client.folders[cardiologistId][0] == "A11.10 cardiologist"
    assert db.get_gdrive_link(conn, "id", dentistKey)["gdrive_folder_id"] == handMadeId


def test_a_drive_warning_stays_short_when_the_names_are_very_long(seeded):
    """*Drive puts no useful limit on a name, and the warning is stored and printed by every command*"""
    conn, client, settings = seeded
    _sync(conn, settings)
    folderId = _linked_id(conn)
    client.folders[folderId] = ("A11.10 " + "x" * 5000, client.folders[folderId][1])
    client.seed("A11.10 cardiologist", client.folders[folderId][1])

    warning = _sync(conn, settings)["warnings"][0]

    assert len(warning) < 600
    assert warning.startswith("'A11.10 xxx")
    assert "'A11.10 cardiologist'" in warning
    assert warning.endswith("run `aardvark craft_sync`")
