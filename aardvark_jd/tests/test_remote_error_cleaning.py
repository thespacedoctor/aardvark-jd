"""
*the Craft connection ID, credentials and control characters stay out of every remote error*

Every ID and token here is a dummy, and every request is scripted or goes to a closed loopback port.
"""

import json
import logging
import os
import pathlib
import socket
import subprocess
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests
from docopt import docopt

from aardvark_jd import background_sync, cl_utils, db, http_retry, oauth, paths, settings_writer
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


# ------------------------------------------------------------- finding a secret in text

def test_a_short_secret_leaves_ordinary_text_and_the_reason_class_alone(failRequests):
    failRequests(lambda url: FakeResponse(401, text="unauthorized: the token is not valid"))

    with pytest.raises(CraftApiError) as excInfo:
        CraftClient(apiUrl="https://connect.craft.do/links/token/api/v1", apiToken="a").list_folders()

    assert str(excInfo.value) == "craft API GET /folders failed (401): unauthorized: the token is not valid"
    assert background_sync.classify_failure(excInfo.value) == "auth"


@pytest.mark.parametrize("secret,text", [
    ('dummy/"id"/x', r'saw dummy/\"id\"/x'),
    ('dummy/"id"/x', r'saw dummy\/\"id\"\/x'),
    ("dummy-\u00e9-id", r"saw dummy-\u00e9-id"),
    ("dummy id/x+y", "saw dummy+id%2Fx%2By"),
    ("dummy id/x+y", "saw dummy%20id/x%2By"),
    ("dummy-identifier", "saw dummy-iden\r\n  tifier"),
    ("dummy-identifier", "saw dummy\x00-iden\u200dtifier"),
    ("dummy-identifier", "saw d u m m y-identifier"),
])
def test_an_escaped_encoded_or_split_secret_is_removed(secret, text):
    assert http_retry.clean_text(text, (secret,)) == "saw [redacted]"


@pytest.mark.parametrize("secrets", [("aaaaaabbbbbb", "bbbbbbcccccc"), ("bbbbbbcccccc", "aaaaaabbbbbb")])
def test_overlapping_secrets_leave_no_part_of_either(secrets):
    assert http_retry.clean_text("saw aaaaaabbbbbbcccccc here", secrets) == "saw [redacted] here"


def test_a_numeric_or_missing_secret_is_accepted():
    assert http_retry.clean_text("saw 1234567890", (1234567890, None, "")) == "saw [redacted]"


@pytest.mark.parametrize("outcome", [_connection_error, _status(400)])
def test_control_characters_in_an_item_id_do_not_reach_a_message(outcome, failRequests, retryLog):
    failRequests(outcome)

    with pytest.raises((TodoistApiError, requests.RequestException)) as excInfo:
        TodoistClient(apiToken=DUMMY_TOKEN).archive_project("item\x1b[2J\x07")

    _assert_clean(str(excInfo.value))
    _assert_clean(retryLog.text)
    assert "/projects/item[2J/archive" in str(excInfo.value)


@pytest.mark.parametrize("outcome", [_connection_error, _status(400), _status(429)])
def test_a_secret_in_a_request_path_does_not_reach_a_message(outcome, failRequests, retryLog):
    failRequests(outcome)

    with pytest.raises((TodoistApiError, requests.RequestException)) as excInfo:
        TodoistClient(apiToken=DUMMY_TOKEN).archive_project(DUMMY_TOKEN)

    _assert_clean(str(excInfo.value))
    _assert_clean(retryLog.text)
    assert "/projects/[redacted]/archive" in str(excInfo.value)


