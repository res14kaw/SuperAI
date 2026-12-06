"""A dedicated browser with bounded navigation and approved native forms."""

import asyncio
import ipaddress
import re
import socket
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from html import escape
from pathlib import Path
from threading import Event
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import BrowserContext, Error, Page, Route, sync_playwright

from privacy import DEFAULT_REDACTOR
from tools import ExecutionCancellation, WorkspaceError
from web_tools import _public_url, _read_body, _resolve_public

_PAGE_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_TEXT = 9_000
_MAX_ITEMS = 30
_MAX_FIELDS = 16
_FIELD_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\[\]-]{0,79}\Z")
_VERIFICATION_FIELD = re.compile(r"(?:_?csrf(?:[_-]?token)?|csrfmiddlewaretoken|__RequestVerificationToken|authenticity_token|nonce|form_key)",
                                 re.IGNORECASE)
_CAPTURE_NAME = re.compile(r"[A-Za-z0-9_-]{1,60}\.png\Z")
_READ_ONLY = frozenset({"inspect", "console", "extract", "screenshot"})
_FORMS = frozenset({"fill_form", "submit_form"})
_EXTRACT = frozenset({"headings", "links", "tables", "forms"})
_TEXT_CONTROLS = frozenset({"text", "search", "email", "number", "tel", "url", "textarea"})
_POLICY = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
           "form-action 'self'; sandbox allow-forms allow-same-origin")
_FORM_STATE = """form => {
    const native = key => Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, key).get.call(form);
    return {
        action: native('action'), method: native('method').toUpperCase(), type: native('enctype'), target: native('target'),
        controls: Array.from(native('elements')).filter(item => item.name && !item.matches(':disabled') &&
            !['submit', 'reset', 'button', 'image'].includes(item.type)).slice(0, 17).map(item => ({
            name: item.name, kind: item.type, value: item.value, readOnly: Boolean(item.readOnly),
            defaultEmpty: item.defaultValue === '',
            inside: form.contains(item), tag: item.tagName
        }))
    };
}"""


class BrowserError(ValueError):
    """A browser operation failed with a message safe to display locally."""


class CaptureWorkspace(Protocol):
    def write_capture(self, data: bytes, /, *, filename: str) -> str: ...


@dataclass(frozen=True, slots=True)
class PreparedBrowserAction:
    operation: str
    preview: dict[str, Any]
    target: str
    impact: str
    requires_approval: bool
    _token: str


@dataclass(frozen=True, slots=True)
class _Binding:
    action: PreparedBrowserAction
    expires: float
    revision: int
    argument: str = ""
    form: int = 0
    fields: tuple[tuple[str, str], ...] = ()
    form_state: dict[str, Any] | None = None
    payload: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _Document:
    url: str
    status: int
    body: str
    redirect: str = ""


@dataclass(frozen=True, slots=True)
class _Submission:
    method: str
    url: str
    fields: tuple[tuple[str, str], ...]
    cancellation: Event


def _origin(url: httpx.URL):
    return url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80)


def _native_value(value: str) -> str:
    return re.sub(r"\r\n|\r|\n", "\r\n", value)


def _public_display(url: str) -> str:
    parsed = httpx.URL(url)
    return str(parsed.copy_with(query=None, fragment=None))


