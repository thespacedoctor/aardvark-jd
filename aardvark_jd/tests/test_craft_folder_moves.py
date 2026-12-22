"""*a changed area, category or system folder name moves the Craft folder's contents, and copies nothing*"""

import pytest

from aardvark_jd import db, folders, json_output
from aardvark_jd.browse import browse
from aardvark_jd.craft_client import CraftApiError
from aardvark_jd.http_retry import BackoffBudgetExhausted
from aardvark_jd.open_craft import open_craft
from aardvark_jd.repair_emoji import repair_emoji
from aardvark_jd.search import search
from aardvark_jd.set_emoji import set_emoji
from aardvark_jd.tests.test_craft_sync import (  # noqa: F401 - PYTEST FINDS FIXTURES BY NAME
    _craft, _documents, _folders, _id_link, _pin_darwin_platform, _retitle,
    craftSettings, dbConn, fakeClient, log, syncedId,
)

# THE REF GIVEN TO `set_emoji`, AND THE LINK OF THE FOLDER IT CHANGES
_CATEGORY = ("A11", "category", "1")
_AREA = ("A10-19", "area", "1")
_ROOT = ("root.areas", "system_folder", "root.areas")
_SYSTEM = ("areas.system", "system_folder", "areas.system")
_SYSTEM_SUBFOLDER = ("areas.system.01_inbox", "system_folder", "areas.system.01_inbox")
_EVERY_LEVEL = [_CATEGORY, _AREA, _ROOT, _SYSTEM, _SYSTEM_SUBFOLDER]
_NEW_EMOJI = "🦊"


@pytest.fixture
def tree(dbConn, craftSettings, fakeClient, syncedId):
    """*a mirrored system with a note of the user's own at every level*"""
    for _ref, entityType, entityKey in _EVERY_LEVEL:
        folderId = _linked(dbConn, entityType, entityKey)
        fakeClient.create_document(f"my {entityKey} note", folderId=folderId)
        userFolderId = fakeClient.create_folder(f"my {entityKey} folder", parentFolderId=folderId)
        fakeClient.create_document("deep note", folderId=userFolderId)
    return syncedId


def _linked(dbConn, entityType, entityKey):
    return db.get_craft_link(dbConn, entityType, entityKey)["craft_folder_id"]


def _change_emoji(dbConn, ref, newEmoji=_NEW_EMOJI):
    set_emoji(log=log, dbConn=dbConn, ref=ref, newEmoji=newEmoji).get()


def _snapshot(client):
    return _folders(client), _documents(client)


def _every_folder_link(dbConn):
    return {
        (row["entity_type"], row["entity_key"]): row["craft_folder_id"]
        for row in dbConn.execute("SELECT * FROM craft_links WHERE craft_folder_id IS NOT NULL")
    }


def _expected_after_move(snapshot, oldId, newId, newEmoji=_NEW_EMOJI):
    """*the same space, item for item, except that one folder has a new id and a new emoji*"""
    folderPlaces, documents = snapshot

    def moved(folderId):
        return newId if folderId == oldId else folderId

    def named(folderId, name):
        return folders.display_name(_with_emoji(name, newEmoji)) if folderId == oldId else name

    return (
        {moved(fid): (named(fid, name), moved(parent)) for fid, (name, parent) in folderPlaces.items()},
        {docId: (title, moved(parent)) for docId, (title, parent) in documents.items()},
    )


def _with_emoji(name, newEmoji):
    """*a folder name with the emoji at its end replaced*"""
    return name.rstrip("".join(ch for ch in name if ord(ch) > 0x2000)) + newEmoji


def _refuse(*_args):
    raise CraftApiError("craft API PUT failed (400): no", statusCode=400)


