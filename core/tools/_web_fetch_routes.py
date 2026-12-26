"""Choose direct, browser and extraction service routes for fresh page fetches."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlsplit

if TYPE_CHECKING:
    from core.providers.http import ProviderHTTPTransports

from core.fetch_config import DEFAULT_WEB_FETCH_SETTINGS, WEB_FETCH_CREDENTIALS
from core.permissions import PermissionBoundary, PermissionDenied, PermissionRefusal
from core.tools._public_http import (
    HostSlots,
    PublicFetchError,
    PublicResponse,
    check_public_url,
    fetch_public,
    hop_refusal,
)
from core.tools._web_fetch_browser import BrowserAccessError, BrowserFetchError, PageBrowser
from core.tools._web_fetch_budget import FetchBudget
from core.tools._web_fetch_request import WEB_FETCH_TOOL_NAME, WebFetchOutput
from core.tools._web_fetch_response import (
    _filename_from_url,
    _redirect_stub_message,
    _shape_success,
)
from core.tools._web_fetch_services import FetchServiceError, clean_service_text, fetch_service
from core.tools._web_fetch_walls import bot_wall, client_redirect
from core.tools.tools import JsonObject, run_tool_worker, tool_failure, tool_success

# Direct failures a real browser can still read: bot checks, JavaScript pages and
# redirect loops that wait for something only a browser does.
_BROWSER_CODES = frozenset({"no_content", "redirect_loop"})


def _accept(output_mode: WebFetchOutput) -> str:
    """Ask for the representation the output mode reads best."""
    if output_mode == "raw":
        return "text/html, */*;q=0.8"
    return "text/markdown, text/html;q=0.9, */*;q=0.8"


_APP_MOUNT = re.compile(r"""<(?:div|main)\s+id=["'](?:app|root)["']\s*>\s*</(?:div|main)>""", re.I)
_APP_SCRIPT = re.compile(
    r"""<script\b(?=[^<>]*\btype=["']module["'])(?=[^<>]*\bsrc=["'][^<>"']+["'])[^<>]*>""", re.I
)
_ACCESS_MARKER = re.compile(
    r"captcha|challenge|verify.{0,30}human|checking your browser|access denied|"
    r"login|sign[ -]?in|<form\b|http-equiv\s*=\s*[\"']?refresh",
    re.I,
)


def _browser_scope(url: str) -> tuple[str, str, str] | None:
    address = urlsplit(url)
    path = address.path or "/"
    name = path.rsplit("/", 1)[-1]
    if (
        address.query
        or address.fragment
        or ("." in name and not name.lower().endswith((".html", ".htm")))
    ):
        return None
    return address.scheme, address.netloc.lower(), path


_PAGE_NOT_FETCHED = "The page was not fetched"


def _refused(refusal: PermissionRefusal, outcome: str = _PAGE_NOT_FETCHED) -> JsonObject:
    """The failure of a page the permission rules refuse; a fetch of several
    pages keeps the others.

    ``outcome`` leads the refusal like every Tool's (``web_fetch was not run``)
    where that is true: an address refused before any request of a one-page
    call. After a redirect, or beside other pages, only the page was not fetched.
    """
    return tool_failure("permission_denied", refusal.message(outcome=outcome), retryable=False)


_DOCUMENT_EXTENSIONS = frozenset(
    {"png", "jpg", "jpeg", "gif", "webp", "pdf", "doc", "docx", "xls", "xlsx", "ipynb"}
)


@dataclass
class _FetchRoutes:
    """Route state shared by all calls to one registered web_fetch handler."""

    attachment_store: Any
    browser: PageBrowser | None
    credential_resolver: Callable[[str], str | None] | None
    settings_loader: Callable[[], Mapping[str, Any]] | None
    http_pools: ProviderHTTPTransports | None
    clock: Callable[[], float]
    # Runtime registers this handler once, so every Agent shares each host limit.
    hosts: HostSlots = field(default_factory=HostSlots, init=False)
    browser_paths: OrderedDict[tuple[str, str, str], float] = field(
        default_factory=OrderedDict, init=False
    )
    service_pauses: OrderedDict[tuple[str, int], tuple[float, str]] = field(
        default_factory=OrderedDict, init=False
    )

    async def _shape_response(
        self, response: PublicResponse, output: WebFetchOutput, *, programmatic: bool
    ) -> JsonObject:
        shaped = await run_tool_worker(
            _shape_success,
            self.attachment_store,
            response,
            output_mode=output,
            programmatic=programmatic,
        )
        if not shaped["ok"] and shaped["error"]["code"] == "rate_limited":
            # Full HTML extraction can recognize a firewall title beyond the transport's prefix.
            self.hosts.firewall_blocked(urlparse(response.url).hostname or response.url)
        return shaped

    async def _direct_fetch(
        self,
        url: str,
        output_mode: WebFetchOutput,
        budget: FetchBudget,
        permissions: PermissionBoundary,
        *,
        programmatic: bool,
    ) -> tuple[JsonObject, bool, bool]:
        """Return the direct result, recovery eligibility and evidence of a static app shell."""
        try:
            result = await fetch_public(
                url,
                accept=_accept(output_mode),
                hosts=self.hosts,
                permissions=permissions,
                budget=budget,
            )
        except PermissionDenied as error:
            return _refused(error.refusal), False, False
        except PublicFetchError as error:
            return error.failure(), error.recoverable, False
        shaped = await self._shape_response(result, output_mode, programmatic=programmatic)
        code = shaped["error"]["code"] if not shaped["ok"] else None
        shell = (
            code == "no_content"
            and result.url == url
            and len(result.content) <= 131072
            and bool(_APP_MOUNT.search(result.text))
            and bool(_APP_SCRIPT.search(result.text))
            and not _ACCESS_MARKER.search(result.text)
        )
        return shaped, code in _BROWSER_CODES, shell

    async def _render(
        self,
        url: str,
        output: WebFetchOutput,
        permissions: PermissionBoundary,
        budget: FetchBudget,
        *,
        programmatic: bool,
    ) -> JsonObject | str:
        """Read ``url`` in the local browser; a string says why it could not.

        The page it ended on is checked against *permissions*; the hops and
        subresources on the way are not.
        """
        browser = self.browser
        assert browser is not None
        try:
            budget.begin_attempt()
            response = await browser.fetch(
                url, host_paused=self.hosts.is_paused, progress=budget.progress
            )
        except BrowserAccessError as error:
            if error.pause is not None:
                self.hosts.pause(*error.pause)
            return tool_failure(
                error.code,
                str(error),
                retryable=error.code in {"rate_limited", "server_error"},
            )
        except BrowserFetchError as error:
            return str(error)
        if (refused := hop_refusal(permissions, url, response.url)) is not None:
            return _refused(refused)
        shaped = await self._shape_response(response, output, programmatic=programmatic)
        if not shaped["ok"]:
            if shaped["error"]["code"] in {"access_denied", "rate_limited"}:
                return shaped
            return "the page has no readable content"
        shaped["data"]["source"] = "browser"
        return shaped

    async def _direct(
        self,
        url: str,
        host: str,
        output: WebFetchOutput,
        settings: Mapping[str, Any],
        permissions: PermissionBoundary,
        budget: FetchBudget,
        *,
        programmatic: bool,
    ) -> tuple[JsonObject, bool]:
        """Render an established app path or read directly and identify a JavaScript shell."""
        browser = self.browser
        scope = _browser_scope(url)
        can_render = (
            browser is not None and output != "raw" and settings.get("browser") is not False
        )
        preferred = scope is not None and self.browser_paths.get(scope, 0) > self.clock()
        attempted = False
        if (
            preferred
            and scope is not None
            and can_render
            and browser is not None
            and not self.hosts.needs_probe(host)
            and browser.available()
        ):
            try:
                async with self.hosts.hold(host) as probe:
                    if probe is None:
                        attempted = True
                        rendered = await self._render(
                            url, output, permissions, budget, programmatic=programmatic
                        )
                        if not isinstance(rendered, str) and rendered["ok"]:
                            return rendered, False
                        self.browser_paths.pop(scope, None)
                        if not isinstance(rendered, str):
                            return rendered, False
            except PublicFetchError as error:
                return error.failure(), False
        result, recoverable, shell = await self._direct_fetch(
            url,
            output,
            budget,
            permissions,
            programmatic=programmatic,
        )
        if (
            result["ok"]
            or result["error"]["code"] not in _BROWSER_CODES
            or attempted
            or not can_render
            or browser is None
            or not browser.available()
        ):
            return result, recoverable
        rendered = await self._render(url, output, permissions, budget, programmatic=programmatic)
        if not isinstance(rendered, str):
            if (
                shell
                and scope is not None
                and rendered["ok"]
                and rendered["data"].get("url") == url
            ):
                self.browser_paths[scope] = self.clock() + 300
                self.browser_paths.move_to_end(scope)
                if len(self.browser_paths) > 256:
                    self.browser_paths.popitem(last=False)
            return rendered, False
        result["error"]["message"] += f" The local browser could not read it either: {rendered}."
        return result, recoverable

    async def _service(
        self,
        url: str,
        output: str,
        provider: str,
        permissions: PermissionBoundary,
        budget: FetchBudget,
        *,
        programmatic: bool,
    ) -> JsonObject:
        variable = WEB_FETCH_CREDENTIALS[provider]
        # A blank value counts as missing, as in web_search and the Settings key status.
        key = (self.credential_resolver(variable) or "").strip() if self.credential_resolver else ""
        if not key:
            return tool_failure(
                "configuration_error",
                f"The {provider} fetch service is selected in Settings, but its API key "
                f"({variable}) is not set. Tell the user: they can enter the key in Settings "
                "under Web page reading, or set the service back to Direct there.",
                retryable=False,
            )
        account = provider, hash(key)
        pause = self.service_pauses.get(account)
        if pause is not None and self.clock() < pause[0]:
            return tool_failure(
                "extraction_error", f"Recent service failure: {pause[1]}", retryable=False
            )
        try:
            budget.begin_attempt(billable=True)
            data = await fetch_service(
                provider, key, url, output, pools=self.http_pools, progress=budget.progress
            )
            final = urlparse(data["url"])
            if final.username or final.password:
                raise ValueError("Service returned a URL containing credentials.")
            await check_public_url(data["url"])
            if (refused := hop_refusal(permissions, url, data["url"])) is not None:
                return _refused(refused)
            wall = bot_wall(data["url"], {"title": data.get("title", "")}, data["content"])
            if wall:
                raise FetchServiceError(wall)
            if target := client_redirect(data["url"], data["content"], title=data.get("title", "")):
                raise FetchServiceError(_redirect_stub_message(data["url"], target))
            data["content"] = clean_service_text(
                data["content"], include_links=output != "text", programmatic=programmatic
            )
            return tool_success(data)
        except (FetchServiceError, PublicFetchError, ValueError) as error:
            if isinstance(error, FetchServiceError) and error.cooldown is not None:
                until = self.clock() + error.cooldown
                current = self.service_pauses.get(account)
                if not current or until >= current[0]:
                    self.service_pauses[account] = (until, str(error))
                    self.service_pauses.move_to_end(account)
                    if len(self.service_pauses) > 32:
                        self.service_pauses.popitem(last=False)
            return tool_failure("extraction_error", str(error), retryable=False)

    async def fetch(
        self,
        url: str,
        output: WebFetchOutput,
        budget: FetchBudget,
        *,
        only: bool,
        programmatic: bool,
    ) -> JsonObject:
        """Read one address through the enabled routes within one fetch budget."""
        # Web Tool availability is governed by Tool access, not Agent host rules.
        # Public-address validation remains in check_public_url and fetch_public.
        permissions = PermissionBoundary.UNRESTRICTED
        # Before any request: neither a DNS lookup nor a provider sees a refused address.
        if (refused := permissions.check_url(url)) is not None:
            return _refused(
                refused, f"{WEB_FETCH_TOOL_NAME} was not run" if only else _PAGE_NOT_FETCHED
            )
        try:
            # Preflight also protects prefer-service mode; providers never receive
            # a target rejected by the public-URL policy.
            host = await check_public_url(url)
        except PublicFetchError as error:
            return error.failure()

        settings = self.settings_loader() if self.settings_loader else DEFAULT_WEB_FETCH_SETTINGS
        provider = settings.get("provider", "direct")
        enabled = provider in WEB_FETCH_CREDENTIALS and output != "raw"
        # Keep image/document attachment semantics when the URL identifies them.
        extension = _filename_from_url(url).lower().rsplit(".", 1)[-1]
        prefer = (
            enabled
            and settings.get("mode") == "prefer"
            and extension not in _DOCUMENT_EXTENSIONS
            and not self.hosts.is_paused(host)
        )
        service_failure = None
        if prefer:
            result = await self._service(
                url, output, provider, permissions, budget, programmatic=programmatic
            )
            if not result["ok"]:
                service_failure = result["error"]["message"]
                result, _ = await self._direct(
                    url,
                    host,
                    output,
                    settings,
                    permissions,
                    budget,
                    programmatic=programmatic,
                )
        else:
            result, recoverable = await self._direct(
                url, host, output, settings, permissions, budget, programmatic=programmatic
            )
            if enabled and recoverable and not self.hosts.is_paused(host):
                recovered = await self._service(
                    url, output, provider, permissions, budget, programmatic=programmatic
                )
                if recovered["ok"]:
                    result = recovered
                else:
                    service_failure = recovered["error"]["message"]
        if not result["ok"]:
            if service_failure:
                result["error"]["message"] += (
                    f" The {provider} fetch service also failed: {service_failure}"
                )
            return result
        if service_failure and not result["artifacts"] and "url" in result["data"]:
            result["data"].setdefault("warnings", []).append(
                "Service unavailable; used direct fetch. " + service_failure
            )
        return result
