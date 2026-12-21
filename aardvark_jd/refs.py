#!/usr/bin/env python
# encoding: utf-8
"""
*Resolve a Johnny Decimal reference to the index row it names*

`resolve_ref` is shared by `archive.archive` and `change_dir.resolve_path` -
both need the same "what does this ref point at" ladder (ID first, then
area, then category), and both want the same clear `ValueError` when it does
not resolve. `resolve_user_id` is shared by `rename` and `adopt`, which take
user-created IDs only.

Author
: David Young
"""

from aardvark_jd import codes, db, folders


def resolve_ref(dbConn, ref, commandHint):
    """
    *resolve a Johnny Decimal reference to the entity it names*

    **Key Arguments:**

    - ``dbConn`` -- an open SQLite connection
    - ``ref`` -- the reference as typed, e.g. `"A10-19"`, `"A11"` or `"A11.10"`
    - ``commandHint`` -- the command name to quote in the "not a reference" error, e.g. `"archive"`

    **Return:**

    - ``entityType`` -- `"area"`, `"category"` or `"id"`
    - ``domain`` -- the entity's domain
    - ``row`` -- the index row, carrying `folder_path`

    **Raises:**

    - ``ValueError`` -- if the ref is not a Johnny Decimal reference, or does not resolve

    **Usage:**

    ```python
    from aardvark_jd import refs
    entityType, domain, row = refs.resolve_ref(dbConn, "A11.10", "cd")
    ```
    """
    ref = (ref or "").strip().upper()
    if not (codes.is_jd_ref(ref) or codes.is_id_ref(ref)):
        raise ValueError(
            f"'{ref}' is not a Johnny Decimal reference - {commandHint} takes an area "
            "(\"A10-19\"), a category (\"A11\") or an ID (\"A11.10\")"
        )

    # RESOLVE AN ID FIRST - `domain_from_ref` ONLY UNDERSTANDS AREA AND
    # CATEGORY SHAPES, AND WOULD REJECT AN ID REF OUTRIGHT.
    if codes.is_id_ref(ref):
        domain, acNumber, itemNumber = codes.split_id_ref(ref)
        row = db.get_id(dbConn, domain, acNumber, itemNumber)
        if not row:
            raise ValueError(f"no ID '{ref}' in the index")
        return "id", domain, row

    domain = codes.domain_from_ref(ref)

    if codes.parse_area_ref_is_area(ref):
        decadeStart = codes.parse_area_ref(ref)
        row = db.get_area(dbConn, domain, decadeStart)
        if not row:
            raise ValueError(f"no area '{ref}' in the index")
        return "area", domain, row

    acNumber = codes.parse_category_ref(ref)
    row = db.get_category(dbConn, domain, acNumber)
    if not row:
        raise ValueError(f"no category '{ref}' in the index")
    return "category", domain, row


def resolve_user_id(dbConn, ref, commandName):
    """
    *resolve a reference to a user-created ID, refusing anything else*

    **Key Arguments:**

    - ``dbConn`` -- an open SQLite connection
    - ``ref`` -- the reference as typed, e.g. `"a11.10"`
    - ``commandName`` -- the command to name in the error, e.g. `"rename"`

    **Return:**

    - ``domain``, ``idRow`` -- the ID's domain and its `ids` row

    **Raises:**

    - ``ValueError`` -- if the ref is not an ID, is a reserved one, or is not in the index
    """
    ref = (ref or "").strip().upper()
    if not codes.is_id_ref(ref):
        raise ValueError(
            f"cannot {commandName} '{ref}' - `{commandName}` takes IDs only, projects included (e.g. \"A11.10\")"
        )
    domain, acNumber, itemNumber = codes.split_id_ref(ref)
    if itemNumber < folders.MIN_ITEM_NUMBER:
        raise ValueError(f"cannot {commandName} '{ref}' - `.00` to `.09` are reserved system IDs")
    idRow = db.get_id(dbConn, domain, acNumber, itemNumber)
    if idRow is None:
        raise ValueError(f"no ID '{ref}' in the index")
    return domain, idRow
