#!/usr/bin/env python
# encoding: utf-8
"""
*Shared retry, backoff and timeout policy for the mirror HTTP clients*

`craft_client`, `gdrive_client`, `todoist_client` and `dropbox_client` are
each hand-rolled on `requests` with a near-identical `_request`, and none
of them set a timeout or retry anything. That is a data-drift risk once a
mutating command hands sync to a detached process (see
`docs/adr/0001-...`): a hung connection would hold the sync lock forever,
and a single rate-limited call would abandon a mirror that one retry would
have saved.

`request_with_retry` is the one place all four clients route through. It:

- sets a `(connect, read)` timeout on every request, so a background sync
  always eventually ends;
- retries `429`, `5xx`, connection errors and timeouts, and - narrowly -
  a `403` whose body reason is one of Google Drive's rate-limit reasons
  (`userRateLimitExceeded` / `rateLimitExceeded`), because Drive signals
  throttling with a `403`, not a `429`. A plain `403` is *your credentials
  do not permit this* and is never retried;
- backs off with truncated exponential backoff plus jitter, honouring
  `Retry-After` when present (the sleep itself is clamped to the
  per-request ceiling, but the *budget* is charged the server's full
  requested wait, so an outsized `Retry-After` abandons the run cleanly
  rather than retrying toward a deadline it will miss);
- charges every backoff against a per-run `RunBudget`, so a pathological
  run abandons after a bounded total rather than backing off for the sum
  of every request's worst case.

It is also where error text is made safe to log, store and print. The Craft
API URL contains the connection ID, which is half of a secret, and a service
can repeat a credential or send control characters in a response. So no
message quotes a URL or a `requests` error: `send_cleanly` raises an error
that names the request by its label, and `describe_failure` cleans a quoted
response body.

A `RunBudget` covers **one invocation**, not one mirror.
`background_sync.run_mirrors` builds a single budget and threads it
through all three engines, so a command's total backoff is bounded at
`RUN_BACKOFF_BUDGET_SECONDS` however many mirrors it runs. That is what
`background_sync.STALE_LOCK_CUTOFF_SECONDS` is derived from: per-mirror
budgets would put a legitimate run's worst case at three times the
cutoff's own basis, and a healthy-but-throttled sync could then have its
lock stolen mid-flight.

The trade-off is deliberate and it does bite: a mirror that stalls early
spends allowance the later mirrors might have wanted. Bounding the run
wins because the lock, not the mirror, is what a wrong number breaks -
and a mirror starved of retries still records a drift marker and is
repaired by the next whole-tree run.

Author
: David Young
"""

import json
import logging
import random
import re
import time
from urllib.parse import quote, quote_plus, unquote, urlsplit

import requests

from aardvark_jd import folders

log = logging.getLogger(__name__)

# A REQUEST WITH NO TIMEOUT BLOCKS FOREVER. THE READ CEILING IS WHAT
# GUARANTEES A BACKGROUND SYNC EVENTUALLY ENDS, WHICH IS WHAT MAKES
# TICKET 12'S LOCK SAFE AT ALL.
CONNECT_TIMEOUT_SECONDS = 5
READ_TIMEOUT_SECONDS = 30
HTTP_TIMEOUT = (CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS)

_MAX_ATTEMPTS = 5
_BASE_BACKOFF_SECONDS = 1
_MAX_BACKOFF_SECONDS = 32

# CUMULATIVE BACKOFF ONE MIRROR SYNC WILL TOLERATE BEFORE IT ABANDONS AND
# RECORDS DRIFT (SEE THE MODULE DOCSTRING FOR THE PER-INVOCATION CEILING).
# ~30-45 REQUESTS AT ~63 s WORST CASE EACH WOULD OTHERWISE BACK OFF FOR
# FORTY MINUTES.
RUN_BACKOFF_BUDGET_SECONDS = 300

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_RATE_LIMIT_403_REASONS = frozenset({"userratelimitexceeded", "ratelimitexceeded"})

# GOOGLE'S 403 REASONS FOR A REFUSAL THAT IS ABOUT ONE FILE. DO NOT CONFUSE
# `insufficientFilePermissions` WITH `insufficientPermissions`, WHICH MEANS THE
# WHOLE CONNECTION LACKS A PERMISSION.
_ITEM_403_REASONS = frozenset({"insufficientfilepermissions", "forbidden", "appnotauthorizedtofile"})

# THE `status` GOOGLE GIVES EVERY KIND OF 403, SO IT SAYS NOTHING ABOUT WHICH.
_UNINFORMATIVE_REASONS = frozenset({"", "permission_denied"})

# STATUSES THAT SAY "THIS ITEM", NOT "THIS ACCOUNT" OR "THIS SERVICE".
_ITEM_ERROR_STATUS = frozenset({400, 404})