@pytest.mark.parametrize("ref,entityType,entityKey", _EVERY_LEVEL)
def test_set_emoji_leaves_one_folder_with_all_its_contents(
    dbConn, craftSettings, fakeClient, tree, ref, entityType, entityKey,
):
    before, linksBefore = _snapshot(fakeClient), _every_folder_link(dbConn)
    oldId = _linked(dbConn, entityType, entityKey)

    _change_emoji(dbConn, ref)
    summary = _craft(dbConn, craftSettings)

    newId = _linked(dbConn, entityType, entityKey)
    assert newId != oldId
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, newId)
    assert _every_folder_link(dbConn) == {**linksBefore, (entityType, entityKey): newId}
    assert summary["warnings"] == []
    assert summary["folders_created"] == 1
    assert summary["documents_created"] == 0

    settled, linksSettled = _snapshot(fakeClient), _every_folder_link(dbConn)
    summary = _craft(dbConn, craftSettings)
    assert _snapshot(fakeClient) == settled
    assert _every_folder_link(dbConn) == linksSettled
    assert summary["folders_created"] == summary["indexes_refreshed"] == 0
    assert fakeClient.foldersDeleted == [oldId]


def test_repair_emoji_moves_folders_at_every_level_in_one_sync(dbConn, craftSettings, fakeClient, tree):
    """*nested folders that all change name in one run each keep their contents*"""
    for ref, _entityType, _entityKey in _EVERY_LEVEL:
        _change_emoji(dbConn, ref)
    _craft(dbConn, craftSettings)
    before = _snapshot(fakeClient)
    # `repair_emoji` RESETS SYSTEM FOLDERS TO THE SKELETON, AND THE OTHERS TO THEIR STORED EMOJI
    dbConn.execute("UPDATE areas SET emoji = '🐻'")
    dbConn.execute("UPDATE categories SET emoji = '🐻'")
    dbConn.commit()
    oldIds = {key: _linked(dbConn, entityType, key) for _ref, entityType, key in _EVERY_LEVEL[2:]}
    oldIds.update({entityType: _linked(dbConn, entityType, "1") for entityType in ("area", "category")})

    assert len(repair_emoji(log=log, dbConn=dbConn).get()) == 5
    summary = _craft(dbConn, craftSettings)

    newIds = {key: _linked(dbConn, entityType, key) for _ref, entityType, key in _EVERY_LEVEL[2:]}
    newIds.update({entityType: _linked(dbConn, entityType, "1") for entityType in ("area", "category")})
    emojis = {"root.areas": "🧭", "areas.system": "⚙️", "areas.system.01_inbox": "📥", "area": "🐻", "category": "🐻"}
    expected = before
    for key, oldId in oldIds.items():
        expected = _expected_after_move(expected, oldId, newIds[key], emojis[key])
    assert _snapshot(fakeClient) == expected
    assert summary["warnings"] == []
    assert summary["folders_created"] == 5
    assert _craft(dbConn, craftSettings)["folders_created"] == 0


@pytest.mark.parametrize("ref,entityType,entityKey", _EVERY_LEVEL)
def test_a_taken_name_changes_nothing_and_warns(
    dbConn, craftSettings, fakeClient, tree, ref, entityType, entityKey,
):
    oldId = _linked(dbConn, entityType, entityKey)
    oldName, parentId = _folders(fakeClient)[oldId]
    takenId = fakeClient.create_folder(_with_emoji(oldName, _NEW_EMOJI), parentFolderId=parentId)
    fakeClient.create_document("someone else's note", folderId=takenId)
    before, linksBefore = _snapshot(fakeClient), _every_folder_link(dbConn)

    _change_emoji(dbConn, ref)
    for _run in range(2):
        summary = _craft(dbConn, craftSettings)
        assert _snapshot(fakeClient) == before
        assert _every_folder_link(dbConn) == linksBefore
        assert len(summary["warnings"]) == 1
        assert "another folder there has that name" in summary["warnings"][0]
    assert fakeClient.foldersDeleted == []


