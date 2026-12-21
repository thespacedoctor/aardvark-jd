"""
*the Craft connection ID, credentials and control characters stay out of every remote error*

Every ID and token here is a dummy, and every request is scripted or goes to a closed loopback port.
"""

import json
import logging
import socket
import sys
import traceback

import pytest
import requests
from docopt import docopt

from aardvark_jd import background_sync, cl_utils, db, http_retry, paths, settings_writer
from aardvark_jd.connect_dropbox import connect_dropbox
from aardvark_jd.connect_gdrive import connect_gdrive
from aardvark_jd.craft_client import CraftApiError, CraftClient
from aardvark_jd.dropbox_client import DropboxApiError, DropboxClient
from aardvark_jd.gdrive_client import GDriveApiError, GDriveClient
from aardvark_jd.todoist_client import TodoistApiError, TodoistClient

DUMMY_ID = "DummyConn401Id429"
DUMMY_TOKEN = "pdk_dummy-credential"
CRAFT_URL = f"https://connect.craft.do/links/{DUMMY_ID}/api/v1"
CONTROL_TEXT = "bad\x1b]0;owned\x07 \x1b[2Jgate\x9bway\r\nnext\u202eline"
CONTROL_CHARACTERS = "\x1b\x07\x9b\r\u202e"

log = logging.getLogger("test_remote_error_cleaning")


class FakeResponse:
    def __init__(self, status_code=200, json_body=None, text="", headers=None):
        self.status_code = status_code
        self._json_body = json_body if json_body is not None else {}
        self.text = text
        self.content = b"1" if json_body is not None else b""
        self.ok = 200 <= status_code < 300
        self.headers = headers or {}

    def json(self):
        return self._json_body


def _echo(url):
    """*a response body that repeats the request URL and its credentials, with control characters*"""
    return f'{CONTROL_TEXT} {{"url": "{url}", "sent": "Bearer {DUMMY_TOKEN}"}}'


def _connection_error(url):
    """*what `requests` raises when a host refuses the connection, with the URL path in its text*"""
    return requests.ConnectionError(f"Max retries exceeded with url: {url} (Caused by \x1b[2J)")


def _timeout(url):
    return requests.ReadTimeout(f"Read timed out: {url}")


def _status(statusCode):
    return lambda url: FakeResponse(statusCode, text=_echo(url), headers={
        "Retry-After": "1", "X-RateLimit-Remaining": "0",
        "Set-Cookie": "session=dummy-cookie", "Location": url,
    })


CRAFT_FAILURES = {
    "connection error": (_connection_error, "network"),
    "timeout": (_timeout, "network"),
    "404": (_status(404), "not-found"),
    "429": (_status(429), "rate-limited"),
    "500": (_status(500), "unknown"),
}


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    monkeypatch.setattr(http_retry, "_sleep", lambda seconds: None)


@pytest.fixture
def retryLog(caplog, monkeypatch):
    """*captured logs, with the retry logger on although set-up normally disables it*"""
    monkeypatch.setattr(http_retry.log, "disabled", False)
    monkeypatch.setattr(log, "disabled", False)
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.fixture
def failRequests(monkeypatch):
    """*make every HTTP request fail in one scripted way*"""

    def install(failure):
        def fakeRequest(self, method, url, **kwargs):
            outcome = failure(url)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(requests.Session, "request", fakeRequest)

    return install


def _full_text(error):
    """*an exception's formatted traceback, and every exception it is chained to, suppressed or not*"""
    parts = ["".join(traceback.format_exception(error))]
    while error is not None:
        parts += [str(error), repr(error), repr(getattr(error, "responseText", ""))]
        error = error.__cause__ or error.__context__
    return "\n".join(parts)


def _assert_clean(text):
    assert DUMMY_ID not in text
    assert DUMMY_TOKEN not in text
    assert not set(CONTROL_CHARACTERS) & set(text)


# ------------------------------------------------------------- the craft client

@pytest.mark.parametrize("name", CRAFT_FAILURES)
def test_a_craft_failure_names_the_service_and_path_but_not_the_connection(name, failRequests, retryLog):
    failure, expectedClass = CRAFT_FAILURES[name]
    failRequests(failure)

    with pytest.raises((CraftApiError, requests.RequestException)) as excInfo:
        CraftClient(apiUrl=CRAFT_URL, apiToken=DUMMY_TOKEN).list_folders()

    _assert_clean(_full_text(excInfo.value))
    _assert_clean(retryLog.text)
    assert "craft API GET /folders failed" in str(excInfo.value)
    assert background_sync.classify_failure(excInfo.value) == expectedClass
    if name != "404":
        assert "craft API GET /folders" in retryLog.text