# THE MOST OF AN ERROR MESSAGE A WARNING OR A DRIFT MARKER KEEPS. THE METHOD,
# PATH AND STATUS COME FIRST, SO WHAT IS CUT IS THE TAIL OF THE RESPONSE BODY.
_ERROR_TEXT_LIMIT = 300

# WHAT REPLACES A SECRET. `background_sync.classify_failure` READS MESSAGES, SO
# THIS MUST NOT HOLD A WORD IT LOOKS FOR, SUCH AS "token" OR "connection".
_REDACTED = "[redacted]"

# A SHORTER SECRET IS NOT LOOKED FOR. IT WOULD MATCH INSIDE ORDINARY WORDS,
# AND SO GARBLE THE MESSAGE AND CHANGE ITS REASON CLASS.
_MIN_SECRET_LENGTH = 6

# WHAT `folders.printable_line` LEAVES OF WHITESPACE AND INVISIBLE CHARACTERS,
# WHICH CAN STILL SPLIT A SECRET IN CLEANED TEXT. COMBINING MARKS ARE NOT COVERED.
_SPLITTERS = " \u200c\u200d"

# THE RESPONSE HEADERS THAT EXPLAIN A RATE LIMIT, E.G. `Retry-After`,
# `RateLimit-Reset` AND `X-RateLimit-Remaining`.
_RATE_LIMIT_HEADER = re.compile(r"retry-after|rate-?limit", re.IGNORECASE)

# INDIRECTION SO TESTS CAN RUN THE RETRY LOOP DETERMINISTICALLY.
_sleep = time.sleep
_jitter = random.random


class BackoffBudgetExhausted(Exception):
    """*raised when a run's cumulative backoff sleep would exceed its `RunBudget`*"""
    pass


class RunBudget(object):
    """
    *the cumulative backoff-sleep allowance for one mirror sync*

    Mutable by design - it is an accumulator threaded through a single
    run's HTTP clients and charged as backoff sleeps happen. Kept local to
    one `*_sync.get()` call; not shared between mirrors.

    **Key Arguments:**

    - ``totalSeconds`` -- the sleep allowance. Default `RUN_BACKOFF_BUDGET_SECONDS`.
    """

    def __init__(self, totalSeconds=RUN_BACKOFF_BUDGET_SECONDS):
        self.totalSeconds = totalSeconds
        self.spentSeconds = 0.0

    @property
    def remainingSeconds(self):
        """*seconds of backoff sleep still available*"""
        return max(0.0, self.totalSeconds - self.spentSeconds)

    def charge(self, seconds):
        """
        *record a backoff sleep, or raise if it would overrun the budget*

        **Key Arguments:**

        - ``seconds`` -- the sleep about to happen
        """
        if seconds > self.remainingSeconds:
            raise BackoffBudgetExhausted(
                f"backoff budget of {self.totalSeconds:.0f}s exhausted "
                f"({self.spentSeconds:.0f}s already spent, {seconds:.0f}s more requested)"
            )
        self.spentSeconds += seconds


def _reason_strings(response):
    """*every lowercased `reason`/`status` string in a Google-style error body, or an empty set*"""
    try:
        body = response.json()
    except (ValueError, AttributeError):
        return set()
    if not isinstance(body, dict):
        return set()
    error = body.get("error")
    if not isinstance(error, dict):
        return set()
    reasons = {
        (item.get("reason") or "").lower()
        for item in (error.get("errors") or [])
        if isinstance(item, dict)
    }
    reasons.add((error.get("status") or "").lower())
    return reasons


def _is_retryable_response(response):
    """*should this non-2xx response be retried?*"""
    if response.status_code in _RETRYABLE_STATUS:
        return True
    # A 403 IS RETRYABLE ONLY WHEN ITS BODY SAYS RATE LIMIT - OTHERWISE IT
    # MEANS THE CREDENTIALS ARE NOT PERMITTED AND RETRYING HIDES THE FAILURE.
    if response.status_code == 403:
        return bool(_reason_strings(response) & _RATE_LIMIT_403_REASONS)
    return False


def _is_rate_limited(response):
    """*is this a throttle signal whose headers are worth logging?*"""
    return response.status_code == 429 or (
        response.status_code == 403
        and bool(_reason_strings(response) & _RATE_LIMIT_403_REASONS)
    )


def is_item_403(response):
    """
    *is this a `403` that Google says is about one file?*

    Every reason given has to be a known one. A limit, a missing
    permission, an unknown reason and no readable reason at all each count
    as a problem with the whole account.
    """
    reasons = _reason_strings(response) - _UNINFORMATIVE_REASONS
    return response.status_code == 403 and bool(reasons) and reasons <= _ITEM_403_REASONS