@pytest.mark.parametrize("ref,entityType,entityKey", _EVERY_LEVEL)
@pytest.mark.parametrize("refusedMethod", ["move_documents", "move_folders"])
def test_a_refused_move_keeps_the_original_link_and_copies_nothing(
    dbConn, craftSettings, fakeClient, tree, monkeypatch, ref, entityType, entityKey, refusedMethod,
):
    before, linksBefore = _snapshot(fakeClient), _every_folder_link(dbConn)
    oldId = _linked(dbConn, entityType, entityKey)
    real = getattr(fakeClient, refusedMethod)
    monkeypatch.setattr(fakeClient, refusedMethod, _refuse)

    _change_emoji(dbConn, ref)
    for _run in range(2):
        summary = _craft(dbConn, craftSettings)
        links = _every_folder_link(dbConn)
        nextId = links.pop((f"{entityType}:next", entityKey))
        assert links == linksBefore
        assert set(_folders(fakeClient)) == set(before[0]) | {nextId}
        assert set(_documents(fakeClient)) == set(before[1])
        assert fakeClient.foldersDeleted == []
        assert len(summary["warnings"]) == 1

    monkeypatch.setattr(fakeClient, refusedMethod, real)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _linked(dbConn, entityType, entityKey) == nextId
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, nextId)


@pytest.mark.parametrize("isIdRenamed", [False, True])
def test_a_half_moved_category_does_not_copy_the_folders_that_did_move(
    dbConn, craftSettings, fakeClient, tree, monkeypatch, isIdRenamed,
):
    """*Craft moves some of the folders and then refuses, so the category's folders are in two places*"""
    before = _snapshot(fakeClient)
    oldId, realMove = _linked(dbConn, "category", "1"), fakeClient.move_folders

    def move_ids_then_refuse(folderIds, parentFolderId):
        if tree["folder"] not in folderIds:
            return realMove(folderIds, parentFolderId)
        realMove([tree["folder"]], parentFolderId)
        _refuse()

    monkeypatch.setattr(fakeClient, "move_folders", move_ids_then_refuse)
    _change_emoji(dbConn, "A11")
    if isIdRenamed:
        _retitle(dbConn)
    _craft(dbConn, craftSettings)
    nextId = _linked(dbConn, "category:next", "1")
    idFolders = [fid for fid, (name, _p) in _folders(fakeClient).items() if name.startswith("A11.10")]
    assert idFolders == [_id_link(dbConn)["craft_folder_id"]]
    assert _folders(fakeClient)[idFolders[0]][1] == nextId
    assert len(_folders(fakeClient)) == len(before[0]) + 1

    monkeypatch.setattr(fakeClient, "move_folders", realMove)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _linked(dbConn, "category", "1") == nextId
    assert oldId not in _folders(fakeClient)
    assert len(_folders(fakeClient)) == len(before[0])
    assert set(_documents(fakeClient)) == set(before[1])


@pytest.mark.parametrize("ref,entityType,entityKey", _EVERY_LEVEL)
@pytest.mark.parametrize("method", ["move_documents", "move_folders", "delete_folder"])
def test_an_interrupted_move_is_completed_by_the_next_sync(
    dbConn, craftSettings, fakeClient, tree, monkeypatch, ref, entityType, entityKey, method,
):
    before, linksBefore = _snapshot(fakeClient), _every_folder_link(dbConn)
    oldId, real = _linked(dbConn, entityType, entityKey), getattr(fakeClient, method)

    def interrupt(*_args):
        raise BackoffBudgetExhausted("retry budget spent")

    monkeypatch.setattr(fakeClient, method, interrupt)
    _change_emoji(dbConn, ref)
    with pytest.raises(BackoffBudgetExhausted):
        _craft(dbConn, craftSettings)
    assert set(_documents(fakeClient)) == set(before[1])
    assert _linked(dbConn, entityType, entityKey) == oldId

    monkeypatch.setattr(fakeClient, method, real)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    newId = _linked(dbConn, entityType, entityKey)
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, newId)
    assert _every_folder_link(dbConn) == {**linksBefore, (entityType, entityKey): newId}


