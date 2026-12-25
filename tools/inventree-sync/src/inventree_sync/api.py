"""Read-only HTTP transport with typed iterators and complete pagination."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import re
import time
from typing import Protocol, TypeVar
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from requests.auth import HTTPBasicAuth

from . import adapters
from .config import ConfigError, InvenTreeSettings, check_token, read_token
from .transport import SystemTrustAdapter, network_error
from .models import Category, Parameter, ParameterTemplate, Part, PartWithParameters

logger = logging.getLogger(__name__)
T = TypeVar("T", Category, Part, ParameterTemplate, Parameter, PartWithParameters)
_HTTP_FAILURES = {
    429: "Too many requests. Please try again later.",
    500: "Internal server error.",
    502: "Server temporarily unavailable.",
    503: "Server temporarily unavailable.",
    504: "Server temporarily unavailable.",
}
_RETRY_STATUSES = _HTTP_FAILURES.keys()


class RetrievalEvents(Protocol):
    def waiting(self) -> AbstractContextManager[None]: ...
    def authenticated(self) -> None: ...
    def version(self, label: str, value: str) -> None: ...
    def page(self, endpoint: str, number: int, accepted: int, total: int | None) -> None: ...
    def retry(self, endpoint: str, status: int, attempt: int, delay: float) -> None: ...
    def categories(self, path: str, root: int, count: int, scope: int) -> None: ...


class APIError(RuntimeError):
    """Transport, authentication or pagination failed; data is incomplete."""


class AuthenticationError(APIError):
    """The server did not accept the configured authentication."""


class CredentialRejected(AuthenticationError):
    """The response specifically identified a rejected credential."""

    def __init__(self, endpoint: str, status: int, reason: str, *, initial: bool):
        self.status = status
        self.reason = reason
        self.initial = initial
        context = "" if initial else " Retrieval was interrupted after authentication."
        super().__init__(f"GET {endpoint}: HTTP {status}. {reason}{context}")


class AuthorizationError(APIError):
    """The required resource was denied."""


def validate_basic_username(username: str) -> None:
    if not isinstance(username, str) or not username.strip() or ":" in username:
        raise ConfigError("Username must be nonempty and must not contain a colon")
    _validate_basic_text(username)


def _validate_basic_text(value: str) -> None:
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise ConfigError("Basic credentials must not contain control characters")
    try:
        value.encode("latin-1")
    except UnicodeError:
        raise ConfigError("Credentials cannot be encoded by Requests HTTPBasicAuth") from None


def validate_basic(auth: HTTPBasicAuth | None) -> None:
    if not isinstance(auth, HTTPBasicAuth):
        raise ConfigError("Basic Authentication requires HTTPBasicAuth credentials")
    validate_basic_username(auth.username)
    if not isinstance(auth.password, str) or not auth.password.strip():
        raise ConfigError("Password must not be blank")
    _validate_basic_text(auth.password)


def _access_error(response: requests.Response, endpoint: str, method: str, *, initial: bool) -> APIError:
    status = response.status_code
    try:
        payload = response.json()
    except ValueError:
        payload = None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    detail = detail.casefold().rstrip(".") if isinstance(detail, str) else ""
    context = f"GET {endpoint}: HTTP {status}."
    # Compare known server diagnostics. A challenge or a status alone cannot
    # distinguish rejected credentials from an omitted or disabled scheme.
    if detail == "unsupported authentication method":
        return AuthenticationError(f"{context} The server does not accept the selected authentication method.")
    if method == "basic":
        if detail in {"invalid username/password", "invalid username or password"}:
            return CredentialRejected(endpoint, status, "Invalid username or password.", initial=initial)
        if detail == "inve-w20: password authentication not allowed due to mfa":
            return AuthenticationError(
                f"{context} The server does not accept the selected authentication method because it requires MFA."
            )
    elif detail in {"invalid token", "token has been revoked", "token has expired"}:
        reason = {
            "invalid token": "API token was rejected.",
            "token has been revoked": "API token was rejected because it was revoked.",
            "token has expired": "API token was rejected because it expired.",
        }[detail]
        return CredentialRejected(endpoint, status, reason, initial=initial)
    if detail == "multi-factor authentication must be enabled for this account":
        return AuthenticationError(f"{context} Multi-factor authentication must be enabled for this account.")
    if detail == "user inactive or deleted":
        return AuthenticationError(f"{context} The account is inactive or unavailable. Check with the administrator.")
    if status == 403 and detail != "authentication credentials were not provided":
        return AuthorizationError(f"{context} Insufficient permissions to access the required API resource.")
    return AuthenticationError(
        f"{context} Authentication was not accepted. Check the selected method and whether the server received the credentials."
    )


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after:
        try:
            if retry_after.isdigit():
                delay = float(retry_after)
            else:
                target = parsedate_to_datetime(retry_after)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                delay = max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
            if delay > 60:
                raise APIError("Server requests a retry delay above 60 seconds; retry this run later")
            return delay
        except (ValueError, TypeError, OverflowError):
            pass
    return float(2 ** min(attempt, 5))


class InvenTreeClient:
    """Use as a context manager; consume iterators fully before using a dataset.

    Supports the modern wire contract in adapters.py, not every InvenTree release.
    Basic credentials are supplied explicitly. Token mode also supports automation.
    """

    def __init__(
        self, settings: InvenTreeSettings, auth: HTTPBasicAuth | None = None, *,
        token: str | None = None, events: RetrievalEvents | None = None,
    ):
        self.events = events
        self._versions: dict[str, str] = {}
        self.settings = settings
        self._accepted_page = False
        self._authenticated = False
        if settings.auth == "basic":
            if token is not None:
                raise ConfigError("Do not supply a token with Basic authentication")
            validate_basic(auth)
            self._auth = auth
            self._headers = {}
        else:
            if auth is not None:
                raise ConfigError("Do not supply Basic credentials with token authentication")
            self._auth = None
            value = read_token(settings) if token is None else check_token(token)
            self._headers = {"Authorization": f"Token {value}"}
        self._api_root = settings.base_url.rstrip("/") + "/api/"
        self._session = requests.Session()
        # Avoid implicit .netrc authentication, cookies and environment TLS overrides.
        self._session.trust_env = False
        if urlsplit(self._api_root).scheme == "https":
            self._session.mount("https://", SystemTrustAdapter())

    def __enter__(self) -> "InvenTreeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()
        self._auth = None
        self._headers.clear()

    def iter_categories(self) -> Iterator[Category]:
        return self._iterate(adapters.CATEGORIES_ENDPOINT, adapters.category)

    def iter_parts(self) -> Iterator[Part]:
        """Unfiltered diagnostic endpoint; never used by the export workflow."""
        return self._iterate(adapters.PARTS_ENDPOINT, adapters.part)

    def iter_parts_with_parameters(self, category_pk: int) -> Iterator[PartWithParameters]:
        """Read only the requested subtree, with actual parameters and templates."""
        if type(category_pk) is not int or category_pk <= 0:
            raise ValueError("category_pk must be a positive integer PK")
        return self._iterate(
            adapters.PARTS_ENDPOINT,
            adapters.part_with_parameters,
            {"category": str(category_pk), "cascade": "true", "parameters": "true"},
        )

    def iter_parameter_templates(self) -> Iterator[ParameterTemplate]:
        return self._iterate(adapters.TEMPLATES_ENDPOINT, adapters.parameter_template)

    def iter_part_parameters(self) -> Iterator[Parameter]:
        return self._iterate(
            adapters.PARAMETERS_ENDPOINT, adapters.parameter,
            {"model_type": adapters.PART_MODEL_TYPE},
        )

    def _versions_from(self, response: requests.Response) -> None:
        if not self.events:
            return
        for header, label, pattern in (
            ("X-InvenTree-Version", "InvenTree version", r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}"),
            ("X-InvenTree-API", "InvenTree API version", r"[0-9]{1,6}"),
        ):
            value = response.headers.get(header)
            if isinstance(value, str) and re.fullmatch(pattern, value) and self._versions.get(header) != value:
                self._versions[header] = value
                self.events.version(label, value)

    def _get_json(self, url: str, endpoint: str) -> object:
        for attempt in range(self.settings.retries + 1):
            waiting = getattr(self.events, "waiting", nullcontext)
            try:
                with waiting():
                    response = self._session.get(
                        url,
                        headers=dict(self._headers),
                        auth=self._auth,
                        timeout=(self.settings.connect_timeout, self.settings.read_timeout),
                        verify=True,
                        allow_redirects=False,
                    )
            except (requests.RequestException, OSError) as exc:
                raise APIError(network_error(exc)) from None
            try:
                status = response.status_code
                if status in (401, 403):
                    raise _access_error(response, endpoint, self.settings.auth, initial=not self._accepted_page)
                if status in _RETRY_STATUSES and attempt < self.settings.retries:
                    delay = _retry_delay(response.headers.get("Retry-After"), attempt)
                elif status != 200:
                    # Never display response bodies, redirect locations or request headers.
                    reason = _HTTP_FAILURES.get(status, "Unexpected HTTP response.")
                    raise APIError(f"GET {endpoint}: HTTP {status}. {reason} No complete dataset available.")
                else:
                    self._versions_from(response)
                    try:
                        payload = response.json()
                    except ValueError:
                        # An accepted JSON response belongs to retrieval even
                        # when its payload cannot be decoded.
                        media = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                        if media == "application/json" or media.endswith("+json"):
                            self._notify_authenticated()
                        raise APIError(f"GET {endpoint}: malformed JSON") from None
                    self._notify_authenticated()
                    return payload
            finally:
                response.close()
                self._session.cookies.clear()
            if self.events:
                self.events.retry(endpoint, status, attempt + 1, delay)
            else:
                logger.warning("GET %s: HTTP %d; retry %d", endpoint, status, attempt + 1)
            time.sleep(delay)
        raise AssertionError("Retry loop exhausted unexpectedly")

    def _notify_authenticated(self) -> None:
        if not self._authenticated:
            self._authenticated = True
            notify = getattr(self.events, "authenticated", None)
            if notify:
                notify()

    def _page_url(
        self, value: str, current: str, endpoint: str, filters: dict[str, str]
    ) -> str:
        """Restrict pagination to this exact collection inside the configured API."""
        try:
            if any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value:
                raise ValueError
            raw_path = urlsplit(value).path
            if "%" in raw_path or any(p in {".", ".."} for p in raw_path.split("/")):
                raise ValueError
            resolved = urlsplit(urljoin(current, value))
            expected = urlsplit(self._api_root + endpoint)
            origin = lambda u: (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80))
            if (
                origin(resolved) != origin(expected)
                or resolved.username is not None or resolved.password is not None
                or resolved.fragment or "#" in value
                or resolved.path != expected.path
            ):
                raise ValueError
            query = parse_qsl(resolved.query, keep_blank_values=True)
            for key, val in filters.items():
                if [v for k, v in query if k == key] != [val]:
                    raise ValueError
            # Canonical query ordering catches repeated URLs with reordered parameters.
            return urlunsplit((expected.scheme, expected.netloc, expected.path,
                               urlencode(sorted(query)), ""))
        except ValueError:
            raise APIError(f"GET {endpoint}: unsafe or invalid pagination URL") from None

    def _iterate(
        self, endpoint: str, convert: Callable[[object], T],
        filters: dict[str, str] | None = None,
    ) -> Iterator[T]:
        filters = filters or {}
        initial = self._api_root + endpoint
        if filters:
            initial += "?" + urlencode(filters)
        url: str | None = self._page_url(initial, initial, endpoint, filters)
        visited: set[str] = set()
        seen_pks: set[int] = set()
        total: int | None = None
        paginated: bool | None = None
        while url is not None:
            if url in visited:
                raise APIError(f"GET {endpoint}: repeated/cyclic pagination")
            visited.add(url)
            payload = self._get_json(url, endpoint)
            is_page = isinstance(payload, dict)
            if paginated is not None and paginated != is_page:
                raise APIError(f"GET {endpoint}: pagination response shape changed")
            paginated = is_page
            next_value = None
            if isinstance(payload, list):
                records = payload
            elif isinstance(payload, dict) and "results" in payload and "next" in payload:
                records = payload["results"]
                next_value = payload["next"]
                if not isinstance(records, list) or (
                    next_value is not None and (not isinstance(next_value, str) or not next_value)
                ):
                    raise APIError(f"GET {endpoint}: malformed pagination fields")
                if "count" in payload:
                    count = payload["count"]
                    if type(count) is not int or count < 0 or (total is not None and count != total):
                        raise APIError(f"GET {endpoint}: invalid/changing pagination count")
                    total = count
            else:
                raise APIError(f"GET {endpoint}: unsupported list response structure")
            if not records and next_value is not None:
                raise APIError(f"GET {endpoint}: empty page with a continuation")
            next_url = self._page_url(next_value, url, endpoint, filters) if next_value else None
            for record in records:
                item = convert(record)
                if item.pk in seen_pks:
                    raise APIError(f"GET {endpoint}: repeated object pk={item.pk}")
                seen_pks.add(item.pk)
                yield item
            if total is not None and (len(seen_pks) > total or (next_url is None and len(seen_pks) != total)):
                raise APIError(f"GET {endpoint}: incomplete/inconsistent pagination count")
            if next_url in visited:
                raise APIError(f"GET {endpoint}: repeated/cyclic pagination")
            self._accepted_page = True
            if self.events:
                self.events.page(endpoint, len(visited), len(seen_pks), total)
            url = next_url