def is_item_error(error):
    """
    *did the API refuse one item, rather than fail for the whole account?*

    Only such an error may become a warning about that item. An expired
    token, a rate limit or an outage has to end the mirror's run, so that
    `background_sync.classify_failure` can record what it was.

    **Key Arguments:**

    - ``error`` -- a client's API error, carrying the response's `statusCode`

    **Return:**

    - ``isItemError`` -- `True` for a `400` or a `404`
    """
    return error.statusCode in _ITEM_ERROR_STATUS


def shorten(error):
    """*an error's message on one line, cut to a length that is fit to store and print*"""
    text = " ".join(str(error).split())
    return text if len(text) <= _ERROR_TEXT_LIMIT else text[:_ERROR_TEXT_LIMIT] + "..."


def _secret_forms(secrets):
    """
    *every form in which cleaned text could repeat a secret: plain, URL-encoded, form-encoded or JSON-escaped*

    **Key Arguments:**

    - ``secrets`` -- the secrets, of any type. `None` is ignored.

    **Return:**

    - ``forms`` -- the forms that are long enough to look for, longest first and without `_SPLITTERS`
    """
    given = {str(secret) for secret in secrets if secret is not None}
    plain = given | {unquote(secret) for secret in given}
    encoded = plain | {
        form for secret in plain for form in (
            quote(secret, errors="replace"),
            quote(secret, safe="", errors="replace"),
            quote_plus(secret, errors="replace"),
        )
    }
    escaped = {json.dumps(form, ensure_ascii=asciiOnly)[1:-1] for form in encoded for asciiOnly in (True, False)}
    slashed = {form.replace("/", "\\/") for form in escaped}
    forms = {
        re.sub(f"[{_SPLITTERS}]", "", folders.printable_line(form))
        for form in encoded | escaped | slashed
    }
    return sorted((form for form in forms if len(form) >= _MIN_SECRET_LENGTH), key=len, reverse=True)


def _redact(text, secrets):
    """*replace each stretch of text that one or more secrets cover, including secrets that overlap*"""
    forms = _secret_forms(secrets)
    if not forms:
        return text
    pattern = "|".join(f"[{_SPLITTERS}]*".join(map(re.escape, form)) for form in forms)
    pieces = []
    end = 0
    # THE LOOKAHEAD FINDS A MATCH AT EVERY POSITION, EVEN INSIDE ANOTHER MATCH.
    for match in re.finditer(f"(?=({pattern}))", text, flags=re.IGNORECASE):
        start, stop = match.span(1)
        if start >= end:
            pieces += [text[end:start], _REDACTED]
        end = max(end, stop)
    return "".join([*pieces, text[end:]])


def clean_text(text, secrets=()):
    """
    *text from a remote service on one line, without control characters or any of the given secrets*

    **Key Arguments:**

    - ``text`` -- the untrusted text
    - ``secrets`` -- values to remove, in any letter case and in the forms that `_secret_forms` lists. One that is empty or shorter than `_MIN_SECRET_LENGTH` is ignored.

    **Return:**

    - ``cleaned`` -- the text, with each secret replaced by a fixed placeholder
    """
    return _redact(folders.printable_line(str(text)), secrets)


def describe_failure(label, response, secrets=()):
    """
    *the message for an unsuccessful response, with the quoted body cleaned*

    **Key Arguments:**

    - ``label`` -- the service and request, e.g. `"craft API GET /folders"`
    - ``response`` -- the unsuccessful `requests.Response`
    - ``secrets`` -- strings that must not appear in the message, see `clean_text`

    **Return:**

    - ``message`` -- one line giving the label, the status and the response body
    """
    return f"{clean_text(label, secrets)} failed ({response.status_code}): {clean_text(response.text, secrets)}"


def _failure_kind(error):
    """*what went wrong with a request that got no response, without quoting the error itself*"""
    if isinstance(error, requests.Timeout):
        kind = "timed out"
    elif isinstance(error, (requests.ConnectionError, requests.exceptions.ChunkedEncodingError)):
        kind = "connection error"
    else:
        kind = "the request could not be completed"
    return f"{kind} ({type(error).__name__})"


def send_cleanly(label, send):
    """
    *make one HTTP call, replacing any `requests` error with one that does not quote the URL*

    The text of a `requests` error holds the URL path, and can hold a
    header value. The replacement has the same type, so callers can still
    tell a timeout from a refused connection. It is raised outside the
    `except` block, so the original is not chained to it and cannot appear
    in a traceback. A header that cannot be encoded, for example because a
    token holds a curly quote, is replaced by a plain `RequestException`.

    **Key Arguments:**

    - ``label`` -- the service and request, e.g. `"craft API GET /folders"`
    - ``send`` -- a callable that makes the call and returns its response

    **Return:**

    - ``response`` -- the `requests.Response`

    **Usage:**

    ```python
    response = send_cleanly("dropbox token refresh", lambda: session.post(url, data=data))
    ```
    """
    try:
        return send()
    except requests.RequestException as error:
        errorType, kind = type(error), _failure_kind(error)
    except UnicodeEncodeError as error:
        errorType, kind = requests.RequestException, _failure_kind(error)
    raise errorType(f"{clean_text(label)} failed: {kind}")