def test_a_real_refused_connection_does_not_expose_the_connection_id(retryLog):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with pytest.raises(requests.ConnectionError) as excInfo:
        CraftClient(
            apiUrl=f"http://127.0.0.1:{port}/links/{DUMMY_ID}/api/v1", apiToken=DUMMY_TOKEN,
        ).list_folders()

    _assert_clean(_full_text(excInfo.value))
    _assert_clean(retryLog.text)


@pytest.mark.parametrize("apiUrl,apiToken", [
    (f"connect.craft.do/links/{DUMMY_ID}/api/v1", DUMMY_TOKEN),
    (CRAFT_URL, f"{DUMMY_TOKEN}\n"),
])
def test_a_mistyped_url_or_token_is_not_repeated_in_the_error(apiUrl, apiToken):
    with pytest.raises(requests.RequestException) as excInfo:
        CraftClient(apiUrl=apiUrl, apiToken=apiToken).list_folders()

    _assert_clean(_full_text(excInfo.value))


def test_an_encoded_or_recased_connection_id_is_removed_from_a_response(failRequests):
    failRequests(lambda url: FakeResponse(400, text="saw dummy%2Fid%3D%3D and DUMMY/ID=="))

    with pytest.raises(CraftApiError) as excInfo:
        CraftClient(
            apiUrl="https://connect.craft.do/links/dummy%2Fid%3D%3D/api/v1", apiToken=DUMMY_TOKEN,
        ).list_folders()

    assert "dummy" not in _full_text(excInfo.value).lower()


def test_a_rate_limit_message_keeps_only_the_headers_about_the_limit(failRequests, retryLog):
    failRequests(_status(429))

    with pytest.raises(CraftApiError):
        CraftClient(apiUrl=CRAFT_URL, apiToken=DUMMY_TOKEN).list_folders()

    assert "Retry-After" in retryLog.text
    assert "X-RateLimit-Remaining" in retryLog.text
    assert "Set-Cookie" not in retryLog.text
    assert "Location" not in retryLog.text


def test_a_request_made_without_a_label_reports_the_host_only(failRequests, retryLog):
    failRequests(_connection_error)

    with pytest.raises(requests.ConnectionError) as excInfo:
        http_retry.request_with_retry(
            requests.Session(), "GET", f"{CRAFT_URL}/folders", budget=http_retry.RunBudget(),
        )

    assert "connect.craft.do" in str(excInfo.value)
    _assert_clean(_full_text(excInfo.value))
    _assert_clean(retryLog.text)


# ------------------------------------------------------------- the other clients

def _token_then(outcome):
    """*a fake `Session.post` that grants an access token, then gives one scripted outcome*"""

    def fakePost(self, url, **kwargs):
        if url.endswith("/token"):
            return FakeResponse(json_body={"access_token": "dummy-access", "expires_in": 3600})
        result = outcome(url)
        if isinstance(result, Exception):
            raise result
        return result

    return fakePost


def _gdrive_call():
    GDriveClient(clientId="cid", clientSecret="dummy-secret", refreshToken=DUMMY_TOKEN).list_child_folders("root")


def _todoist_call():
    TodoistClient(apiToken=DUMMY_TOKEN).list_projects()


def _dropbox_call():
    DropboxClient(appKey="key", appSecret="dummy-secret", refreshToken=DUMMY_TOKEN).shared_link("/A11")


OTHER_CLIENTS = {
    "gdrive": (_gdrive_call, GDriveApiError, "google drive GET /files failed"),
    "todoist": (_todoist_call, TodoistApiError, "todoist API GET /projects failed"),
    "dropbox": (
        _dropbox_call, DropboxApiError, "dropbox API /sharing/create_shared_link_with_settings failed",
    ),
}


@pytest.mark.parametrize("name", OTHER_CLIENTS)
def test_a_quoted_response_is_cleaned_for_every_client(name, failRequests, monkeypatch, retryLog):
    call, errorType, expected = OTHER_CLIENTS[name]
    failRequests(_status(429))
    monkeypatch.setattr(requests.Session, "post", _token_then(_status(429)))

    with pytest.raises(errorType) as excInfo:
        call()

    _assert_clean(_full_text(excInfo.value))
    _assert_clean(retryLog.text)
    assert f"{expected} (429): bad" in str(excInfo.value)
    assert background_sync.classify_failure(excInfo.value) == "rate-limited"


@pytest.mark.parametrize("name", OTHER_CLIENTS)
def test_a_connection_error_is_cleaned_for_every_client(name, failRequests, monkeypatch, retryLog):
    call, _errorType, expected = OTHER_CLIENTS[name]
    failRequests(_connection_error)
    monkeypatch.setattr(requests.Session, "post", _token_then(_connection_error))

    with pytest.raises(requests.ConnectionError) as excInfo:
        call()

    _assert_clean(_full_text(excInfo.value))
    _assert_clean(retryLog.text)
    assert f"{expected}: connection error" in str(excInfo.value)
    assert background_sync.classify_failure(excInfo.value) == "network"


