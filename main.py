"""Entry point of the Gorelo MCP server (the systemd unit runs `/opt/gorelo-mcp/app/.venv/bin/python main.py`, see docs/INSTALL.md).

Thin on purpose: log filter, settings, OAuth provider, server, HTTP on 127.0.0.1:8765. Importing this module has no side
effects (no .env read, no logging setup, no directories); everything happens inside main(). The service refuses to start
(one error line, exit status 1, nothing served) on wrong settings, an untrustworthy OAuth state file (oauth_store.StateFileError)
or a login gate that cannot be made safe (oauth_guard.GateError). The framework versions are checked before anything that
needs the 4.2 framework is imported, so a venv that was not rebuilt ends in that one line, not a Traceback.
"""

import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from oauth_guard import REBUILD_HINT, GateError, LimitedFastMCP, check_framework_versions, harden_framework, raise_startup_failure, require_limited_server
from settings import Settings, SettingsError
_import_failure = None
try:  # versions first: an old venv would die in an ImportError of the new framework before main() could say why
    check_framework_versions()
    from oauth_store import StateFileError
    from personal_auth import PersonalAuthProvider
    from server import build_server, install_log_value_filter, resolve_gated_tools, warn_held_tools
except GateError as exc:
    _import_failure = exc
except ImportError as exc:
    _import_failure = GateError(f"the installed packages do not match this version of the server ({type(exc).__name__}: {exc}); {REBUILD_HINT}")

# /opt/gorelo-mcp/app in production, also the systemd WorkingDirectory: the OAuth state stays in the ./.oauth-state it always used.
APP_DIR = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765
logger = logging.getLogger("gorelo-mcp")


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if _import_failure is not None:
        logger.error("%s; refusing to start", _import_failure)
        sys.exit(1)
    install_log_value_filter()  # FastMCP's rejected-call logging prints argument values otherwise
    try:
        settings = Settings.from_env(os.environ)
        gated = resolve_gated_tools(settings)  # a GORELO_ENABLE_DESTRUCTIVE list the tools cannot honor stops the start here
    except SettingsError as exc:
        logger.error("%s; refusing to start", exc)
        sys.exit(1)
    extra = ",".join(settings.extra_redirect_domains) or "none"  # host names only, never a secret
    logger.info("gorelo-mcp settings: api_host=%s extra_redirect_domains=%s", settings.api_host, extra)
    logger.info("gorelo-mcp gated tools: %s", ",".join(gated) or "none")  # names only
    warn_held_tools(settings)  # a held tool named in GORELO_ENABLE_DESTRUCTIVE is dropped with one warning, not an error
    try:
        harden_framework()  # no update check, idle MCP sessions freed (see oauth_guard); before the lock is taken
        auth = PersonalAuthProvider(
            base_url=settings.public_base_url,
            password=settings.mcp_auth_password,
            allowed_redirect_domains=settings.redirect_domains,  # claude.ai, claude.com, localhost, then MCP_EXTRA_REDIRECT_DOMAINS
            state_dir=str(APP_DIR / ".oauth-state"),
        )
        # The gate also checks its routes when the HTTP app is built, inside run(). host_origin_protection=False (PM decision):
        # the only way in is the tunnel, which always carries the public Host header (as in production today).
        try:
            require_limited_server(build_server(settings, auth=auth, server_class=LimitedFastMCP)).run(transport="http", host=HOST, port=PORT, host_origin_protection=False)
        except SystemExit:
            # A gate refusal inside the HTTP app's lifespan ends uvicorn (0.54) with sys.exit(3): if the gate recorded a failure, that
            # is the refusal reported below (one line, status 1); a SystemExit of any other origin keeps its own status.
            raise_startup_failure()
            raise
        raise_startup_failure()  # a uvicorn that returns from run() after a refused startup (it does not today) is still a refusal
    except (StateFileError, GateError) as exc:
        logger.error("%s; refusing to start", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
