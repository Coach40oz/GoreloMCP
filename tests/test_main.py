"""main.py: what the process does at start, and the reasons it refuses to serve.

main() refuses to start (one error line ending in "; refusing to start", exit status 1, nothing served) when the settings
are wrong (tests/test_server.py and tests/test_settings.py), when the OAuth state file or its directory cannot be trusted
(oauth_store.StateFileError, which includes a lock that another process holds) and when the login gate cannot be made safe
(oauth_guard.GateError, which includes the framework version guard). These tests run main() for real against a temporary
application directory. The process-wide side effects (dotenv, the logging setup, the log filter) are stubbed, and run() is
replaced by what it does first, building the HTTP app (which is where the gate checks its routes), so that nothing is
served and no socket is opened. Fake data only: the state file of the running service is never named.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import types
from pathlib import Path

import fastmcp
import fastmcp.server.http as fastmcp_http
import httpx
import pytest
from mcp.server.auth.provider import AccessToken, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull
from fastmcp import Client
from pydantic import AnyUrl

import main as main_module
import oauth_guard
import oauth_store
import personal_auth
from scripts import oauth_state
from server import build_server as real_build_server
from settings import Settings
import tools._common as common
from tools._common import REGISTRY
from version import VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = oauth_store.STATE_FILE_NAME
LOCK_FILE = oauth_store.LOCK_FILE_NAME
MARKER = "pat_THIS_MUST_NOT_REACH_THE_JOURNAL_0123456789abcdef"
NOW = 1_800_000_000
EM_DASH, EN_DASH = chr(0x2014), chr(0x2013)
VISITOR = ("203.0.113.9", 4321)  # a documentation address: what the tunnel would pass on as the visitor
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def version_1_document() -> dict:
    """What earlier versions wrote: one client, one live pair, no version key."""
    client = OAuthClientInformationFull(
        client_id="0a1b2c3d-1111-4222-8333-444444444444",
        client_secret="cs_" + "a" * 32,
        client_id_issued_at=NOW - 1000,
        redirect_uris=[AnyUrl("https://claude.ai/api/mcp/auth_callback")],
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        client_name="Claude",
    )
    access = AccessToken(token="pat_" + "b" * 64, client_id=client.client_id, scopes=["mcp"], expires_at=int(4e9))
    refresh = RefreshToken(token="prt_" + "c" * 64, client_id=client.client_id, scopes=["mcp"], expires_at=None)
    return {
        "clients": {client.client_id: client.model_dump(mode="json")},
        "access_tokens": {access.token: access.model_dump(mode="json")},
        "refresh_tokens": {refresh.token: refresh.model_dump(mode="json")},
        "a2r": {access.token: refresh.token},
        "r2a": {refresh.token: access.token},
    }


@pytest.fixture(autouse=True)
def no_recorded_refusal_is_left_behind(monkeypatch):
    """A refusal recorded in oauth_guard._startup_failure would make a later test's SystemExit look like a gate refusal."""
    monkeypatch.setattr(oauth_guard, "_startup_failure", None)
    yield
    assert oauth_guard._startup_failure is None, "a test left a recorded startup refusal behind"