def test_a_token_that_cannot_be_sent_raises_a_clean_error():
    # A LISTENING PORT, SO THE REQUEST GETS AS FAR AS WRITING ITS HEADERS.
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        with pytest.raises(requests.RequestException) as excInfo:
            CraftClient(
                apiUrl=f"http://127.0.0.1:{server.getsockname()[1]}/links/{DUMMY_ID}/api/v1",
                apiToken=f"{DUMMY_TOKEN}\u2019",
            ).list_folders()

    assert "the request could not be completed" in str(excInfo.value)
    _assert_clean(_full_text(excInfo.value))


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
    *every message a command logs, with its loggers on although set-up can disable them*

    Set-up configures logging once per process, so only the first command in
    a test run writes to its own log file. This records the messages instead.
    """
    messages = []
    # THE MESSAGE, FOLLOWED BY THE TRACEBACK IF THE RECORD CARRIES ONE.
    formatter = logging.Formatter("%(message)s")
    monkeypatch.setattr(http_retry.log, "disabled", False)
    # THE COMMANDS' OWN LOGGER. WHICH TESTS RAN BEFORE DECIDES WHETHER IT IS OFF.
    monkeypatch.setattr(logging.getLogger("fundamentals.logs"), "disabled", False)
    monkeypatch.setattr(
        logging.Logger, "callHandlers", lambda self, record: messages.append(formatter.format(record)),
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
    # THE LEVEL ITSELF WILL NOT DO: FROM `fundamentals` 3 ON, EVERY COMMAND SETS IT AGAIN.
    monkeypatch.setattr(logging.Logger, "isEnabledFor", lambda self, level: True)
    failRequests(_connection_error)

    with pytest.raises(SystemExit):
        _run("connect_craft", CRAFT_URL, DUMMY_TOKEN)

    assert "connect_craft = True" in commandLog
    assert any("Traceback" in message and "list_folders" in message for message in commandLog)
    _assert_everything_clean(capsys.readouterr(), commandLog)


def test_a_dropbox_error_prints_a_clear_error(system, monkeypatch, capsys):
    class refused_connect:
        def __init__(self, **kwargs):
            pass

        def get(self):
            raise DropboxApiError("dropbox API /x failed (400): bad")

    monkeypatch.setattr(cl_utils, "connect_dropbox", refused_connect)

    with pytest.raises(SystemExit) as excInfo:
        _run("connect_dropbox", "key", "dummy-secret")

    assert excInfo.value.code == 1
    assert "error: dropbox API /x failed (400): bad" in capsys.readouterr().err


def test_a_refused_browser_sign_in_is_cleaned(monkeypatch):
    def visit(url):
        redirectUri = url.split("redirect_uri=")[1]
        threading.Thread(
            target=requests.get, args=(redirectUri,), kwargs={"params": {"error": "denied\x1b[2J\x07"}},
        ).start()

    monkeypatch.setattr("webbrowser.open", visit)

    with pytest.raises(ValueError) as excInfo:
        oauth.loopback_capture_code(lambda uri: f"https://example.com/auth?redirect_uri={uri}")

    assert str(excInfo.value) == "authorisation was refused: denied[2J"


class _RefusingHandler(BaseHTTPRequestHandler):
    """*answer every request with a 404 that repeats its URL, and a header line that cannot be parsed*"""

    def do_GET(self):
        body = f"no such page: {self.path}".encode()
        self.wfile.write(
            b"HTTP/1.1 404 Not Found\r\nContent-Length: %d\r\nnot a header\r\n\r\n%s" % (len(body), body)
        )

    def log_message(self, format, *args):
        return


@pytest.mark.parametrize("keepLoggers", [False, True])
def test_debug_logging_of_a_real_request_does_not_write_the_connection_id(keepLoggers, system):
    # A SEPARATE PROCESS, BECAUSE LOGGING IS SET UP ONLY ONCE PER PROCESS.
    settingsPath = system / ".config" / "aardvark" / "aardvark.yaml"
    settings = settings_writer.read_settings(str(settingsPath))
    logSettings = settings["logging settings"]
    logSettings["root"]["level"] = "DEBUG"
    logSettings["handlers"]["file"]["level"] = "DEBUG"
    if keepLoggers:
        logSettings["disable_existing_loggers"] = False
    settings_writer.write_settings(str(settingsPath), settings)
    pathToLog = pathlib.Path(os.path.expanduser(logSettings["handlers"]["file"]["filename"]))
    pathToLog.unlink(missing_ok=True)

    server = HTTPServer(("127.0.0.1", 0), _RefusingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(
            [
                sys.executable, "-m", "aardvark_jd.cl_utils", "connect_craft",
                f"http://127.0.0.1:{server.server_port}/links/{DUMMY_ID}/api/v1", DUMMY_TOKEN,
            ],
            env={
                **os.environ, "NO_PROXY": "*",
                "PYTHONPATH": str(pathlib.Path(cl_utils.__file__).parents[1]),
            },
            capture_output=True, text=True, timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()

    logged = pathToLog.read_text()
    assert run.returncode == 1
    assert "connect_craft = True" in logged
    assert "CraftApiError" in logged
    for text in (logged, run.stdout, run.stderr):
        assert DUMMY_ID not in text
        assert DUMMY_TOKEN not in text