class BrowserAgent:
    """Serialize access to a single offline renderer on a dedicated Playwright thread."""

    def __init__(self, profile_dir: Path, workspace: CaptureWorkspace, *, headless=False, fixture_origin=None):
        self.profile_dir = Path(profile_dir)
        self.workspace = workspace
        self.headless = headless
        self._fixture = httpx.URL(fixture_origin) if fixture_origin else None
        if self._fixture is not None and (self._fixture.scheme != "http" or self._fixture.host != "127.0.0.1"
                or self._fixture.port is None or self._fixture.userinfo or self._fixture.query or self._fixture.path != "/"):
            raise ValueError("The browser fixture origin must be an explicit IPv4 loopback origin.")
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="superai-browser")
        self._closed = False
        self._driver = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._blocked_proxy: socket.socket | None = None
        self._current = ""
        self._revision = 0
        self._pending: dict[str, _Binding] = {}
        self._console: deque[dict[str, str]] = deque(maxlen=_MAX_ITEMS)
        self._rendering: _Document | None = None
        self._submit: _Submission | None = None
        self._submitted: _Document | None = None
        self._route_error: BrowserError | None = None
        self._filled: deque[str] = deque(maxlen=2 * _MAX_FIELDS)
        self._session_origin: tuple[str, str, int] | None = None
        self._cookies = httpx.Cookies()
        self._session_secrets: deque[str] = deque(maxlen=64)

    async def prepare(self, operation: str, arguments: dict[str, Any]) -> PreparedBrowserAction:
        if self._closed:
            raise BrowserError("The dedicated browser is closed.")
        future = self._worker.submit(self._prepare, operation, arguments)
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            if not future.cancel():
                future.add_done_callback(self._discard_cancelled_preparation)
            raise
        except Error:
            raise BrowserError("Could not read the selected form in the dedicated browser.") from None

    def _discard_cancelled_preparation(self, completed: Future[PreparedBrowserAction]):
        if not self._closed and not completed.cancelled() and completed.exception() is None:
            with suppress(RuntimeError):
                self._worker.submit(self._discard, completed.result())

    async def execute(self, action: PreparedBrowserAction, *, approved: bool = False,
                      cancellation: ExecutionCancellation | None = None) -> dict[str, Any]:
        if self._closed:
            raise BrowserError("The dedicated browser is closed.")
        stopped = Event()
        with cancellation.stop_with(stopped.set) if cancellation is not None else nullcontext():
            future = self._worker.submit(self._execute, action, approved, stopped)
            try:
                return await asyncio.wrap_future(future)
            except asyncio.CancelledError:
                stopped.set()
                future.cancel()
                raise

    async def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            await asyncio.get_running_loop().run_in_executor(self._worker, self._close_browser)
        finally:
            self._worker.shutdown(wait=False, cancel_futures=True)

    async def discard(self, action: PreparedBrowserAction):
        if not self._closed:
            await asyncio.get_running_loop().run_in_executor(self._worker, self._discard, action)

    def _discard(self, action: PreparedBrowserAction):
        binding = self._pending.get(action._token)
        if binding is not None and binding.action is action:
            del self._pending[action._token]

    def _close_browser(self):
        try:
            if self._context is not None:
                self._context.close()
        finally:
            try:
                if self._driver is not None:
                    self._driver.stop()
            finally:
                if self._blocked_proxy is not None:
                    self._blocked_proxy.close()
                    self._blocked_proxy = None
                self._context = self._page = self._driver = None
                self._current = ""
                self._pending.clear()
                self._filled.clear()
                self._switch_origin(None)

    def _open(self) -> Page:
        if self._page is not None and not self._page.is_closed():
            return self._page
        try:
            self._close_browser()
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._driver = sync_playwright().start()
            chromium = self._driver.chromium
            channel = None if Path(chromium.executable_path).is_file() else "chrome"
            # Reserve a loopback port without listening, so startup cannot find a proxy there.
            proxy = self._blocked_proxy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                proxy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            proxy.bind(("127.0.0.1", 0))
            context = chromium.launch_persistent_context(
                self.profile_dir, channel=channel, headless=self.headless, chromium_sandbox=True,
                offline=True, java_script_enabled=False, service_workers="block", accept_downloads=False,
                viewport={"width": 1280, "height": 900},
                args=["--host-resolver-rules=MAP * ~NOTFOUND", f"--proxy-server=http://127.0.0.1:{proxy.getsockname()[1]}",
                      "--proxy-bypass-list=<-loopback>", "--disable-quic", "--disable-background-networking"],
            )
            self._context = context
            context.set_default_timeout(2500)
            context.set_default_navigation_timeout(12_000)
            context.route("**/*", self._serve)
            context.route_web_socket("**/*", lambda websocket: websocket.close())
            page = context.pages[0] if context.pages else context.new_page()
            for other in context.pages[1:]:
                other.close()
            self._page = page
            page.on("console", self._log_console)
            return page
        except (Error, OSError):
            self._close_browser()
            raise BrowserError("Could not open the dedicated browser. Install Chromium for Playwright or Google Chrome.") from None

    def _log_console(self, entry):
        self._console.append({"type": entry.type[:24], "text": entry.text[:700]})

    def _managed_page(self) -> Page:
        page = self._page
        if page is None or page.is_closed() or not self._current or page.url != self._current:
            raise BrowserError("Navigate the dedicated tab to a public webpage first.")
        return page

    def _destination(self, value: str):
        try:
            if self._fixture is not None:
                parsed = httpx.URL(value).copy_with(fragment=None)
                if (_origin(parsed) == _origin(self._fixture) and not parsed.userinfo and len(value) <= 2048
                        and not re.search(r"[\x00-\x20\x7f\\]", value)):
                    return parsed.copy_with(raw_path=parsed.raw_path), "127.0.0.1", self._fixture.port or 80
            url, host, port = _public_url(value)
            return url.copy_with(raw_path=url.raw_path), host, port
        except (ValueError, httpx.InvalidURL):
            raise BrowserError("Use a public HTTP or HTTPS URL without embedded credentials.") from None

    def _switch_origin(self, origin: tuple[str, str, int] | None):
        if origin != self._session_origin:
            self._session_origin = origin
            self._cookies.clear()
            self._session_secrets.clear()
            self._filled.clear()

    def _accept_session_cookies(self, request: httpx.Request, response: httpx.Response):
        if _origin(request.url) != self._session_origin:
            return
        cookies = [value for value in response.headers.get_list("set-cookie")[:16] if len(value) <= 2048]
        if cookies:
            self._cookies.extract_cookies(httpx.Response(response.status_code, request=request,
                                                         headers=[("Set-Cookie", value) for value in cookies]))
            current = [str(cookie.value) for cookie in self._cookies.jar if cookie.value]
            if len(current) > 32 or sum(map(len, current)) > 8192:
                self._cookies.clear()
                return
            for value in current:
                if value not in self._session_secrets:
                    self._session_secrets.append(value)

    def _fetch(self, method: str, value: str, fields: tuple[tuple[str, str], ...], cancellation: Event, *,
               submission=False) -> _Document:
        url, host, port = self._destination(value)
        fixture = self._fixture is not None and _origin(url) == _origin(self._fixture)
        if cancellation.is_set():
            raise BrowserError("Browser action stopped.")
        try:
            addresses = [ipaddress.ip_address("127.0.0.1")] if fixture else _resolve_public(host, port)
        except ValueError as exc:
            raise BrowserError(str(exc)) from None
        headers = {"Host": url.netloc.decode("ascii"), "Accept": "text/html, application/xhtml+xml, text/plain",
                   "Accept-Encoding": "identity", "User-Agent": "SuperAI/1.0 (dedicated browser)"}
        original_request = httpx.Request(method, url)
        session_request = _origin(url) == self._session_origin and (url.scheme == "https" or fixture)
        if session_request:
            self._cookies.set_cookie_header(original_request)
            if cookie := original_request.headers.get("cookie"):
                headers["Cookie"] = cookie
        body = None
        if method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Origin"] = str(url.copy_with(path="/", query=None)).rstrip("/")
            body = urlencode(fields).encode("ascii")
        deadline = time.monotonic() + 8
        for address in addresses[:1] if submission else addresses[:3]:
            if cancellation.is_set():
                raise BrowserError("Browser action stopped.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with (
                    httpx.Client(trust_env=False, timeout=httpx.Timeout(min(remaining, 5), connect=min(remaining, 3)),
                                 follow_redirects=False, http2=False) as client,
                    client.stream(method, url.copy_with(host=str(address)), headers=headers, content=body,
                                  extensions={"sni_hostname": host}) as response,
                ):
                    status = response.status_code
                    if session_request:
                        self._accept_session_cookies(original_request, response)
                    if status in _REDIRECTS:
                        return _Document(str(url), status, "", response.headers.get("location", "")[:2048])
                    if not response.is_success or status == 204:
                        return _Document(str(url), status, f"<p>HTTP {status}</p>")
                    try:
                        raw, content_type, encoding = _read_body(response, deadline, _PAGE_TYPES)
                    except ValueError:
                        if not submission:
                            raise
                        return _Document(str(url), status, f"<p>Form sent. HTTP {status} response could not be displayed.</p>")
                    try:
                        content = raw.decode(encoding or "utf-8", "replace")
                    except LookupError:
                        content = raw.decode("utf-8", "replace")
                    if content_type == "text/plain":
                        content = f"<pre>{escape(content)}</pre>"
                    return _Document(str(url), status, content)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                continue
            except httpx.HTTPError:
                if submission:
                    raise BrowserError("Could not confirm the site's response. The form may have been received.") from None
                raise BrowserError("The public site did not complete the request.") from None
            except ValueError as exc:
                raise BrowserError(str(exc)) from None
        raise BrowserError("The public site could not be reached securely.")

    def _navigate(self, value: str, cancellation: Event) -> _Document:
        page = self._open()
        self._console.clear()
        self._revision += 1
        self._current = ""
        self._switch_origin(_origin(httpx.URL(value)))
        for _ in range(4):
            document = self._fetch("GET", value, (), cancellation)
            if document.status not in _REDIRECTS:
                break
            if not document.redirect:
                raise BrowserError("The public site returned a redirect without a destination.")
            previous = httpx.URL(value)
            redirected, _, _ = self._destination(str(previous.join(document.redirect)))
            if _origin(previous) != _origin(redirected):
                raise BrowserError("The public site redirected to another origin. Navigate there explicitly if appropriate.")
            value = str(redirected)
        else:
            raise BrowserError("The public site redirected too many times.")
        self._rendering = document
        try:
            page.goto(document.url, wait_until="domcontentloaded")
            if page.url != document.url:
                raise BrowserError("The page attempted an unexpected navigation.")
            self._current = document.url
        finally:
            self._rendering = None
        return document

    @staticmethod
    def _fulfill(route: Route, document: _Document):
        body = document.body if document.status not in _REDIRECTS else f"<p>Form submitted. HTTP {document.status} redirect withheld.</p>"
        route.fulfill(status=200, body=body, headers={"Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": _POLICY, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-DNS-Prefetch-Control": "off", "X-Content-Type-Options": "nosniff"})

    def _serve(self, route: Route):
        request = route.request
        if (self._page is None or not request.is_navigation_request() or request.frame != self._page.main_frame):
            route.abort()
            return
        if self._rendering is not None and request.method == "GET" and request.url == self._rendering.url:
            document, self._rendering = self._rendering, None
            self._fulfill(route, document)
            return
        submission = self._submit
        if submission is None or submission.cancellation.is_set() or request.method != submission.method:
            route.abort()
            return
        try:
            submitted, _, _ = self._destination(request.url)
            destination = httpx.URL(submission.url)
            if submission.method == "GET":
                matches_url = submitted.copy_with(query=None) == destination
                encoded = submitted.query.decode("ascii")
            else:
                matches_url = submitted == destination and request.headers.get("content-type", "").startswith(
                    "application/x-www-form-urlencoded")
                encoded = request.post_data or ""
            received = tuple(parse_qsl(encoded, keep_blank_values=True, strict_parsing=True, max_num_fields=_MAX_FIELDS))
            if not matches_url or received != submission.fields:
                raise BrowserError("The live form did not match the approved destination and fields.")
            self._submit = None
            document = self._fetch(submission.method, str(submitted), submission.fields, submission.cancellation,
                                   submission=True)
            self._submitted = document
            self._fulfill(route, document)
        except (BrowserError, ValueError) as exc:
            self._route_error = exc if isinstance(exc, BrowserError) else BrowserError("The form request was invalid.")
            self._submit = None
            route.abort()

    def _form(self, index: int) -> dict[str, Any]:
        forms = self._managed_page().locator("form")
        if not 0 <= index < min(forms.count(), _MAX_ITEMS):
            raise BrowserError("Choose a form from the current page.")
        return forms.nth(index).evaluate(_FORM_STATE)

    def _bind_form(self, index: int, values: dict[str, str]):
        form = self._form(index)
        controls = form["controls"]
        if (form["method"] not in {"GET", "POST"} or form["type"] != "application/x-www-form-urlencoded"
                or form["target"] not in {"", "_self"} or len(controls) > _MAX_FIELDS):
            raise BrowserError("Choose a same-tab form with standard text fields and encoding.")
        target, _, _ = self._destination(form["action"])
        fixture = self._fixture is not None and _origin(target) == _origin(self._fixture)
        if _origin(target) != _origin(httpx.URL(self._current)) or (target.scheme != "https" and not fixture) or target.query:
            raise BrowserError("Form submissions require the current HTTPS origin and a fixed action URL.")
        names: dict[str, dict[str, Any]] = {}
        for control in controls:
            name, kind, value = control["name"], control["kind"], control["value"]
            password = kind == "password" and control["defaultEmpty"] and form["method"] == "POST" and (not self.headless or fixture)
            if (not _FIELD_NAME.fullmatch(name) or name in names or name == "_charset_" or not control["inside"]
                    or (not password and kind not in _TEXT_CONTROLS | {"hidden"})
                    or (kind == "hidden" and not _VERIFICATION_FIELD.fullmatch(name))
                    or control["tag"] not in {"INPUT", "TEXTAREA"}
                    or not isinstance(value, str) or len(value) > 1200):
                raise BrowserError("This form uses unsupported controls, duplicate names, or oversized values.")
            names[name] = control
        if any(name not in names or names[name]["kind"] in {"hidden", "password"} or names[name]["readOnly"] for name in values):
            raise BrowserError("Choose editable text field names from the current form.")
        fields = tuple((name, _native_value(values[name] if name in values else control["value"]))
                       for name, control in names.items())
        encoded = len(urlencode(fields))
        if encoded > 1800 or (form["method"] == "GET" and len(str(target)) + encoded + 1 > 2048):
            raise BrowserError("The encoded form would exceed the browser submission limit.")
        return str(target), form, fields

    def _prepare(self, operation: str, arguments: dict[str, Any]) -> PreparedBrowserAction:
        if not isinstance(arguments, dict):
            raise BrowserError("Supply browser operation arguments as an object.")
        form_state = None
        fields: tuple[tuple[str, str], ...] = ()
        payload: tuple[tuple[str, str], ...] = ()
        index = 0
        argument = ""
        preview_fields = ()
        if operation == "navigate" and arguments.keys() == {"url"} and isinstance(arguments["url"], str):
            destination, _, _ = self._destination(arguments["url"])
            target = argument = str(destination)
            command = f"GET {target}"
            impact = "Read one public webpage."
        elif operation in _FORMS and "form" in arguments and arguments.keys() <= {"form", "fields"}:
            index, values = arguments["form"], arguments.get("fields", {})
            if (type(index) is not int or not isinstance(values, dict) or len(values) > _MAX_FIELDS
                    or any(not isinstance(name, str) or not _FIELD_NAME.fullmatch(name)
                           or not isinstance(value, str) or len(value) > 1200 or "\0" in value for name, value in values.items())
                    or (operation == "fill_form" and not values)):
                raise BrowserError("Supply a form index and bounded text field values.")
            target, form_state, payload = self._bind_form(index, values)
            fields = tuple(values.items())
            if operation == "submit_form":
                masks = {"hidden": "[page verification token]", "password": "[entered in dedicated browser]"}
                names_to_mask = {control["name"]: masks[control["kind"]] for control in form_state["controls"]
                                 if control["kind"] in masks}
                if any(control["kind"] == "password" and not control["value"] for control in form_state["controls"]):
                    raise BrowserError("Enter the password directly in the dedicated browser, then prepare a fresh submission.")
                preview_fields = tuple((name, names_to_mask.get(name, value)) for name, value in payload)
                command = f"{form_state['method']} {target}"
                impact = "Send these exact form fields once. The website may change data."
            else:
                preview_fields = fields
                target = self._current
                command = f"Fill form {index + 1} at {target}"
                impact = "Fill these text fields in the dedicated browser without sending them."
        elif operation in _READ_ONLY:
            target = self._managed_page().url
            if operation == "extract" and arguments.keys() == {"kind"} and isinstance(arguments["kind"], str) and arguments["kind"] in _EXTRACT:
                argument = arguments["kind"]
            elif operation == "screenshot" and arguments.keys() <= {"path"} and isinstance(arguments.get("path", ""), str):
                argument = arguments.get("path", "capture.png").removeprefix("captures/")
                if not _CAPTURE_NAME.fullmatch(argument):
                    raise BrowserError("Choose a simple PNG capture filename.")
            elif operation in {"extract", "screenshot"} or arguments:
                raise BrowserError("Invalid browser inspection arguments.")
            command = f"{operation.capitalize()} {target}"
            impact = "Save a local workspace capture." if operation == "screenshot" else "Read the current dedicated tab."
        else:
            raise BrowserError("Invalid browser operation or arguments.")
        now = time.monotonic()
        self._pending = {token: item for token, item in self._pending.items() if item.expires >= now}
        if len(self._pending) >= 32:
            del self._pending[next(iter(self._pending))]
        token = uuid4().hex
        preview = {"command": DEFAULT_REDACTOR.text(command),
                   "fields": [{"label": name, "value": DEFAULT_REDACTOR.text(value)} for name, value in preview_fields]}
        action = PreparedBrowserAction(operation, preview, target, impact, operation in _FORMS, token)
        self._pending[token] = _Binding(action, now + 180, self._revision, argument, index, fields, form_state, payload)
        return action

    def _execute(self, action: PreparedBrowserAction, approved: bool, cancellation: Event) -> dict[str, Any]:
        bound = self._pending.pop(action._token, None)
        if bound is None or bound.action is not action or bound.expires < time.monotonic() or cancellation.is_set():
            raise BrowserError("This browser operation expired or has already been used.")
        if action.requires_approval and approved is not True:
            raise BrowserError("Approve the exact form operation before running it.")
        if bound.revision != self._revision:
            raise BrowserError("The page changed. Prepare a fresh browser operation.")
        try:
            return self._perform(bound, cancellation)
        except Error:
            if self._route_error is not None:
                raise self._route_error from None
            raise BrowserError("The browser operation could not finish on the current page.") from None
        finally:
            self._route_error = None

    def _perform(self, bound: _Binding, cancellation: Event) -> dict[str, Any]:
        operation = bound.action.operation
        if operation == "navigate":
            document = self._navigate(bound.argument, cancellation)
            return {"url": self._scrub(_public_display(document.url)), "http_status": document.status, "untrusted": True}
        page = self._managed_page()
        if operation in _FORMS:
            return self._apply_form(page, bound, cancellation)
        if operation == "screenshot":
            if self._session_secrets:
                markup = page.content()
                if any(value in markup for value in self._session_secrets):
                    raise BrowserError("The page displays a sign-in value. Open another page before saving a capture.")
            capture = page.screenshot(type="png", animations="disabled", timeout=5000)
            if cancellation.is_set():
                raise BrowserError("Browser action stopped.")
            try:
                path = self.workspace.write_capture(capture, filename=bound.argument)
            except WorkspaceError as exc:
                raise BrowserError(str(exc)) from None
            return {"path": path, "url": self._scrub(_public_display(page.url)), "untrusted": True}
        if operation == "console":
            result = {"entries": list(self._console)}
        elif operation == "extract":
            result = {"kind": bound.argument, "items": self._extract(page, bound.argument)}
        else:
            result = {"title": page.title()[:300], "content": page.locator("body").inner_text()[:_MAX_TEXT],
                      "form_count": min(page.locator("form").count(), _MAX_ITEMS)}
        return {"url": self._scrub(_public_display(page.url)), "untrusted": True,
                **{key: self._scrub(value) for key, value in result.items()}}

    def _apply_form(self, page: Page, bound: _Binding, cancellation: Event) -> dict[str, Any]:
        if bound.form_state is None or self._form(bound.form) != bound.form_state or cancellation.is_set():
            raise BrowserError("The live form changed. Prepare a fresh approval.")
        self._revision += 1
        self._filled.extend(value for _, value in bound.payload if value)
        for control in bound.form_state["controls"]:
            if control["kind"] == "password" and control["value"] and control["value"] not in self._session_secrets:
                self._session_secrets.append(control["value"])
        form = page.locator("form").nth(bound.form)
        for name, value in bound.fields:
            if cancellation.is_set():
                raise BrowserError("Browser action stopped.")
            form.locator(f'[name="{name}"]').fill(value)
        if bound.action.operation == "fill_form":
            return {"status": "filled", "field_count": len(bound.fields), "url": self._scrub(_public_display(page.url))}
        if not form.evaluate("form => HTMLFormElement.prototype.checkValidity.call(form)"):
            raise BrowserError("The site rejected a form value. Review the required fields in the dedicated browser.")
        if cancellation.is_set():
            raise BrowserError("Browser action stopped.")
        self._submit = _Submission(bound.form_state["method"], bound.action.target, bound.payload, cancellation)
        self._submitted = None
        try:
            with page.expect_navigation(wait_until="domcontentloaded"):
                form.evaluate("form => HTMLFormElement.prototype.requestSubmit.call(form)")
            if self._submitted is None:
                raise self._route_error or BrowserError("The browser did not complete the approved submission.")
            self._current = page.url
            submitted = self._submitted
            result = {"status": "submitted", "http_status": submitted.status,
                      "url": self._scrub(_public_display(submitted.url)), "untrusted": True}
            if submitted.redirect:
                destination = httpx.URL(submitted.url)
                next_page = destination.join(submitted.redirect)
                if _origin(next_page) == _origin(destination) and not next_page.query and not next_page.userinfo:
                    result["next_url"] = self._scrub(str(next_page.copy_with(fragment=None)))
            return result
        finally:
            self._submit = self._submitted = None

    def _scrub(self, value):
        if isinstance(value, str):
            for text in sorted(set(self._filled) | set(self._session_secrets), key=len, reverse=True):
                value = (value.replace(text, "[redacted]") if len(text) >= 4 else
                         re.sub(rf"(?<!\w){re.escape(text)}(?!\w)", "[redacted]", value))
            return DEFAULT_REDACTOR.text(value)
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        if isinstance(value, dict):
            return {key: self._scrub(item) for key, item in value.items()}
        return value

    def _extract(self, page: Page, kind: str):
        if kind == "forms":
            return [{"index": index, "method": state["method"], "action": state["action"].partition("?")[0][:400],
                     "fields": [{"name": control["name"][:80], "type": control["kind"]}
                                for control in state["controls"] if control["kind"] in _TEXT_CONTROLS | {"password"}]}
                    for index in range(min(page.locator("form").count(), _MAX_ITEMS)) if (state := self._form(index))]
        soup = BeautifulSoup(page.content(), "html.parser")
        if kind == "headings":
            return [{"level": int(tag.name[1]), "text": tag.get_text(" ", strip=True)[:250]}
                    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"], limit=_MAX_ITEMS)]
        if kind == "tables":
            return [[[cell.get_text(" ", strip=True)[:80] for cell in row.find_all(["th", "td"], limit=6)]
                     for row in table.find_all("tr", limit=8)] for table in soup.find_all("table", limit=2)]
        links = []
        for tag in soup.find_all("a", href=True, limit=_MAX_ITEMS):
            try:
                url, _, _ = self._destination(str(httpx.URL(page.url).join(str(tag.get("href")))))
            except (BrowserError, ValueError, httpx.InvalidURL):
                continue
            if not url.query and len(str(url)) <= 400:
                links.append({"text": tag.get_text(" ", strip=True)[:220], "url": str(url)})
        return links