@pytest.fixture
def launch(monkeypatch, tmp_path, caplog):
    """A temporary application directory and a way to run main() in it. Returns a namespace: `app_dir`, `state_dir`,
    `served` (the keyword arguments of every run() call), `servers` (every FastMCP server main() built), `providers`
    (every provider main() built), `built` (the Settings main() passed to every build_server call), `errors()` (the messages
    main() logged at ERROR), `messages()` (every message logged) and `main` (main_module.main)."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    monkeypatch.setattr(main_module, "APP_DIR", app_dir)
    monkeypatch.setattr(main_module, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(main_module.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(main_module, "install_log_value_filter", lambda *a, **k: None)
    for name in ("GORELO_TOOLSETS", "GORELO_ENABLE_DESTRUCTIVE", "GORELO_BASE_URL", "MCP_EXTRA_REDIRECT_DOMAINS", "GORELO_SKILLS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GORELO_SKILLS_DIR", "")  # no operator skills folder: no test depends on /etc/gorelo-mcp/skills existing
    monkeypatch.setenv("GORELO_API_KEY", "key-not-real")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://mcp.example.test")
    monkeypatch.setenv("MCP_AUTH_PASSWORD", "a-test-password-not-real")

    providers: list = []
    served: list = []
    servers: list = []
    built: list = []

    class Recording(personal_auth.PersonalAuthProvider):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            providers.append(self)

    def prepared_build_server(settings, **kwargs):
        built.append(settings)
        server = real_build_server(settings, **kwargs)
        servers.append(server)

        class Prepared:
            def run(self, **run_kwargs):
                served.append(run_kwargs)
                server.http_app()  # what run() does before it binds anything: builds the app, routes of the provider included

        return Prepared()

    monkeypatch.setattr(main_module, "PersonalAuthProvider", Recording)
    monkeypatch.setattr(main_module, "build_server", prepared_build_server)
    # main() replaces the session manager class and a FastMCP setting for the whole process: put both back after each test
    monkeypatch.setattr(
        fastmcp_http, "FastMCPStreamableHTTPSessionManager", fastmcp_http.FastMCPStreamableHTTPSessionManager
    )
    monkeypatch.setattr(fastmcp.settings, "check_for_updates", fastmcp.settings.check_for_updates)
    caplog.set_level(logging.INFO)
    state = types.SimpleNamespace(
        app_dir=app_dir,
        state_dir=app_dir / ".oauth-state",
        served=served,
        servers=servers,
        built=built,
        providers=providers,
        main=main_module.main,
        errors=lambda: [r.getMessage() for r in caplog.records if r.name == "gorelo-mcp" and r.levelno >= logging.ERROR],
        messages=lambda: [r.getMessage() for r in caplog.records],
    )
    yield state
    for provider in providers:
        provider.close()


def put_state(state_dir: Path, content: bytes) -> bytes:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / STATE_FILE).write_bytes(content)
    os.chmod(state_dir / STATE_FILE, 0o600)
    return content


def snapshot(state_dir: Path) -> dict[str, tuple[bytes, int]]:
    return {entry.name: (entry.read_bytes(), entry.stat().st_mtime_ns) for entry in sorted(state_dir.iterdir())}


def assert_released(state_dir: Path) -> None:
    """The failed start let go of the lock (a process that refuses to start must not keep the operator out)."""
    oauth_store.StateLock(state_dir).acquire().release()


# --------------------------------------------------------------------------
# A start that works
# --------------------------------------------------------------------------


def test_a_first_start_makes_the_private_state_directory_builds_the_gate_and_serves_on_the_loopback(launch):
    launch.main()
    assert launch.served == [{"transport": "http", "host": "127.0.0.1", "port": 8765, "host_origin_protection": False}]
    assert launch.errors() == []
    assert stat.S_IMODE(launch.state_dir.stat().st_mode) == 0o700
    assert os.listdir(launch.state_dir) == [LOCK_FILE]  # the lock; no state file until something is saved
    assert [type(p).__mro__[1] for p in launch.providers] == [personal_auth.PersonalAuthProvider]
    assert launch.providers[0]._state_lock.held  # the service keeps the lock for as long as it runs


def test_a_start_loads_a_version_1_file_and_does_not_rewrite_it(launch):
    before = put_state(launch.state_dir, json.dumps(version_1_document(), indent=2).encode())
    mtime = (launch.state_dir / STATE_FILE).stat().st_mtime_ns
    launch.main()
    assert launch.errors() == [] and launch.served
    assert (launch.state_dir / STATE_FILE).read_bytes() == before
    assert (launch.state_dir / STATE_FILE).stat().st_mtime_ns == mtime  # the first save is a token event, not the start
    assert any(m == "oauth state loaded format=v1 clients=1 access=1 refresh=1 pruned=0" for m in launch.messages())
    assert sorted(os.listdir(launch.state_dir)) == sorted([STATE_FILE, LOCK_FILE])


def test_a_start_that_follows_a_normal_stop_finds_the_lock_free(launch):
    launch.main()
    launch.providers.pop().close()  # the process ended
    launch.main()
    assert len(launch.served) == 2 and launch.errors() == []


# --------------------------------------------------------------------------
# A state file that cannot be trusted
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        b'{"clients": {"' + MARKER.encode() + b'": ',  # cut off in the middle of a write
        b"this is not json " + MARKER.encode(),
        b'["' + MARKER.encode() + b'"]',  # JSON, but not an object
        b'{"version": 7, "note": "' + MARKER.encode() + b'"}',  # written by a release this one does not know
        b'{"access_tokens": "' + MARKER.encode() + b'"}',  # a section of the wrong shape
        b"",
    ],
    ids=["truncated", "not json", "a list", "unknown version", "wrong section", "empty file"],
)
def test_main_refuses_to_start_on_a_state_file_it_cannot_trust_and_leaves_it_as_it_was(launch, content):
    put_state(launch.state_dir, content)
    before = snapshot(launch.state_dir)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    assert launch.served == [] and launch.providers == []  # nothing was built, nothing served
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and STATE_FILE in message
    assert MARKER not in " ".join(launch.messages())  # the journal never gets a value from the file
    after = snapshot(launch.state_dir)
    after.pop(LOCK_FILE, None)  # the lock file is the one thing a refused start may have created
    before.pop(LOCK_FILE, None)
    assert after == before  # the file is untouched, byte for byte and mtime for mtime
    assert not [name for name in os.listdir(launch.state_dir) if name.endswith(".tmp")]
    assert_released(launch.state_dir)


def test_main_refuses_to_start_when_another_process_holds_the_state_lock(launch, monkeypatch):
    before = put_state(launch.state_dir, json.dumps(version_1_document(), indent=2).encode())
    # no 5 second wait in the test: oauth_store sees a clock that jumps and a sleep that returns at once
    ticks = iter(range(0, 10_000, 10))
    fake_time = types.SimpleNamespace(monotonic=lambda: float(next(ticks)), sleep=lambda seconds: None, time=lambda: float(NOW))
    monkeypatch.setattr(oauth_store, "time", fake_time)
    with oauth_store.StateLock(launch.state_dir):
        with pytest.raises(SystemExit) as info:
            launch.main()
    assert info.value.code == 1 and launch.served == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and "lock" in message
    assert (launch.state_dir / STATE_FILE).read_bytes() == before


def test_main_refuses_to_start_when_the_state_directory_cannot_be_made(launch):
    launch.state_dir.write_text("a plain file where the directory should be")
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and "state directory" in message
    assert launch.state_dir.read_text() == "a plain file where the directory should be"


# --------------------------------------------------------------------------
# A login gate that cannot be made safe
# --------------------------------------------------------------------------


@pytest.mark.parametrize("package", ["fastmcp", "mcp"])
def test_main_refuses_to_start_on_a_framework_version_the_gate_was_not_checked_against(launch, monkeypatch, package):
    real = oauth_guard.installed_version
    monkeypatch.setattr(oauth_guard, "installed_version", lambda name: "9.9.9" if name == package else real(name))
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and f"{package} 9.9.9" in message


def test_main_with_old_packages_prints_one_rebuild_line_and_never_touches_the_framework_internals(launch, monkeypatch, capsys):
    # A real update from 1.7.0 without `uv sync --frozen` left mcp 1.27.0 installed: the start died in a raw ImportError of
    # RequestBodyLimitMiddleware. The version check now comes first, so that module is never imported.
    import sys

    real = oauth_guard.installed_version
    monkeypatch.setattr(oauth_guard, "installed_version", lambda name: "1.27.0" if name == "mcp" else real(name))
    trap = types.ModuleType("mcp.server.transport_security")  # has no RequestBodyLimitMiddleware: importing it from here raises
    monkeypatch.setitem(sys.modules, "mcp.server.transport_security", trap)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start")
    assert "mcp 1.27.0 is installed but the gate was checked only against 2.4.x" in message
    assert "uv sync --frozen" in message
    assert "ImportError" not in message and "RequestBodyLimitMiddleware" not in message
    seen = capsys.readouterr()
    assert "Traceback" not in seen.out + seen.err


def test_harden_framework_checks_the_versions_before_anything_else(monkeypatch):
    calls = []
    monkeypatch.setattr(oauth_guard, "check_framework_versions", lambda: calls.append("versions"))
    monkeypatch.setattr(oauth_guard, "limit_idle_sessions", lambda *args: calls.append("limit"))
    oauth_guard.harden_framework()
    assert calls == ["versions", "limit"]


@pytest.mark.parametrize("error", [ImportError("cannot import name 'RequestBodyLimitMiddleware'"), AttributeError("no such attribute")])
def test_an_import_error_on_the_framework_internals_becomes_a_gate_error_with_the_rebuild_hint(monkeypatch, error):
    import sys

    class Broken(types.ModuleType):
        def __getattr__(self, name):
            raise error

    monkeypatch.setitem(sys.modules, "mcp.server.transport_security", Broken("mcp.server.transport_security"))
    with pytest.raises(oauth_guard.GateError) as info:
        oauth_guard.limit_idle_sessions(60, 1000)
    text = str(info.value)
    assert "do not match this version of the server" in text and "uv sync --frozen" in text
    assert "INSTALL.md step 2.4 or 9.1" in text


def test_the_version_guard_message_ends_with_the_rebuild_hint(monkeypatch):
    monkeypatch.setattr(oauth_guard, "installed_version", lambda name: "0.1")
    with pytest.raises(oauth_guard.VersionGuardError) as info:
        oauth_guard.check_framework_versions()
    assert str(info.value).endswith("then restart") and "`uv sync --frozen`" in str(info.value)


def test_main_refuses_to_start_when_a_framework_package_is_missing(launch, monkeypatch):
    real = oauth_guard.installed_version
    monkeypatch.setattr(oauth_guard, "installed_version", lambda name: None if name == "mcp" else real(name))
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    assert "mcp is not installed" in launch.errors()[0]


def test_main_refuses_to_start_when_the_gate_fails_while_the_app_is_built(launch, monkeypatch):
    # run() builds the HTTP app first, and the provider checks its routes there: that error has to stop the start as well
    def refuse(self, mcp_path=None):
        raise oauth_guard.GateError("the consent route was not replaced")

    monkeypatch.setattr(personal_auth.PersonalAuthProvider, "get_routes", refuse)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    (message,) = launch.errors()
    assert message == "the consent route was not replaced; refusing to start"


def test_the_version_guard_error_is_a_gate_error_and_a_state_error_is_not(monkeypatch):
    # main() catches (StateFileError, GateError): the guard errors are subclasses of GateError, so none of them is missed
    assert issubclass(oauth_guard.VersionGuardError, oauth_guard.GateError)
    assert issubclass(oauth_store.StateLockedError, oauth_store.StateFileError)
    assert not issubclass(oauth_guard.GateError, oauth_store.StateFileError)


# --------------------------------------------------------------------------
# The restart and the refresh, made in process
# --------------------------------------------------------------------------


def client_secret_of(client_id: str) -> str:
    return version_1_document()["clients"][client_id]["client_secret"]


async def http_get_app(server, *, client=VISITOR):
    """An httpx client wired to the HTTP app of `server` (no sockets), with the app's lifespan running."""
    app = server.http_app(json_response=True)
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=client), base_url="https://mcp.example.test")