@pytest.mark.parametrize("call,errorType,expected", [
    (_gdrive_call, GDriveApiError, "google drive token refresh failed"),
    (_dropbox_call, DropboxApiError, "dropbox token refresh failed"),
])
def test_a_failed_token_refresh_is_cleaned(call, errorType, expected, monkeypatch):
    monkeypatch.setattr(requests.Session, "post", lambda self, url, **kwargs: _status(400)(url))
    with pytest.raises(errorType) as refused:
        call()

    def unreachable(self, url, **kwargs):
        raise _connection_error(url)

    monkeypatch.setattr(requests.Session, "post", unreachable)
    with pytest.raises(requests.ConnectionError) as unreached:
        call()

    for excInfo in (refused, unreached):
        _assert_clean(_full_text(excInfo.value))
        assert expected in str(excInfo.value)


def _exchange_dropbox_code():
    connect_dropbox(
        log=log, appKey="key", appSecret=DUMMY_TOKEN, pathToSettingsFile="unused",
    )._exchange_code("dummy-code", "dummy-verifier")


def _exchange_google_code():
    connect_gdrive(
        log=log, clientId="cid", clientSecret=DUMMY_TOKEN, pathToSettingsFile="unused",
    )._exchange_code("dummy-code", "dummy-verifier", "http://127.0.0.1/")