def test_an_emptied_folder_that_craft_will_not_delete_is_reported(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    before, oldId = _snapshot(fakeClient), _linked(dbConn, "category", "1")
    monkeypatch.setattr(fakeClient, "delete_folder", _refuse)
    _change_emoji(dbConn, "A11")
    summary = _craft(dbConn, craftSettings)

    newId = _linked(dbConn, "category", "1")
    foldersAfter, documentsAfter = _snapshot(fakeClient)
    assert foldersAfter.pop(oldId) == before[0][oldId]
    assert (foldersAfter, documentsAfter) == _expected_after_move(before, oldId, newId)
    assert len(summary["warnings"]) == 1
    assert "delete it by hand in Craft" in summary["warnings"][0]


def _rekey(client, old, new):
    client.folders = [
        (new if fid == old else fid, name, new if parent == old else parent) for fid, name, parent in client.folders
    ]
    client.documents = [(d, title, new if folder == old else folder) for d, title, folder in client.documents]


def test_a_new_folder_that_craft_rekeys_during_the_move_is_followed(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    before, oldId, realMove = _snapshot(fakeClient), _linked(dbConn, "category", "1"), fakeClient.move_folders

    def move_then_rekey(folderIds, parentFolderId):
        realMove(folderIds, parentFolderId)
        _rekey(fakeClient, parentFolderId, "folder-rekeyed")

    monkeypatch.setattr(fakeClient, "move_folders", move_then_rekey)
    _change_emoji(dbConn, "A11")
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _linked(dbConn, "category", "1") == "folder-rekeyed"
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, "folder-rekeyed")


def test_the_sync_ends_if_the_new_folder_is_missing_from_the_listing(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    """*going on would create every folder inside it a second time*"""
    before, oldId, realListing = _snapshot(fakeClient), _linked(dbConn, "category", "1"), fakeClient.list_folders

    def without_new_folder():
        def strip(items):
            return [dict(i, folders=strip(i["folders"])) for i in items if not i["name"].endswith(_NEW_EMOJI)]
        return strip(realListing())

    monkeypatch.setattr(fakeClient, "list_folders", without_new_folder)
    _change_emoji(dbConn, "A11")
    with pytest.raises(CraftApiError):
        _craft(dbConn, craftSettings)
    assert fakeClient.foldersDeleted == []

    monkeypatch.setattr(fakeClient, "list_folders", realListing)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, _linked(dbConn, "category", "1"))


def test_a_new_folder_deleted_by_hand_part_way_is_forgotten(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    before, oldId, real = _snapshot(fakeClient), _linked(dbConn, "category", "1"), fakeClient.move_documents
    monkeypatch.setattr(fakeClient, "move_documents", _refuse)
    _change_emoji(dbConn, "A11")
    _craft(dbConn, craftSettings)
    abandonedId = _linked(dbConn, "category:next", "1")
    fakeClient.folders = [folder for folder in fakeClient.folders if folder[0] != abandonedId]

    monkeypatch.setattr(fakeClient, "move_documents", real)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, _linked(dbConn, "category", "1"))


# ---------------------------------------------------------------------- #
# finding a folder by the name in its link, when its id is stale
# ---------------------------------------------------------------------- #

def _add_twin(client, folderId):
    """*a second folder, made by hand, with the same place and name*"""
    name, parentId = _folders(client)[folderId]
    twinId = client.create_folder(name, parentFolderId=parentId)
    client.create_document("someone else's note", folderId=twinId)
    return twinId


def _rename_by_hand(client, folderId, newName):
    client.folders = [(fid, newName if fid == folderId else name, parent) for fid, name, parent in client.folders]


@pytest.mark.parametrize("isChanged", [False, True])
@pytest.mark.parametrize("ref,entityType,entityKey", _EVERY_LEVEL)
def test_two_folders_with_the_recorded_name_are_left_alone_until_one_is_renamed(
    dbConn, craftSettings, fakeClient, tree, ref, entityType, entityKey, isChanged,
):
    """*the id is stale, so nothing says which of the two is ours*"""
    oldId = _linked(dbConn, entityType, entityKey)
    twinId = _add_twin(fakeClient, oldId)
    _rekey(fakeClient, oldId, "folder-rekeyed")
    before, linksBefore = _snapshot(fakeClient), _every_folder_link(dbConn)
    if isChanged:
        _change_emoji(dbConn, ref)

    for _run in range(2):
        summary = _craft(dbConn, craftSettings)
        assert _snapshot(fakeClient) == before
        assert _every_folder_link(dbConn) == linksBefore
        assert len(summary["warnings"]) == 1
        assert "cannot tell which one" in summary["warnings"][0]
        assert "run `aardvark craft_sync`" in summary["warnings"][0]

    _rename_by_hand(fakeClient, twinId, "not ours")
    before = _snapshot(fakeClient)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    newId = _linked(dbConn, entityType, entityKey)
    expected = _expected_after_move(before, "folder-rekeyed", newId) if isChanged else before
    assert _snapshot(fakeClient) == expected


def test_an_unlinked_entity_does_not_get_a_third_folder_of_its_name(dbConn, craftSettings, fakeClient, tree):
    _add_twin(fakeClient, _linked(dbConn, "category", "1"))
    dbConn.execute("DELETE FROM craft_links WHERE entity_type = 'category'")
    dbConn.commit()
    before = _snapshot(fakeClient)

    summary = _craft(dbConn, craftSettings)

    assert _snapshot(fakeClient) == before
    assert db.get_craft_link(dbConn, "category", "1") is None
    assert len(summary["warnings"]) == 1
    # THE REST OF THE SPACE IS STILL SYNCED, AND THE AREA'S INDEX STILL LISTS THE CATEGORY
    areaIndex = db.get_craft_link(dbConn, "system_folder", "areas.10.00_index")["craft_document_id"]
    assert any("A11 doctors" in item["markdown"] for item in fakeClient.get_block(areaIndex)["content"])


def test_a_half_filled_folder_with_a_twin_keeps_both_links(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    before, oldId, realMove = _snapshot(fakeClient), _linked(dbConn, "category", "1"), fakeClient.move_folders
    monkeypatch.setattr(fakeClient, "move_folders", _refuse)
    _change_emoji(dbConn, "A11")
    _craft(dbConn, craftSettings)
    monkeypatch.setattr(fakeClient, "move_folders", realMove)
    nextId = _linked(dbConn, "category:next", "1")
    twinId = _add_twin(fakeClient, nextId)
    _rekey(fakeClient, nextId, "folder-rekeyed")
    halfway, links = _snapshot(fakeClient), _every_folder_link(dbConn)

    assert len(_craft(dbConn, craftSettings)["warnings"]) == 1
    assert _snapshot(fakeClient) == halfway
    assert _every_folder_link(dbConn) == links

    fakeClient.documents = [document for document in fakeClient.documents if document[2] != twinId]
    fakeClient.delete_folder(twinId)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, "folder-rekeyed")


def test_a_twin_that_appears_while_the_new_folder_is_rekeyed_keeps_both_links(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    before, oldId, realMove = _snapshot(fakeClient), _linked(dbConn, "category", "1"), fakeClient.move_folders

    def move_then_rekey(folderIds, parentFolderId):
        realMove(folderIds, parentFolderId)
        _add_twin(fakeClient, parentFolderId)
        _rekey(fakeClient, parentFolderId, "folder-rekeyed")

    monkeypatch.setattr(fakeClient, "move_folders", move_then_rekey)
    _change_emoji(dbConn, "A11")
    summary = _craft(dbConn, craftSettings)

    assert len(summary["warnings"]) == 1
    assert fakeClient.foldersDeleted == []
    assert _linked(dbConn, "category", "1") == oldId
    assert db.get_craft_link(dbConn, "category:next", "1") is not None
    assert set(before[1]) < set(_documents(fakeClient))
    assert [name for name, _p in _folders(fakeClient).values()].count("A11.10 cardiologist") == 1


@pytest.mark.parametrize("spaceId,isFollowed", [("space-1", True), ("space-2", False), (None, True)])
def test_a_recorded_name_is_followed_only_in_the_space_it_was_recorded_in(
    dbConn, craftSettings, fakeClient, tree, spaceId, isFollowed,
):
    """*the same names in another space are another system's folders*"""
    _rekey(fakeClient, _linked(dbConn, "category", "1"), "folder-rekeyed")
    if spaceId is None:
        dbConn.execute("UPDATE craft_links SET craft_url = replace(craft_url, '&spaceId=space-1', '')")
        dbConn.commit()
    else:
        fakeClient.spaceId = spaceId
    _change_emoji(dbConn, "A11")
    _craft(dbConn, craftSettings)
    assert ("folder-rekeyed" not in _folders(fakeClient)) == isFollowed
    assert fakeClient.foldersDeleted == (["folder-rekeyed"] if isFollowed else [])


# ---------------------------------------------------------------------- #
# interruptions, and folders that vanish
# ---------------------------------------------------------------------- #

def test_a_sync_killed_between_the_delete_and_the_link_is_completed(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    before, oldId, realFinish = _snapshot(fakeClient), _linked(dbConn, "category", "1"), db.finish_craft_folder_move

    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(db, "finish_craft_folder_move", killed)
    _change_emoji(dbConn, "A11")
    with pytest.raises(KeyboardInterrupt):
        _craft(dbConn, craftSettings)
    assert fakeClient.foldersDeleted == [oldId]
    nextId = _linked(dbConn, "category:next", "1")

    monkeypatch.setattr(db, "finish_craft_folder_move", realFinish)
    summary = _craft(dbConn, craftSettings)
    assert summary["warnings"] == []
    assert summary["folders_created"] == 0
    assert _linked(dbConn, "category", "1") == nextId
    assert db.get_craft_link(dbConn, "category:next", "1") is None
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, nextId)


@pytest.mark.parametrize("rekeyed", ["new", "old", "both"])
def test_folders_rekeyed_between_two_runs_are_still_found(
    dbConn, craftSettings, fakeClient, tree, monkeypatch, rekeyed,
):
    before, oldId, realMove = _snapshot(fakeClient), _linked(dbConn, "category", "1"), fakeClient.move_folders
    monkeypatch.setattr(fakeClient, "move_folders", _refuse)
    _change_emoji(dbConn, "A11")
    _craft(dbConn, craftSettings)
    monkeypatch.setattr(fakeClient, "move_folders", realMove)
    nextId = _linked(dbConn, "category:next", "1")
    if rekeyed != "old":
        _rekey(fakeClient, nextId, "new-rekeyed")
        nextId = "new-rekeyed"
    if rekeyed != "new":
        _rekey(fakeClient, oldId, "old-rekeyed")

    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _linked(dbConn, "category", "1") == nextId
    assert _snapshot(fakeClient) == _expected_after_move(before, oldId, nextId)


def test_an_old_folder_that_vanishes_during_the_move_keeps_the_move_record(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    """*someone deletes it in the app; Craft then refuses the rest of the move*"""
    oldId, realMove = _linked(dbConn, "category", "1"), fakeClient.move_folders

    def move_then_vanish(folderIds, parentFolderId):
        realMove(folderIds, parentFolderId)
        fakeClient.folders = [folder for folder in fakeClient.folders if folder[0] != oldId]
        _refuse()

    monkeypatch.setattr(fakeClient, "move_folders", move_then_vanish)
    _change_emoji(dbConn, "A11")
    foldersBefore = len(_folders(fakeClient))
    summary = _craft(dbConn, craftSettings)
    assert len(summary["warnings"]) == 1
    assert "A11 doctors" in summary["warnings"][0]
    nextId = _linked(dbConn, "category:next", "1")
    assert len(_folders(fakeClient)) == foldersBefore

    monkeypatch.setattr(fakeClient, "move_folders", realMove)
    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _linked(dbConn, "category", "1") == nextId
    assert len(_folders(fakeClient)) == foldersBefore


def test_a_missing_document_count_keeps_the_old_category_folder(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    realListing = fakeClient.list_folders

    def without_counts():
        def strip(items):
            return [{"id": i["id"], "name": i["name"], "folders": strip(i["folders"])} for i in items]
        return strip(realListing())

    monkeypatch.setattr(fakeClient, "list_folders", without_counts)
    _change_emoji(dbConn, "A11")
    foldersBefore = len(_folders(fakeClient))
    summary = _craft(dbConn, craftSettings)
    assert fakeClient.foldersDeleted == []
    assert len(summary["warnings"]) == 1
    assert "could not be confirmed empty" in summary["warnings"][0]
    assert len(_folders(fakeClient)) == foldersBefore + 1


# ---------------------------------------------------------------------- #
# what a move costs, and who sees it
# ---------------------------------------------------------------------- #

_FOLDER_CALLS = (
    "list_folders", "folder_documents", "create_folder", "move_documents", "move_folders", "delete_folder",
    "retitle_document",
)


def _record_calls(monkeypatch, client):
    calls = []
    for name in _FOLDER_CALLS:
        def recorded(*args, _name=name, _real=getattr(client, name), **kwargs):
            calls.append(_name)
            return _real(*args, **kwargs)
        monkeypatch.setattr(client, name, recorded)
    return calls


def test_a_rename_makes_only_the_calls_it_needs(dbConn, craftSettings, fakeClient, syncedId, monkeypatch):
    """*Craft allows about 100 requests per window*"""
    _retitle(dbConn)
    calls = _record_calls(monkeypatch, fakeClient)
    _craft(dbConn, craftSettings)
    assert calls == [
        "list_folders",
        "create_folder", "retitle_document", "folder_documents", "move_documents", "move_folders",
        # A DELETE ALWAYS NEEDS A LISTING MADE AFTER THE MOVE
        "list_folders", "folder_documents", "delete_folder",
    ]


def test_a_move_skips_the_calls_that_have_nothing_to_do(
    dbConn, craftSettings, fakeClient, syncedId, monkeypatch,
):
    """*an inbox with nothing in it still has to be confirmed empty*"""
    _change_emoji(dbConn, "areas.system.01_inbox")
    calls = _record_calls(monkeypatch, fakeClient)
    _craft(dbConn, craftSettings)
    assert calls == ["list_folders", "create_folder", "list_folders", "folder_documents", "delete_folder"]


def test_an_ordinary_sync_does_not_touch_the_move_records(dbConn, craftSettings, fakeClient, syncedId):
    statements = []
    dbConn.set_trace_callback(statements.append)
    _craft(dbConn, craftSettings)
    dbConn.set_trace_callback(None)
    assert [sql for sql in statements if sql.startswith("DELETE")] == []


def test_a_half_finished_move_is_invisible_outside_the_sync(
    dbConn, craftSettings, fakeClient, tree, monkeypatch,
):
    categoryPath = db.get_category(dbConn, "areas", 11)["folder_path"]

    def outputs():
        shown = []
        monkeypatch.setattr(
            "aardvark_jd.browse.picker.select_one", lambda options, **_kw: shown.extend(o[1] for o in options),
        )
        browse(log=log, dbConn=dbConn, settings=craftSettings).get()
        opened = []
        monkeypatch.setattr(open_craft, "_open", lambda self, url: opened.append(url))
        open_craft(log=log, dbConn=dbConn, path=categoryPath, settings=craftSettings).get()
        return (
            [dict(row) for row in search(log=log, dbConn=dbConn, terms=["doctors"]).get()],
            [dict(row) for row in dbConn.execute("SELECT * FROM search_index")],
            shown, opened, json_output.entity_records(db.entities_with_links(dbConn)),
        )

    before = outputs()
    db.start_craft_folder_move(
        dbConn, "category", "1", newFolderId="half-filled",
        newUrl="craftdocs://openfolder?folderId=half-filled&spaceId=space-1&title=half",
    )
    assert outputs() == before
    assert "half-filled" not in str(before)


def test_a_migrated_move_whose_old_folder_is_gone_settles_on_the_new_one(
    dbConn, craftSettings, fakeClient, syncedId,
):
    """*the row that v6 kept as `id:previous` can name a folder that was deleted since*"""
    idKey = str(db.get_id(dbConn, "areas", 11, 10)["id_id"])
    db.upsert_craft_link(
        dbConn, "id:previous", idKey, craftFolderId="gone",
        craftUrl="craftdocs://openfolder?folderId=gone&spaceId=space-1&title=A11.10 gone",
    )
    db.set_meta(dbConn, "schema_version", "6")
    db.initialise_schema(dbConn)
    assert _id_link(dbConn)["craft_folder_id"] == "gone"
    before = _snapshot(fakeClient)

    assert _craft(dbConn, craftSettings)["warnings"] == []
    assert _id_link(dbConn)["craft_folder_id"] == syncedId["folder"]
    assert _id_link(dbConn, "id:next") is None
    assert _snapshot(fakeClient) == before