@pytest.mark.anyio
async def test_a_restart_keeps_the_session_and_a_refresh_needs_no_sign_in_against_the_app_main_builds(launch, tmp_path):
    # The restart and the refresh, run offline and in order on a version 1 state file with one live
    # pair, through the same provider and app main() builds and the same admin script.
    owner = "0a1b2c3d-1111-4222-8333-444444444444"
    document = version_1_document()
    access = next(iter(document["access_tokens"]))
    refresh = next(iter(document["refresh_tokens"]))
    put_state(launch.state_dir, json.dumps(document, indent=2).encode())
    launch.main()  # the service starts on the file the old release wrote

    # check: an existing session survives a restart (no sign-in): the old access token is accepted
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        assert (await http.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {access}"}, json=INITIALIZE)).status_code == 200
        assert (await http.post("/mcp", headers=MCP_HEADERS, json=INITIALIZE)).status_code == 401  # and nobody else is

        # check: the public login checks
        metadata = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert metadata["revocation_endpoint"].endswith("/revoke") and metadata["registration_endpoint"].endswith("/register")
        page = await http.get("/authorize", params={"client_id": "x"})
        assert page.status_code == 400 and "location" not in page.headers
        assert page.headers["cache-control"] == "no-store" and page.headers["x-frame-options"] == "DENY"
        assert page.headers["referrer-policy"] == "no-referrer" and page.headers["x-content-type-options"] == "nosniff"
        policy = page.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in policy and "form-action" not in policy
        refused = await http.post(
            "/register", json={"redirect_uris": ["https://evil.example/callback"], "client_name": "redirect-refused"}
        )
        assert refused.status_code == 400 and refused.json()["error"] == "invalid_redirect_uri"
        assert list(launch.providers[-1].clients) == [owner]  # the refused registration created no client
    messages = launch.messages()
    assert any("authorize outcome=invalid_request" in m and "ip=203.0.113.9" in m for m in messages)
    assert any("register outcome=refused reason=redirect_not_allowed" in m and "ip=203.0.113.9" in m for m in messages)
    assert any(m.startswith("oauth state loaded format=v1 clients=1 access=1 refresh=1") for m in messages)  # the counts of the first load

    # stop the service, expire the session's access token with the admin script, start the service: the client refreshes
    launch.providers.pop().close()
    before = launch.messages().copy()
    run = oauth_state.main(["expire-access", "--client", "0a1b2c3d", "--apply", "--state-dir", str(launch.state_dir)])
    assert run == oauth_state.EXIT_OK
    launch.main()
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        expired = await http.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {access}"}, json=INITIALIZE)
        assert expired.status_code == 401  # the old access token is refused as expired ...
        reply = await http.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": owner, "client_secret": client_secret_of(owner)},
        )
        assert reply.status_code == 200, reply.text  # ... and the refresh token still works: no sign-in
        fresh = reply.json()
        assert fresh["access_token"] != access and fresh["refresh_token"] != refresh and fresh["expires_in"] == 3600
        assert (await http.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {fresh['access_token']}"}, json=INITIALIZE)).status_code == 200
    after = [m for m in launch.messages()[len(before):]]
    expired_at = next(i for i, m in enumerate(after) if m == f"access outcome=expired client=0a1b2c3d")
    refreshed_at = next(i for i, m in enumerate(after) if m.startswith("token outcome=refreshed client=0a1b2c3d family="))
    assert expired_at < refreshed_at  # the expiry is logged before the refresh
    assert not any(m.startswith("authorize outcome=") for m in after)  # no consent page was involved
    everything = " ".join(launch.messages())
    for secret in (access, refresh, fresh["access_token"], fresh["refresh_token"], client_secret_of(owner)):
        assert secret not in everything  # nothing of it reached the journal
    assert json.loads((launch.state_dir / STATE_FILE).read_text())["version"] == 2  # and the state is version 2 from here on


# --------------------------------------------------------------------------
# The region and the redirect allowlist
# --------------------------------------------------------------------------


def test_the_start_logs_the_default_api_host_and_no_extra_redirect_domains(launch):
    launch.main()
    assert [m for m in launch.messages() if m.startswith("gorelo-mcp settings: ")] == [
        "gorelo-mcp settings: api_host=api.usw.gorelo.io extra_redirect_domains=none"
    ]
    assert [s.base_url for s in launch.built] == ["https://api.usw.gorelo.io/v1"]
    assert launch.providers[0].allowed_redirect_domains == ["claude.ai", "claude.com", "localhost"]


def test_the_region_and_the_extra_redirect_domains_reach_the_server_the_provider_and_the_log(launch, monkeypatch):
    monkeypatch.setenv("GORELO_BASE_URL", "https://api.aue.gorelo.io/")
    monkeypatch.setenv("MCP_EXTRA_REDIRECT_DOMAINS", "Global.Consent.Azure-APIM.net, example.org")
    launch.main()
    assert launch.errors() == [] and launch.served
    assert [s.base_url for s in launch.built] == ["https://api.aue.gorelo.io/v1"]
    assert launch.providers[0].allowed_redirect_domains == [
        "claude.ai", "claude.com", "localhost", "global.consent.azure-apim.net", "example.org"
    ]
    assert "gorelo-mcp settings: api_host=api.aue.gorelo.io extra_redirect_domains=global.consent.azure-apim.net,example.org" in launch.messages()
    everything = " ".join(launch.messages())
    assert "key-not-real" not in everything and "a-test-password-not-real" not in everything


@pytest.mark.parametrize(
    "name, value, fragment",
    [
        ("GORELO_BASE_URL", "http://api.aue.gorelo.io", "GORELO_BASE_URL must start with https://"),
        ("GORELO_BASE_URL", "https://api.aue.gorelo.io.evil.example", "GORELO_BASE_URL must name a host under gorelo.io"),
        ("MCP_EXTRA_REDIRECT_DOMAINS", "https://global.consent.azure-apim.net/redirect/x", "MCP_EXTRA_REDIRECT_DOMAINS entry"),
        ("MCP_EXTRA_REDIRECT_DOMAINS", "localhost", "must not be localhost"),
    ],
)
def test_main_refuses_to_start_on_a_bad_region_or_redirect_domain_before_it_builds_anything(launch, monkeypatch, name, value, fragment):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    assert launch.served == [] and launch.providers == [] and launch.built == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and fragment in message
    assert not launch.state_dir.exists()  # the OAuth state directory was not even touched


@pytest.mark.parametrize(
    "value, fragment",
    [
        ("https://mcp.example.test/mcp", "PUBLIC_BASE_URL must not end in /mcp"),
        ("http://mcp.example.test", "PUBLIC_BASE_URL must start with https://"),
    ],
)
def test_main_refuses_a_public_base_url_that_would_break_the_sign_in_with_one_line_not_a_traceback(launch, monkeypatch, value, fragment):
    # /mcp: the OAuth endpoints would answer 404 and claude.ai could never sign in; http: the OAuth library raises ValueError
    # inside run(). Both are caught in the settings, before any provider or server is built.
    monkeypatch.setenv("PUBLIC_BASE_URL", value)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    assert launch.served == [] and launch.providers == [] and launch.built == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and fragment in message
    assert value not in message  # the address is never echoed (it may hold a password)
    assert not launch.state_dir.exists()


def registration(redirect):
    return {
        "redirect_uris": [redirect], "client_name": "Copilot Studio", "token_endpoint_auth_method": "client_secret_post",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    }


@pytest.mark.anyio
async def test_a_registration_on_the_extra_domain_is_accepted_and_every_other_redirect_is_still_refused(launch, monkeypatch):
    monkeypatch.setenv("MCP_EXTRA_REDIRECT_DOMAINS", "global.consent.azure-apim.net")
    launch.main()
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        accepted = await http.post("/register", json=registration("https://global.consent.azure-apim.net/redirect/my-connector"))
        assert accepted.status_code == 201, accepted.text
        for refused in ("https://evil.example/callback", "http://global.consent.azure-apim.net/redirect/x", "https://azure-apim.net/redirect/x"):
            reply = await http.post("/register", json=registration(refused))
            assert reply.status_code == 400 and reply.json()["error"] == "invalid_redirect_uri", refused
    messages = launch.messages()
    assert any(m.startswith("register outcome=registered") for m in messages)
    assert any("register outcome=refused reason=redirect_not_allowed redirect=azure-apim.net" in m for m in messages)
    assert any("register outcome=refused reason=redirect_not_https redirect=global.consent.azure-apim.net" in m for m in messages)


@pytest.mark.anyio
async def test_without_the_variable_the_power_platform_redirect_is_refused_and_the_journal_names_the_host(launch):
    launch.main()
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        reply = await http.post("/register", json=registration("https://global.consent.azure-apim.net/redirect/my-connector"))
    assert reply.status_code == 400 and reply.json()["error"] == "invalid_redirect_uri"
    assert any("register outcome=refused reason=redirect_not_allowed redirect=global.consent.azure-apim.net" in m for m in launch.messages())


# --------------------------------------------------------------------------
# The gated tools: GORELO_ENABLE_DESTRUCTIVE as a switch per tool
# --------------------------------------------------------------------------

FIVE_GATED = (
    "delete_ticket_comment,delete_invoice,delete_uptime_check,"
    "remove_document_related_item,delete_time_entry"
)


def ready_lines(launch):
    return [m for m in launch.messages() if m.startswith("gorelo-mcp ready: ")]


def gated_lines(launch):
    return [m for m in launch.messages() if m.startswith("gorelo-mcp gated tools: ")]


def test_the_start_logs_that_no_gated_tool_is_registered_by_default(launch):
    launch.main()
    assert gated_lines(launch) == ["gorelo-mcp gated tools: none"]
    (ready,) = ready_lines(launch)
    assert " destructive=False " in ready


def test_the_start_logs_every_gated_tool_of_the_enabled_toolsets_for_the_word_one(launch, monkeypatch):
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", "1")
    monkeypatch.setenv("GORELO_TOOLSETS", "core,tickets,time")
    launch.main()
    # core gained three gated tools in 1.5.0 (delete_asset_type, delete_client_domain, delete_client_location) and one in 1.5.2 (delete_contact)
    assert gated_lines(launch) == [
        "gorelo-mcp gated tools: delete_asset_type,delete_client_domain,delete_client_location,delete_contact,delete_ticket_comment,delete_time_entry"
    ]


def test_the_start_logs_the_listed_gated_tools_sorted_and_keeps_the_ready_line_shape(launch, monkeypatch):
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", " Delete_Time_Entry , delete_item,delete_time_entry ")
    monkeypatch.setenv("GORELO_TOOLSETS", "core,tickets,time,billing,uptime")
    launch.main()
    assert launch.errors() == [] and launch.served
    assert gated_lines(launch) == ["gorelo-mcp gated tools: delete_item,delete_time_entry"]
    (ready,) = ready_lines(launch)
    assert re.fullmatch(rf"gorelo-mcp ready: version={re.escape(VERSION)} toolsets=billing,core,tickets,time,uptime skills=\d+ destructive=True tools=\d+", ready)
    (built,) = launch.built
    assert built.destructive is True and built.destructive_tools == frozenset({"delete_item", "delete_time_entry"})


@pytest.mark.anyio
async def test_the_server_main_builds_has_exactly_the_listed_gated_tools(launch, monkeypatch):
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", "delete_item,delete_time_entry")
    monkeypatch.setenv("GORELO_TOOLSETS", "all")
    launch.main()
    async with Client(launch.servers[-1]) as session:
        names = {tool.name for tool in await session.list_tools()}
    gated = {spec.name for spec in REGISTRY.specs if spec.kind == "destructive"}
    assert names & gated == {"delete_item", "delete_time_entry"}


def test_a_list_of_five_gated_tools_starts_and_is_logged_in_full(launch, monkeypatch):
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", FIVE_GATED)
    monkeypatch.setenv("GORELO_TOOLSETS", "all")
    launch.main()
    assert launch.errors() == []
    assert gated_lines(launch) == ["gorelo-mcp gated tools: " + ",".join(sorted(FIVE_GATED.split(",")))]


HELD_PAIR = ("create_contract", "update_contract")
HELD_LINE = "gorelo-mcp held tools ignored: create_contract, update_contract (held back until Gorelo releases them)"


def _start_with_list(launch, monkeypatch, listed):
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", ",".join(listed))
    monkeypatch.setenv("GORELO_TOOLSETS", "all")
    launch.main()
    assert launch.errors() == [] and launch.served
    (ready,) = ready_lines(launch)
    return ready


def test_a_list_with_every_gated_name_starts_with_no_held_line_since_nothing_is_held_back(launch, monkeypatch):
    # 1.5.3 released the contract writes: HELD_TOOLS is empty, so the 18 declared gated names (the production list of that release) all register
    declared = sorted(spec.name for spec in REGISTRY.specs if spec.kind == "destructive")
    assert len(declared) == 18 and {"create_contract", "update_contract", "delete_contact"} <= set(declared)
    ready = _start_with_list(launch, monkeypatch, declared)
    assert ready.endswith(" destructive=True tools=169")  # 151 regular tools and the 18 gated ones
    assert gated_lines(launch) == ["gorelo-mcp gated tools: " + ",".join(declared)]
    assert [m for m in launch.messages() if "held" in m] == []  # an empty held set logs nothing


def test_the_gated_list_of_1_5_0_still_starts_cleanly_and_registers_17(launch, monkeypatch):
    # the production .env of 1.5.0 and 1.5.1 listed 17 names (no delete_contact, the two contract writes in)
    declared = sorted(spec.name for spec in REGISTRY.specs if spec.kind == "destructive")
    listed = [name for name in declared if name != "delete_contact"]
    assert len(listed) == 17
    ready = _start_with_list(launch, monkeypatch, listed)
    assert ready.endswith(" destructive=True tools=168")  # 151 regular tools and the 17 gated ones listed
    assert [m for m in launch.messages() if "held" in m] == []


def test_the_gated_list_of_1_5_2_starts_cleanly_registers_161_and_logs_no_held_line(launch, monkeypatch):
    # the production .env since the 1.5.2 deploy: 16 names, delete_contact in and the two contract writes out (the 1.5.3 code registers
    # the two only when the list names them)
    declared = sorted(spec.name for spec in REGISTRY.specs if spec.kind == "destructive")
    listed = [name for name in declared if name not in ("create_contract", "update_contract")]
    assert len(listed) == 16 and "delete_contact" in listed
    ready = _start_with_list(launch, monkeypatch, listed)
    assert ready.endswith(" destructive=True tools=167")  # 151 regular tools and the 16 gated ones listed
    assert gated_lines(launch) == ["gorelo-mcp gated tools: " + ",".join(listed)]
    assert [m for m in launch.messages() if "held" in m] == []


def _held_list_start(launch, monkeypatch, listed):
    monkeypatch.setattr(common, "HELD_TOOLS", frozenset(HELD_PAIR))  # the mechanism: put the two names into the held set again
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", ",".join(listed))
    monkeypatch.setenv("GORELO_TOOLSETS", "all")
    launch.main()
    assert launch.errors() == [] and launch.served
    messages = launch.messages()
    assert messages.count(HELD_LINE) == 1
    kept = [name for name in listed if name not in HELD_PAIR]
    assert gated_lines(launch) == ["gorelo-mcp gated tools: " + ",".join(kept)]
    (ready,) = ready_lines(launch)
    assert messages.index(gated_lines(launch)[0]) < messages.index(HELD_LINE) < messages.index(ready)
    return ready


def test_a_list_with_held_names_starts_with_one_warning_between_the_gated_and_ready_lines(launch, monkeypatch):
    declared = sorted(spec.name for spec in REGISTRY.specs if spec.kind == "destructive")
    listed = [name for name in declared if name != "delete_contact"]
    ready = _held_list_start(launch, monkeypatch, listed)
    assert ready.endswith(" destructive=True tools=166")  # 151 regular tools and the 15 gated ones the list names that are not held


def test_a_held_set_with_a_list_that_names_delete_contact_registers_it_next_to_the_other_gated_tools(launch, monkeypatch):
    declared = sorted(spec.name for spec in REGISTRY.specs if spec.kind == "destructive")
    ready = _held_list_start(launch, monkeypatch, declared)
    assert ready.endswith(" destructive=True tools=167")  # 151 regular tools and the 16 gated ones that are not held
    assert "delete_contact" in gated_lines(launch)[0].split(": ", 1)[1].split(",")


@pytest.mark.parametrize(
    "toolsets, destructive, fragments",
    [
        ("all", "delete_itm", ["GORELO_ENABLE_DESTRUCTIVE cannot be honored", "'delete_itm' (no tool has this name)", "delete_item"]),
        ("all", "truee", ["'truee' (no tool has this name)", "Write 1 for all of them"]),
        ("all", "update_client", ["'update_client' (not a gated tool"]),
        ("core,tickets", "delete_item", ["'delete_item' (a gated tool of the toolset 'billing', which GORELO_TOOLSETS does not enable)", "delete_ticket_comment"]),
        ("all", "1,delete_item", ["GORELO_ENABLE_DESTRUCTIVE mixes the word '1' with other items"]),
        ("all", "delete_item delete_time_entry", ["GORELO_ENABLE_DESTRUCTIVE has item(s) that cannot be tool names"]),
    ],
    ids=["unknown name", "mistyped word", "not a gated tool", "toolset not enabled", "word and names", "no comma"],
)
def test_main_refuses_to_start_on_a_gated_list_the_tools_cannot_honor_before_it_builds_anything(launch, monkeypatch, toolsets, destructive, fragments):
    monkeypatch.setenv("GORELO_TOOLSETS", toolsets)
    monkeypatch.setenv("GORELO_ENABLE_DESTRUCTIVE", destructive)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    assert launch.served == [] and launch.providers == [] and launch.built == []
    (message,) = launch.errors()
    assert message.endswith("; refusing to start")
    for fragment in fragments:
        assert fragment in message, fragment
    assert gated_lines(launch) == [] and ready_lines(launch) == []
    assert not launch.state_dir.exists()  # the OAuth state directory was not even touched


# --------------------------------------------------------------------------
# Only those refusals
# --------------------------------------------------------------------------


@pytest.mark.parametrize("error", [RuntimeError("boom"), ValueError("bad"), OSError(5, "disk")], ids=lambda e: type(e).__name__)
def test_any_other_failure_is_not_turned_into_a_refusal(launch, monkeypatch, error):
    def explode(self, mcp_path=None):
        raise error

    monkeypatch.setattr(personal_auth.PersonalAuthProvider, "get_routes", explode)
    with pytest.raises(type(error)):
        launch.main()
    assert not any("refusing to start" in m for m in launch.messages())  # a traceback, not a tidy refusal


def test_the_provider_is_built_with_the_four_arguments_main_passes(monkeypatch, tmp_path):
    seen = {}

    class Spy:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    class Server:
        def run(self, **kwargs):
            seen["run"] = kwargs

    monkeypatch.setattr(  # main() swaps it
        fastmcp_http, "FastMCPStreamableHTTPSessionManager", fastmcp_http.FastMCPStreamableHTTPSessionManager
    )
    monkeypatch.setattr(fastmcp.settings, "check_for_updates", fastmcp.settings.check_for_updates)
    monkeypatch.setattr(main_module, "APP_DIR", tmp_path)
    monkeypatch.setattr(main_module, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(main_module.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(main_module, "install_log_value_filter", lambda *a, **k: None)
    monkeypatch.setattr(main_module, "PersonalAuthProvider", Spy)
    monkeypatch.setattr(main_module, "build_server", lambda settings, **kwargs: Server())
    monkeypatch.setenv("GORELO_API_KEY", "key-not-real")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://mcp.example.test")
    monkeypatch.setenv("MCP_AUTH_PASSWORD", "a-test-password-not-real")
    for name in ("GORELO_BASE_URL", "MCP_EXTRA_REDIRECT_DOMAINS"):
        monkeypatch.delenv(name, raising=False)
    main_module.main()
    assert set(seen) - {"run"} == {"base_url", "password", "state_dir", "allowed_redirect_domains"}  # the four arguments main() passes
    assert seen["allowed_redirect_domains"] == ["claude.ai", "claude.com", "localhost"]
    assert seen["state_dir"] == str(tmp_path / ".oauth-state")


def test_main_py_and_this_file_hold_no_em_or_en_dash():
    for path in (REPO_ROOT / "main.py", Path(__file__)):
        text = path.read_text(encoding="utf-8")
        assert EM_DASH not in text and EN_DASH not in text, path.name


# --------------------------------------------------------------------------
# No request to pypi.org at start, and idle MCP sessions are freed and the body of /mcp is capped
# --------------------------------------------------------------------------


def test_a_start_turns_the_fastmcp_update_check_off_so_no_request_goes_to_pypi(launch, monkeypatch):
    from fastmcp.utilities import version_check

    fetched = []
    monkeypatch.setattr(version_check, "_fetch_latest_version", lambda *a, **k: fetched.append(a) or "99.0.0")
    monkeypatch.setattr(version_check, "_read_cache", lambda *a, **k: (None, 0))
    monkeypatch.setattr(fastmcp.settings, "check_for_updates", "stable")  # what the process would have without main()
    assert version_check.check_for_newer_version() == "99.0.0" and fetched  # the check does reach out when it is on
    fetched.clear()
    launch.main()
    assert fastmcp.settings.check_for_updates == "off"
    assert version_check.check_for_newer_version() is None and fetched == []  # the banner's check now asks nobody


@pytest.mark.anyio
async def test_the_session_manager_gets_an_idle_timeout_in_stateful_mode_only(launch, monkeypatch):
    launch.main()
    created = []
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Spy(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Spy)  # to see the managers the apps build
    server = launch.servers[-1]
    app = server.http_app()  # what run() builds
    async with app.router.lifespan_context(app):
        pass
    stateful = created[-1]
    assert stateful.session_idle_timeout == oauth_guard.SESSION_IDLE_TIMEOUT_SECONDS and stateful.stateless is False
    assert stateful.max_request_body_size == oauth_guard.MCP_MAX_REQUEST_BODY_BYTES
    app = server.http_app(stateless_http=True)
    async with app.router.lifespan_context(app):
        pass
    stateless = created[-1]
    assert stateless.stateless is True
    assert stateless.session_idle_timeout == oauth_guard.SESSION_IDLE_TIMEOUT_SECONDS  # passed, and unused: a stateless manager tracks no session
    assert stateless.max_request_body_size == oauth_guard.MCP_MAX_REQUEST_BODY_BYTES
    assert 0 < oauth_guard.SESSION_IDLE_TIMEOUT_SECONDS <= 24 * 3600
    oauth_guard.limit_idle_sessions(1, 1000)  # a second call sets new limits for the apps built after it
    app = server.http_app()
    async with app.router.lifespan_context(app):
        pass
    second = created[-1]
    assert second.session_idle_timeout == 1 and second.max_request_body_size == 1000
    assert second.asgi_app.max_body_size == 1000


def test_the_limits_are_not_the_default_ones_of_mcp(launch):
    from mcp.server.streamable_http_manager import DEFAULT_SESSION_IDLE_TIMEOUT
    from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE

    # mcp 2.4 would free a session after 30 minutes and refuse a body over 4 MiB; this server keeps 6 hours and 16 MiB on purpose
    assert oauth_guard.SESSION_IDLE_TIMEOUT_SECONDS > DEFAULT_SESSION_IDLE_TIMEOUT
    assert oauth_guard.MCP_MAX_REQUEST_BODY_BYTES == 16 * 1024 * 1024 > DEFAULT_MAX_REQUEST_BODY_SIZE


def test_the_body_limit_of_mcp_fits_the_largest_attachment_with_margin():
    from tools.attachments import MAX_UPLOAD_BYTES

    base64_size = 4 * ((MAX_UPLOAD_BYTES + 2) // 3)  # the longest content_base64 the tool accepts, as characters
    envelope_room = 64 * 1024  # the rest of the JSON-RPC call: method, tool name, ticket_id, file_name, content_type, ...
    assert oauth_guard.MCP_MAX_REQUEST_BODY_BYTES >= base64_size + envelope_room
    assert oauth_guard.MCP_MAX_REQUEST_BODY_BYTES >= base64_size + 1024 * 1024  # and a margin of at least 1 MiB on top of that
    assert oauth_guard.MCP_MAX_REQUEST_BODY_BYTES > oauth_guard.MAX_BODY_BYTES  # not the 16 KiB of the login endpoints


def test_a_start_refuses_when_fastmcp_no_longer_has_the_session_manager_class(launch, monkeypatch):
    monkeypatch.delattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager")
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    assert any("FastMCPStreamableHTTPSessionManager" in m and m.endswith("refusing to start") for m in launch.errors())


def test_a_start_refuses_when_the_manager_class_is_not_built_on_mcps_session_manager(launch, monkeypatch):
    class Old:
        def __init__(self, app, event_store=None):
            pass

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Old)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    assert any("built on mcp's session manager" in m and m.endswith("refusing to start") for m in launch.errors())


@pytest.mark.parametrize("missing", ["session_idle_timeout", "max_request_body_size"])
def test_a_start_refuses_when_the_mcp_manager_lacks_an_attribute_the_limits_need(launch, monkeypatch, missing):
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Odd(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            delattr(self, missing)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Odd)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    assert any(
        f"has no {missing}" in m and "idle sessions would pile up" in m and m.endswith("refusing to start") for m in launch.errors()
    )


def test_a_start_refuses_when_the_mcp_manager_no_longer_wraps_its_handler_in_the_body_limit(launch, monkeypatch):
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Unwrapped(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.asgi_app = self._handle_request

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Unwrapped)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    assert any("no longer wraps its handler in RequestBodyLimitMiddleware" in m and m.endswith("refusing to start") for m in launch.errors())


def test_a_start_refuses_when_mcp_puts_another_layer_inside_its_body_limit(launch, monkeypatch):
    from mcp.server.transport_security import RequestBodyLimitMiddleware

    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Layered(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            inner = self._handle_request

            async def extra_layer(scope, receive, send):
                await inner(scope, receive, send)

            self.asgi_app = RequestBodyLimitMiddleware(extra_layer, self.max_request_body_size)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Layered)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1 and launch.served == []
    assert any("something else between RequestBodyLimitMiddleware and its handler" in m and m.endswith("refusing to start") for m in launch.errors())


@pytest.mark.anyio
async def test_the_limit_is_set_on_mcps_own_middleware_instance_which_keeps_what_it_wraps(launch, monkeypatch):
    from mcp.server.transport_security import RequestBodyLimitMiddleware

    launch.main()
    created = []
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Spy(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Spy)
    app = launch.servers[-1].http_app()
    async with app.router.lifespan_context(app):
        manager = created[-1]
        assert isinstance(manager.asgi_app, RequestBodyLimitMiddleware)
        assert manager.asgi_app.max_body_size == oauth_guard.MCP_MAX_REQUEST_BODY_BYTES
        assert manager.asgi_app.app == manager._handle_request  # nothing between the limit and the handler


@pytest.mark.anyio
@pytest.mark.parametrize("dropped", ["session_idle_timeout", "max_request_body_size"])
async def test_an_app_whose_manager_was_built_without_the_limits_refuses_to_start(launch, monkeypatch, dropped):
    # The gate's proof on the manager the running app really built: a FastMCP that stops passing one of the two arguments
    # leaves mcp's defaults (30 minutes, 4 MiB) and the app's startup ends in GateError instead of serving with them.
    launch.main()
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Forgetful(base):
        def __init__(self, *args, **kwargs):
            kwargs.pop(dropped, None)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Forgetful)
    app = launch.servers[-1].http_app()
    with pytest.raises(oauth_guard.GateError):
        async with app.router.lifespan_context(app):
            pass
    with pytest.raises(oauth_guard.GateError):  # uvicorn ends a failed startup with sys.exit(3): main() maps it with this record
        oauth_guard.raise_startup_failure()
    oauth_guard._startup_failure = None  # this test recorded it on purpose; nothing is left for the next one (the autouse fixture checks)


def test_a_fastmcp_whose_http_app_no_longer_takes_the_limit_arguments_is_refused(monkeypatch):
    from fastmcp.server.mixins.transport import TransportMixin

    def http_app(self, path=None, middleware=None):  # no session_idle_timeout, no max_request_body_size
        raise AssertionError("never called")

    monkeypatch.setattr(TransportMixin, "http_app", http_app)
    with pytest.raises(oauth_guard.GateError) as info:
        oauth_guard.limit_idle_sessions(60, 1000)
    assert "no longer takes" in str(info.value) and "max_request_body_size" in str(info.value)


@pytest.mark.parametrize("seconds, size", [(0, 1000), (-1, 1000), (float("nan"), 1000), (float("inf"), 1000), (5, 0), (5, -1)])
def test_a_limit_that_is_not_a_positive_number_is_refused(seconds, size):
    with pytest.raises(oauth_guard.GateError):
        oauth_guard.limit_idle_sessions(seconds, size)


@pytest.mark.anyio
async def test_an_idle_session_is_freed_and_activity_keeps_it_alive(launch, monkeypatch):
    import anyio

    monkeypatch.setattr(oauth_guard, "SESSION_IDLE_TIMEOUT_SECONDS", 1.0)
    document = version_1_document()
    access = next(iter(document["access_tokens"]))
    put_state(launch.state_dir, json.dumps(document, indent=2).encode())
    launch.main()
    created = []
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Spy(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Spy)  # to see the manager the app builds
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {access}"}
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        opened = await http.post("/mcp", headers=headers, json=INITIALIZE)
        assert opened.status_code == 200
        session = {**headers, "mcp-session-id": opened.headers["mcp-session-id"]}
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        await http.post("/mcp", headers=session, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        manager = created[-1]
        assert manager.session_idle_timeout == 1.0 and len(manager._server_instances) == 1
        for _ in range(2):  # each request pushes the deadline back: the session outlives its first second
            await anyio.sleep(0.6)
            assert (await http.post("/mcp", headers=session, json=ping)).status_code == 200
        await anyio.sleep(2.0)  # no request for twice the timeout
        assert manager._server_instances == {}  # freed, not kept for the life of the process
        gone = await http.post("/mcp", headers=session, json=ping)
        assert gone.status_code == 404  # the client is told to start a new session, as after a restart
        again = await http.post("/mcp", headers=headers, json=INITIALIZE)
        assert again.status_code == 200 and again.headers["mcp-session-id"] != opened.headers["mcp-session-id"]


@pytest.mark.anyio
async def test_a_body_at_the_limit_reaches_the_mcp_handler_and_one_byte_more_gets_413(launch):
    document = version_1_document()
    access = next(iter(document["access_tokens"]))
    put_state(launch.state_dir, json.dumps(document, indent=2).encode())
    launch.main()
    reached = []
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Spy(base):
        async def _handle_request(self, scope, receive, send):
            reached.append(scope["path"])
            await super()._handle_request(scope, receive, send)

    cap = oauth_guard.MCP_MAX_REQUEST_BODY_BYTES
    prefix = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"'
    suffix = b'"}}'

    def body_of(size: int) -> bytes:
        return prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix

    headers = {**MCP_HEADERS, "Authorization": f"Bearer {access}"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Spy)
        app, http = await http_get_app(launch.servers[-1])
        async with app.router.lifespan_context(app), http:
            inside = await http.post("/mcp", headers=headers, content=body_of(cap))
            assert len(body_of(cap)) == cap
            assert inside.status_code != 413 and reached == ["/mcp"]  # past the cap: mcp's own handler answered
            over = await http.post("/mcp", headers=headers, content=body_of(cap + 1))
            assert over.status_code == 413 and reached == ["/mcp"]  # refused before the handler
            # a body of the size of the largest attachment, which mcp 1.30's own default of 4 MiB would have refused
            from tools.attachments import MAX_UPLOAD_BYTES

            attachment = await http.post("/mcp", headers=headers, content=body_of(4 * ((MAX_UPLOAD_BYTES + 2) // 3) + 1000))
            assert attachment.status_code != 413 and reached == ["/mcp", "/mcp"]


# --------------------------------------------------------------------------
# Both protocol eras through the app main() builds: 2025-11-25 and older (sessions) and 2026-07-28 (no session)
# --------------------------------------------------------------------------

MODERN_VERSION = "2026-07-28"
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
}
MODERN_LIST = {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {"_meta": MODERN_META}}


def modern_headers(extra=None):
    return {**MCP_HEADERS, "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tools/list", **(extra or {})}


@pytest.mark.anyio
async def test_a_2026_07_28_request_needs_the_token_opens_no_session_and_a_2025_11_25_client_still_gets_one(launch, monkeypatch):
    document = version_1_document()
    access = next(iter(document["access_tokens"]))
    put_state(launch.state_dir, json.dumps(document, indent=2).encode())
    launch.main()
    created = []
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Spy(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Spy)
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        sessions = created[-1]._server_instances
        refused = await http.post("/mcp", headers=modern_headers(), json=MODERN_LIST)
        assert refused.status_code == 401  # the bearer check sits in front of both eras
        wrong = await http.post("/mcp", headers=modern_headers({"Authorization": "Bearer pat_not-a-token"}), json=MODERN_LIST)
        assert wrong.status_code == 401
        modern = await http.post("/mcp", headers=modern_headers({"Authorization": f"Bearer {access}"}), json=MODERN_LIST)
        assert modern.status_code == 200 and "mcp-session-id" not in modern.headers  # self-contained: no session id at all
        assert "tools" in modern.json()["result"] and sessions == {}  # nothing to free later: the idle limit has nothing to act on
        legacy = await http.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {access}"},
            json={**INITIALIZE, "params": {**INITIALIZE["params"], "protocolVersion": "2025-11-25"}},
        )
        assert legacy.status_code == 200 and legacy.headers.get("mcp-session-id")  # a handshake client still gets its session
        assert list(sessions) == [legacy.headers["mcp-session-id"]]  # and that one is what the 6 hour idle limit frees
        assert legacy.json()["result"]["protocolVersion"] == "2025-11-25"


@pytest.mark.anyio
async def test_the_body_limit_covers_a_2026_07_28_request_too(launch):
    document = version_1_document()
    access = next(iter(document["access_tokens"]))
    put_state(launch.state_dir, json.dumps(document, indent=2).encode())
    launch.main()
    cap = oauth_guard.MCP_MAX_REQUEST_BODY_BYTES
    app, http = await http_get_app(launch.servers[-1])
    async with app.router.lifespan_context(app), http:
        headers = modern_headers({"Authorization": f"Bearer {access}"})
        over = await http.post("/mcp", headers=headers, content=b"x" * (cap + 1))
        assert over.status_code == 413  # refused by mcp's middleware before either era's handler reads it
        under = await http.post("/mcp", headers=headers, content=b"x" * 1000)
        assert under.status_code != 413


# --------------------------------------------------------------------------
# The real run() path, with uvicorn's serve stubbed (no socket), and uvicorn's real startup (loopback only)
# --------------------------------------------------------------------------

PUBLIC_HOST = "mcp.example.test"  # what cloudflared forwards: the public host name, never a loopback address


def serve_through_real_run(launch, monkeypatch, *, drop_server_class=False):
    """Run main() with the real build_server and the real FastMCP.run (transport http, the keyword arguments main passes) and
    uvicorn's serve() replaced by a stub that does what uvicorn does with the app, without a socket: it loads the config,
    drives the app's lifespan with uvicorn's own lifespan class and then sends two requests through the loaded app, each with
    a public Host header. Returns the facts the stub collected; `facts["served"]` is False if serve() was never reached."""
    import uvicorn

    monkeypatch.setattr(main_module, "build_server", real_build_server)
    if drop_server_class:
        monkeypatch.setattr(
            main_module, "build_server",
            lambda settings, **kwargs: real_build_server(settings, **{k: v for k, v in kwargs.items() if k != "server_class"}),
        )
    managers: list = []
    checked: list = []
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Spy(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            managers.append(self)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Spy)
    real_check = oauth_guard._check_manager

    def recording_check(manager, *args):
        checked.append(manager)
        return real_check(manager, *args)

    monkeypatch.setattr(oauth_guard, "_check_manager", recording_check)
    facts: dict = {"served": False}

    async def stub_serve(self, sockets=None):
        facts["served"] = True
        facts["sockets"] = sockets
        config = self.config
        config.load()
        app = config.app
        facts["app"] = app
        built_before = len(managers)
        lifespan = config.lifespan_class(config)  # uvicorn's own driver of the app's lifespan
        await lifespan.startup()
        try:
            facts["startup_failed"] = lifespan.should_exit
            mine = managers[built_before:]
            facts["manager"] = mine[-1] if mine else None
            facts["checked_on_manager"] = bool(mine) and any(item is mine[-1] for item in checked)
            facts["user_middleware"] = [item.cls.__name__ for item in app.user_middleware]
            transport = httpx.ASGITransport(app=config.loaded_app, client=VISITOR)
            async with httpx.AsyncClient(transport=transport, base_url=f"http://{config.host}:{config.port}") as http:
                # the connection is to the loopback bind (scope["server"], as uvicorn sets it); the Host header is the public name
                headers = {"Host": PUBLIC_HOST}
                metadata = await http.get("/.well-known/oauth-authorization-server", headers=headers)
                mcp = await http.post("/mcp", headers={**MCP_HEADERS, **headers}, json=INITIALIZE)
            facts["metadata_status"], facts["mcp_status"] = metadata.status_code, mcp.status_code
            chain, node = [], getattr(app, "middleware_stack", None)
            while node is not None and len(chain) < 40:
                chain.append(type(node).__name__)
                node = getattr(node, "app", None)
            facts["middleware_stack"] = chain
        finally:
            await lifespan.shutdown()

    monkeypatch.setattr(uvicorn.Server, "serve", stub_serve)
    launch.main()
    return facts


def serving_problems(facts) -> list[str]:
    """What is wrong with the app that the real run() handed to uvicorn, as words; [] when it is what main() must serve."""
    problems = []
    if not facts.get("served"):
        return ["serve was never reached"]
    manager = facts.get("manager")
    if facts.get("startup_failed"):
        problems.append("the lifespan startup failed")
    if manager is None:
        return [*problems, "no session manager was built"]
    if manager.session_idle_timeout != 6 * 60 * 60:
        problems.append(f"idle limit is {manager.session_idle_timeout}")
    if manager.max_request_body_size != 16 * 1024 * 1024 or manager.asgi_app.max_body_size != 16 * 1024 * 1024:
        problems.append(f"body limit is {manager.max_request_body_size}")
    if not facts["checked_on_manager"]:
        problems.append("the guard wrapper did not check the manager that was built")
    if getattr(facts["app"].router.lifespan_context, "__module__", None) != "oauth_guard":
        problems.append("the app's lifespan is not the guard wrapper")
    guards = [name for name in (*facts["user_middleware"], *facts["middleware_stack"]) if "HostOrigin" in name]
    if guards:
        problems.append(f"host or origin guard present: {guards}")
    if facts["metadata_status"] != 200:
        problems.append(f"the well-known metadata with a public Host answered {facts['metadata_status']}")
    if facts["mcp_status"] != 401:
        problems.append(f"an unauthenticated /mcp with a public Host answered {facts['mcp_status']}")
    return problems


def test_the_app_the_real_run_hands_to_uvicorn_has_the_limits_the_guard_and_no_host_guard(launch, monkeypatch):
    facts = serve_through_real_run(launch, monkeypatch)
    assert serving_problems(facts) == []
    assert facts["metadata_status"] != 421 and facts["mcp_status"] != 421  # a public Host is served, not refused
    assert launch.errors() == []


def test_the_run_path_check_fails_when_the_http_app_override_is_removed(launch, monkeypatch):
    # the control for the test above: with FastMCP's own http_app (no override), run() builds the app with mcp's defaults
    monkeypatch.setattr(oauth_guard.LimitedFastMCP, "http_app", fastmcp.FastMCP.http_app)
    facts = serve_through_real_run(launch, monkeypatch)
    problems = serving_problems(facts)
    assert any(p.startswith("idle limit") for p in problems) and any(p.startswith("body limit") for p in problems)
    assert "the guard wrapper did not check the manager that was built" in problems


def test_the_run_path_check_fails_when_the_host_guard_keyword_is_dropped(launch, monkeypatch):
    # the control for the host decision: without host_origin_protection=False FastMCP guards a loopback bind and a public Host gets 421
    real_run = fastmcp.FastMCP.run

    def run_without_the_keyword(self, *args, **kwargs):
        kwargs.pop("host_origin_protection", None)
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(oauth_guard.LimitedFastMCP, "run", run_without_the_keyword)
    problems = serving_problems(serve_through_real_run(launch, monkeypatch))
    assert any(p.startswith("host or origin guard present") for p in problems)
    assert "the well-known metadata with a public Host answered 421" in problems


def test_a_start_through_main_with_a_plain_fastmcp_is_refused_and_serves_nothing(launch, monkeypatch):
    # build_server given no server_class builds a plain FastMCP: no limits, no check of them. main() refuses it before run().
    with pytest.raises(SystemExit) as info:
        serve_through_real_run(launch, monkeypatch, drop_server_class=True)
    assert info.value.code == 1
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and "LimitedFastMCP" in message


def test_require_limited_server_accepts_the_limited_class_and_objects_that_cannot_serve_http_and_refuses_a_plain_one(launch):
    limited = real_build_server(Settings.from_env(os.environ), server_class=oauth_guard.LimitedFastMCP)
    assert oauth_guard.require_limited_server(limited) is limited
    plain = real_build_server(Settings.from_env(os.environ))
    assert type(plain) is fastmcp.FastMCP
    with pytest.raises(oauth_guard.GateError, match="LimitedFastMCP"):
        oauth_guard.require_limited_server(plain)
    stand_in = types.SimpleNamespace(run=lambda **kwargs: None)  # no http_app: it cannot serve HTTP
    assert oauth_guard.require_limited_server(stand_in) is stand_in


class _NoRoutes:
    """An HTTP app as guard_http_app sees it, with a lifespan but no route that holds a session manager."""

    routes: list = []

    class router:  # noqa: N801
        lifespan_context = staticmethod(lambda app: None)


@pytest.mark.parametrize("transport", ["http", "streamable-http"])
def test_an_http_app_without_a_session_manager_is_refused_for_the_http_transports(transport):
    with pytest.raises(oauth_guard.GateError, match="no route with a session manager"):
        oauth_guard.guard_http_app(_NoRoutes(), 60, 1000, transport=transport)
    with pytest.raises(oauth_guard.GateError):  # the default transport is http
        oauth_guard.guard_http_app(_NoRoutes(), 60, 1000)
    with pytest.raises(oauth_guard.GateError):  # an object that is no app at all is not waved through either
        oauth_guard.guard_http_app(object(), 60, 1000)


def test_an_sse_app_without_a_session_manager_is_returned_untouched(launch):
    app = _NoRoutes()
    assert oauth_guard.guard_http_app(app, 60, 1000, transport="sse") is app
    launch.main()
    sse_app = launch.servers[-1].http_app(transport="sse")  # the real SSE app of the limited class: no session manager, not refused
    assert sse_app.router.lifespan_context.__module__ != "oauth_guard"


def test_uvicorn_ends_a_refused_lifespan_start_with_sys_exit_3_and_main_turns_it_into_one_refusal_line_and_status_1(launch, monkeypatch):
    import uvicorn

    monkeypatch.setattr(main_module, "build_server", real_build_server)
    monkeypatch.setattr(main_module, "PORT", 0)  # loopback, an ephemeral port: nothing is bound before the startup fails anyway
    base = fastmcp_http.FastMCPStreamableHTTPSessionManager

    class Forgetful(base):  # the app's manager (the gate's probe has app=None) loses the body limit: mcp's 4 MiB default stays
        def __init__(self, *args, **kwargs):
            if kwargs.get("app", args[0] if args else None) is not None:
                kwargs.pop("max_request_body_size", None)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", Forgetful)
    uvicorn_exits: list = []
    reached: list = []
    real_serve, real_loop, real_startup = uvicorn.Server.serve, uvicorn.Server.main_loop, uvicorn.Server.startup

    async def watching_serve(self, sockets=None):
        try:
            await real_serve(self, sockets=sockets)
        except SystemExit as stop:
            uvicorn_exits.append((stop.code, self.started))  # what uvicorn itself did, before main() sees it
            raise

    async def watching_loop(self):
        reached.append("main_loop")
        return await real_loop(self)

    monkeypatch.setattr(uvicorn.Server, "serve", watching_serve)
    monkeypatch.setattr(uvicorn.Server, "main_loop", watching_loop)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert uvicorn_exits == [(3, False)]  # the premise: uvicorn 0.54 exits with 3, and the server never started
    assert info.value.code == 1
    (message,) = launch.errors()
    assert message.endswith("; refusing to start") and "request body limit" in message
    assert message.count("refusing to start") == 1  # the phrase is main's, never part of the gate's own text as well
    assert reached == []  # the serving loop was never entered: the process does not keep serving after the refusal
    oauth_guard._startup_failure = None  # recorded on purpose by the refused start; nothing is left for the next test


def test_a_system_exit_with_no_recorded_refusal_keeps_its_own_status_and_logs_no_refusal(launch, monkeypatch):
    import socket

    monkeypatch.setattr(main_module, "build_server", real_build_server)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:  # a loopback port that is in use: uvicorn cannot bind it
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        monkeypatch.setattr(main_module, "PORT", taken.getsockname()[1])
        with pytest.raises(SystemExit) as info:
            launch.main()
    assert info.value.code == 3  # uvicorn's own status for a bind failure, not turned into 1
    assert launch.errors() == [] and not [m for m in launch.messages() if "refusing to start" in m]


@pytest.mark.parametrize("code", [0, 2, 7, None])
def test_a_system_exit_from_run_with_no_recorded_refusal_is_not_swallowed(launch, monkeypatch, code):
    class Server:
        def run(self, **kwargs):
            raise SystemExit(code)

    monkeypatch.setattr(main_module, "build_server", lambda settings, **kwargs: Server())
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == code and launch.errors() == []


def test_a_recorded_refusal_wins_over_any_system_exit_status(launch, monkeypatch):
    monkeypatch.setattr(oauth_guard, "_startup_failure", None)  # first, so that teardown restores None and not the GateError set below

    class Server:
        def run(self, **kwargs):
            oauth_guard._startup_failure = oauth_guard.GateError("the app of /mcp refused its start")
            raise SystemExit(3)

    monkeypatch.setattr(main_module, "build_server", lambda settings, **kwargs: Server())
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    assert launch.errors() == ["the app of /mcp refused its start; refusing to start"]
    assert oauth_guard._startup_failure is not None
    oauth_guard._startup_failure = None  # consumed here; the autouse fixture checks that nothing is left


# --------------------------------------------------------------------------
# A venv that was not rebuilt, and the phrase "refusing to start" said once
# --------------------------------------------------------------------------

STALE_VENV_PROBE = """
import importlib.metadata as metadata, logging, sys, dotenv
dotenv.load_dotenv = lambda *a, **k: None  # never read a .env file
mode = sys.argv[1]
real_version = metadata.version
def fake_version(name):
    if mode == "stale":  # what the audit probe did: fastmcp 3.4.11 and mcp 1.30.0, no fastmcp-slim, no mcp-types
        if name == "fastmcp": return "3.4.11"
        if name == "mcp": return "1.30.0"
        if name in ("fastmcp-slim", "mcp-types"): raise metadata.PackageNotFoundError(name)
    return real_version(name)
metadata.version = fake_version
sys.modules["fastmcp.skills"] = None  # `import fastmcp.skills` raises ImportError, as on fastmcp 3.4
logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="LINE %(levelname)s %(message)s")
import main
try:
    main.main()
except SystemExit as stop:
    print("EXIT", stop.code)
"""


def run_stale_venv_probe(tmp_path, mode):
    import subprocess
    import sys

    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(tmp_path)}
    return subprocess.run([sys.executable, "-c", STALE_VENV_PROBE, mode], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180)


@pytest.mark.parametrize("mode", ["stale", "import_error_only"])
def test_a_venv_that_was_not_rebuilt_ends_in_one_refusal_line_and_status_1_with_no_traceback(tmp_path, mode):
    result = run_stale_venv_probe(tmp_path, mode)
    out = result.stdout.splitlines()
    assert "Traceback" not in result.stdout + result.stderr, result.stderr[-1500:]
    assert out[-1] == "EXIT 1", result.stdout[-1500:] + result.stderr[-1500:]
    lines = [line for line in out if line.startswith("LINE ")]
    assert len(lines) == 1 and lines[0].startswith("LINE ERROR ") and lines[0].endswith("; refusing to start"), lines
    assert lines[0].count("refusing to start") == 1 and "uv sync --frozen" in lines[0]
    if mode == "stale":
        assert "fastmcp 3.4.11 is installed but the gate was checked only against 4.2.x" in lines[0]
        assert "mcp 1.30.0 is installed but the gate was checked only against 2.4.x" in lines[0]
    else:  # the versions are right but an import of the new framework fails: the same line, with the reason
        assert "ModuleNotFoundError" in lines[0] or "ImportError" in lines[0]


def test_a_healthy_import_order_still_binds_every_name_main_uses():
    for name in ("PersonalAuthProvider", "build_server", "install_log_value_filter", "resolve_gated_tools", "warn_held_tools", "StateFileError"):
        assert hasattr(main_module, name), name
    assert main_module._import_failure is None


def test_no_gate_refusal_text_holds_the_phrase_refusing_to_start_itself():
    """main() adds "; refusing to start" to every refusal it logs, so a GateError or StateFileError whose own text holds the
    phrase would log it twice."""
    import ast

    problems = []
    for name in ("oauth_guard.py", "personal_auth.py", "oauth_store.py", "main.py"):
        tree = ast.parse((REPO_ROOT / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")).endswith(("GateError", "StateFileError")):
                for part in ast.walk(node):
                    if isinstance(part, ast.Constant) and isinstance(part.value, str) and "refusing to start" in part.value:
                        problems.append(f"{name}:{part.lineno}")
    assert problems == [], problems


@pytest.mark.parametrize("listed", [["client_secret_post", "none"], None])
def test_a_metadata_list_the_server_was_not_checked_against_is_one_refusal_line_ending_in_the_phrase_once(launch, monkeypatch, listed):
    real = personal_auth.build_metadata

    def other(*args, **kwargs):
        metadata = real(*args, **kwargs)
        metadata.token_endpoint_auth_methods_supported = listed
        return metadata

    monkeypatch.setattr(personal_auth, "build_metadata", other)
    with pytest.raises(SystemExit) as info:
        launch.main()
    assert info.value.code == 1
    (message,) = launch.errors()
    assert "token_endpoint_auth_methods_supported" in message
    assert message.endswith("; refusing to start") and message.count("refusing to start") == 1