def _rate_limit_headers(response, secrets):
    """*the response headers that explain a rate limit, cleaned*"""
    headers = getattr(response, "headers", None) or {}
    return {
        name: clean_text(value, secrets)
        for name, value in headers.items() if _RATE_LIMIT_HEADER.search(name)
    }


def _retry_after_seconds(response):
    """*the `Retry-After` header as whole seconds, or `None` if absent or a date form*"""
    raw = (getattr(response, "headers", None) or {}).get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        # HTTP-DATE FORM - NONE OF THE THREE APIS USE IT; FALL BACK TO BACKOFF.
        return None


def _backoff_delay(attempt, retryAfterSeconds):
    """
    *how long to wait before the next attempt, and how much to charge the budget*

    Truncated exponential backoff with jitter - Google's prescribed
    algorithm - unless the server sent a `Retry-After`. `Retry-After`
    wins, but the *sleep* is clamped to the per-request ceiling while the
    *budget charge* is the server's full requested wait: an outsized
    `Retry-After` then trips `BackoffBudgetExhausted` and abandons the run
    cleanly rather than sleeping 32 s at a time toward a deadline it will
    miss.

    **Key Arguments:**

    - ``attempt`` -- the 1-based number of the attempt that just failed
    - ``retryAfterSeconds`` -- a server-sent wait, or `None`

    **Return:**

    - ``sleepSeconds``, ``budgetSeconds`` -- the actual sleep, and the amount to charge the run budget
    """
    if retryAfterSeconds is not None:
        return min(retryAfterSeconds, _MAX_BACKOFF_SECONDS), retryAfterSeconds
    delay = min(_MAX_BACKOFF_SECONDS, (2 ** attempt) * _BASE_BACKOFF_SECONDS + _jitter())
    return delay, delay


def request_with_retry(session, method, url, *, budget, announce=None, label=None, secrets=(), **kwargs):
    """
    *issue `session.request`, retrying transient failures within a per-run backoff budget*

    Returns the `requests.Response` for the caller to handle exactly as
    before - including a non-2xx response once retries are exhausted, so
    each client still raises its own `<Service>ApiError`. Connection
    errors and timeouts are raised after the last attempt, by `send_cleanly`.

    **Key Arguments:**

    - ``session`` -- the client's `requests.Session`
    - ``method`` -- the HTTP method
    - ``url`` -- the absolute URL
    - ``budget`` -- the run's `RunBudget`; a backoff that would overrun it raises `BackoffBudgetExhausted`
    - ``announce`` -- optional callable given a one-line message before each backoff sleep (foreground prints it, background logs it). Default `None`.
    - ``label`` -- the service and relative path that messages name the request by, e.g. `"craft API GET /folders"`. Default `None`, meaning the method and host.
    - ``secrets`` -- strings that must not appear in a message, see `clean_text`. Default none.
    - ``kwargs`` -- passed to `session.request`; a `timeout` is added if the caller did not set one

    **Return:**

    - ``response`` -- the `requests.Response` from the first success, or the last attempt
    """
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    label = clean_text(label or f"{method} {urlsplit(url).hostname}", secrets)
    attempt = 0
    while True:
        attempt += 1
        try:
            response = send_cleanly(label, lambda: session.request(method, url, **kwargs))
        except (requests.ConnectionError, requests.Timeout):
            if attempt >= _MAX_ATTEMPTS:
                raise
            sleepSeconds, budgetSeconds = _backoff_delay(attempt, None)
            reason = f"{label} - connection error"
        else:
            if response.ok or not _is_retryable_response(response):
                return response
            if _is_rate_limited(response):
                log.warning(
                    "rate limited: %s (%s) - rate-limit headers: %s",
                    label, response.status_code, _rate_limit_headers(response, secrets),
                )
            if attempt >= _MAX_ATTEMPTS:
                return response
            sleepSeconds, budgetSeconds = _backoff_delay(attempt, _retry_after_seconds(response))
            reason = f"{label} - HTTP {response.status_code}"

        budget.charge(budgetSeconds)
        message = f"{reason}; retrying in {sleepSeconds:.0f}s (attempt {attempt}/{_MAX_ATTEMPTS})"
        if announce:
            announce(message)
        else:
            log.warning(message)
        _sleep(sleepSeconds)