@pytest.mark.parametrize("exchange,expected", [
    (_exchange_dropbox_code, "dropbox authorisation failed"),
    (_exchange_google_code, "google token exchange failed"),
])
def test_a_failed_sign_in_exchange_is_cleaned(exchange, expected, monkeypatch):
    timeouts = []

    def refuse(url, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return _status(400)(url)

    monkeypatch.setattr(requests, "post", refuse)
    with pytest.raises(ValueError) as excInfo:
        exchange()

    _assert_clean(_full_text(excInfo.value))
    assert expected in str(excInfo.value)
    assert timeouts == [http_retry.HTTP_TIMEOUT]


# ------------------------------------------------------------- the sync and the commands

OLD_REASON = f"Max retries exceeded with url: /links/{DUMMY_ID}/api/v1/folders"
CRAFT_SETTINGS = {"enabled": True, "api_url": CRAFT_URL, "api_token": DUMMY_TOKEN}


def _run(*argv):
    cl_utils.main(docopt(cl_utils.__doc__, list(argv)))


@pytest.fixture
def system(tmp_path, monkeypatch, capsys):
    """*a real system under a temporary home, holding the ID `A11.10`, with no mirror connected*"""
    monkeypatch.setenv("HOME", str(tmp_path))
    parentPath = tmp_path / "parent"
    parentPath.mkdir()
    _run("init", "TestSystem", str(parentPath))
    _run("add_area", "A", "Health", "desc", "-e", "H")
    _run("add_category", "A10-19", "Doctors", "desc", "-e", "D")
    _run("add_id", "A11", "Cardiologist", "desc")
    capsys.readouterr()
    return tmp_path


@pytest.fixture
def craftSystem(system):
    """*the same system with Craft connected and a document recorded for `A11.10`*"""
    settingsPath = str(system / ".config" / "aardvark" / "aardvark.yaml")
    settings = settings_writer.read_settings(settingsPath)
    settings_writer.write_settings(settingsPath, {**settings, "craft": CRAFT_SETTINGS})
    dbConn = _index(system)
    idRow = db.get_id(dbConn, "areas", 11, 10)
    db.upsert_craft_link(dbConn, "id:index", str(idRow["id_id"]), craftDocumentId="doc-1")
    dbConn.close()
    return system


def _index(home):
    return db.get_connection(paths.find_db_path(str(home / "parent" / "TestSystem")))


def _drift_reason(home):
    dbConn = _index(home)
    try:
        row = dbConn.execute("SELECT * FROM sync_drift WHERE mirror = 'craft'").fetchone()
        return row["last_failure_reason"], row["last_failure_class"]
    finally:
        dbConn.close()


@pytest.fixture
def commandLog(system, monkeypatch):
    """
    *every message a command logs, with the retry logger on although set-up disables it*

    Set-up configures logging once per process, so only the first command in
    a test run writes to its own log file. This records the messages instead.
    """
    messages = []
    monkeypatch.setattr(http_retry.log, "disabled", False)
    monkeypatch.setattr(
        logging.Logger, "callHandlers", lambda self, record: messages.append(record.getMessage()),
    )
    return messages


def _assert_everything_clean(captured, messages):
    _assert_clean(captured.out)
    _assert_clean(captured.err)
    _assert_clean("\n".join(messages))


@pytest.mark.parametrize("name", CRAFT_FAILURES)
@pytest.mark.parametrize("command", [
    ["craft_sync"],
    ["add_area", "A", "Money", "desc", "-e", "M", "--wait"],
    ["add_area", "A", "Money", "desc", "-e", "M", "--wait", "--json"],
])
def test_a_failed_sync_is_clean_in_the_output_the_log_and_the_index(
        name, command, craftSystem, failRequests, commandLog, capsys):
    failure, expectedClass = CRAFT_FAILURES[name]
    failRequests(failure)

    try:
        _run(*command)
    except SystemExit:
        pass

    captured = capsys.readouterr()
    _assert_everything_clean(captured, commandLog)
    assert any("craft sync failed" in message for message in commandLog)
    assert f"craft sync failed ({expectedClass}): craft API GET /" in captured.err
    reason, failureClass = _drift_reason(craftSystem)
    _assert_clean(reason)
    assert failureClass == expectedClass


@pytest.mark.parametrize("syncSucceeds", [True, False])
def test_the_next_sync_removes_an_old_reason_that_holds_the_connection_id(
        syncSucceeds, craftSystem, failRequests, monkeypatch, retryLog):
    dbConn = _index(craftSystem)
    db.record_sync_failure(dbConn, "craft", OLD_REASON, "network")
    if syncSucceeds:
        class healthy_sync:
            def __init__(self, **kwargs):
                pass

            def get(self):
                return {}

        monkeypatch.setattr("aardvark_jd.craft_sync.craft_sync", healthy_sync)
    else:
        failRequests(_connection_error)

    background_sync.run_mirrors(log, dbConn, {"craft": CRAFT_SETTINGS})

    stored = [tuple(row) for row in dbConn.execute("SELECT * FROM sync_drift")]
    dbConn.close()
    _assert_clean(repr(stored))
    assert bool(_drift_reason(craftSystem)[0]) is not syncSucceeds
    _assert_clean(retryLog.text)


@pytest.mark.parametrize("name", CRAFT_FAILURES)
@pytest.mark.parametrize("jsonRequested", [True, False])
def test_an_archive_warning_is_clean(name, jsonRequested, craftSystem, failRequests, commandLog, capsys):
    failRequests(CRAFT_FAILURES[name][0])

    _run("archive", "A11.10", *(["--json"] if jsonRequested else []))

    captured = capsys.readouterr()
    _assert_everything_clean(captured, commandLog)
    shown = " ".join(json.loads(captured.out)["result"]["warnings"]) if jsonRequested else captured.err
    _assert_clean(shown)
    assert "could not add the Craft archive banner: craft API POST /blocks failed" in shown


@pytest.mark.parametrize("name", CRAFT_FAILURES)
def test_a_failed_connect_craft_prints_a_clear_error(name, system, failRequests, commandLog, capsys):
    failRequests(CRAFT_FAILURES[name][0])

    with pytest.raises(SystemExit) as excInfo:
        _run("connect_craft", CRAFT_URL, DUMMY_TOKEN)

    captured = capsys.readouterr()
    assert excInfo.value.code == 1
    assert "error: craft API GET /" in captured.err
    assert "Traceback" not in captured.err
    _assert_everything_clean(captured, commandLog)


@pytest.mark.parametrize("failure", [_connection_error, _timeout])
def test_a_failed_connect_dropbox_prints_a_clear_error(failure, system, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "dummy-code")
    monkeypatch.setattr("webbrowser.open", lambda url: True)

    def unreachable(url, **kwargs):
        raise failure(url)

    monkeypatch.setattr(requests, "post", unreachable)

    with pytest.raises(SystemExit) as excInfo:
        _run("connect_dropbox", "key", "dummy-secret")

    captured = capsys.readouterr()
    assert excInfo.value.code == 1
    assert "error: dropbox authorisation failed: " in captured.err
    assert "Traceback" not in captured.err


def test_debug_logging_does_not_record_the_connect_credentials(system, failRequests, commandLog, monkeypatch, capsys):
    monkeypatch.setattr(logging.getLogger("fundamentals.logs"), "level", logging.DEBUG)
    logging.getLogger("fundamentals.logs").manager._clear_cache()
    failRequests(_connection_error)

    with pytest.raises(SystemExit):
        _run("connect_craft", CRAFT_URL, DUMMY_TOKEN)

    assert "connect_craft = True" in commandLog
    _assert_everything_clean(capsys.readouterr(), commandLog)
