#!/usr/bin/env python3
# Copyright 2026 Test Author
# See LICENSE file for licensing details.

"""Charm the application."""

import datetime
import logging
import secrets
import shlex
import time
import urllib.error

import ops

# A standalone module for workload-specific logic (no charming concerns):
import boo

logger = logging.getLogger(__name__)

SERVICE_NAME = "fastapi"  # Name of Pebble service that runs in the workload container.
# Other pods must be able to reach the workload through its Service.
WORKLOAD_COMMAND = "/bin/uvicorn api_demo_server.app:app --host 0.0.0.0 --port 8000"

# A tiny workload that reads the proxy configs from CLI options (not from environment variables)
# and reports the value of --https-proxy over HTTP. It stands in for a real workload.
PROXY_CLI_SCRIPT = """
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

options = dict(arg.split("=", 1) for arg in sys.argv[1:] if arg.startswith("--") and "=" in arg)
body = options.get("--https-proxy", "").encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


HTTPServer(("0.0.0.0", 8081), Handler).serve_forever()
"""

# This charm demonstrates the two independent roles a charm plays with Juju secrets.
# The two secrets below are unrelated: one is observed, the other is owned.
#  - api-token: granted by the user and referenced in a config option.
#  - workload-password: created and rotated by this charm for its own workload.
API_TOKEN_LABEL = "api-token"  # Any label works; matching the config option name is clearest.
APP_SECRET_LABEL = "workload-password"


class BooCharm(ops.CharmBase):
    """Charm the application."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self.container = self.unit.get_container("some-container")
        framework.observe(self.on["some_container"].pebble_ready, self._reconcile)
        framework.observe(self.on["some_container"].pebble_ready, self._on_pebble_ready)
        framework.observe(self.on["restart"].action, self._on_restart_action)
        framework.observe(self.on.config_changed, self._reconcile)
        framework.observe(self.on.update_status, self._reconcile)
        framework.observe(self.on.config_changed, self._on_config_changed)
        framework.observe(self.on.secret_changed, self._on_secret_changed)
        framework.observe(self.on.secret_rotate, self._on_secret_rotate)
        framework.observe(self.on.secret_expired, self._on_secret_expired)
        framework.observe(self.on.secret_remove, self._on_secret_remove)
        framework.observe(self.on["show-proxy"].action, self._on_show_proxy)
        framework.observe(self.on["show-proxy-cli"].action, self._on_show_proxy_cli)

    def _on_show_proxy(self, event: ops.ActionEvent) -> None:
        """Report the proxy that the proxy-display service got from its environment."""
        self._report_proxy(event, 8080)

    def _on_show_proxy_cli(self, event: ops.ActionEvent) -> None:
        """Report the proxy that the proxy-cli service got from its CLI options."""
        self._report_proxy(event, 8081)

    def _report_proxy(self, event: ops.ActionEvent, port: int) -> None:
        for attempt in range(3):  # In general, allow more attempts for a complex workload.
            if attempt:
                time.sleep(2**attempt)  # If not first attempt, retry with exponential back-off.
            try:
                proxy = boo.get_proxy(port)
                break
            except urllib.error.HTTPError as error:
                error.close()  # Prevent a file handle leak.
                continue
            except urllib.error.URLError:
                continue
        else:
            logger.error("The workload was not available within the expected time")
            raise RuntimeError("workload is not available")
        event.set_results({"https-proxy": proxy})

    def _on_pebble_ready(self, event: ops.PebbleReadyEvent):
        """Handle pebble-ready event."""
        self.unit.status = ops.MaintenanceStatus("starting workload")
        self.wait_for_ready()
        version = boo.get_version()
        if version is not None:
            self.unit.set_workload_version(version)
        # Create the app-managed workload secret on first start (leader only).
        if self.unit.is_leader():
            secret = self._ensure_app_secret()
            # A secret's owner reads the latest revision with 'peek_content', not 'get_content'.
            password = secret.peek_content()["password"]
            self._configure_workload_password(password)
        # A non-leader unit should get the secret ID from a peer relation, then use
        # 'get_content' to read the latest revision. This charm doesn't demonstrate that; see
        # https://canonical.com/juju/docs/ops/latest/howto/manage-secrets/
        self.unit.status = ops.ActiveStatus()

    def _get_proxy_environ(self) -> dict[str, str]:
        """Convert the proxy configs of the model into environment variables."""
        proxy = self.model.proxy_config
        no_proxy = ",".join(sorted(proxy.no))
        return {
            "HTTP_PROXY": proxy.http or "",
            "HTTPS_PROXY": proxy.https or "",
            "NO_PROXY": no_proxy,
            "http_proxy": proxy.http or "",
            "https_proxy": proxy.https or "",
            "no_proxy": no_proxy,
        }

    def _get_proxy_cli_command(self) -> str:
        """Build the command of the proxy-cli service, with the proxy configs as CLI options."""
        proxy = self.model.proxy_config
        args = ["python3", "-c", PROXY_CLI_SCRIPT]
        if proxy.http:
            args.append(f"--http-proxy={proxy.http}")
        if proxy.https:
            args.append(f"--https-proxy={proxy.https}")
        if proxy.no:
            args.append(f"--no-proxy={','.join(sorted(proxy.no))}")
        return shlex.join(args)

    def _get_pebble_layer(self, proxy_env: dict[str, str]) -> ops.pebble.Layer:
        """Build the Pebble layer with the workload, proxy-display and proxy-cli services.

        The workload and proxy-display services get the proxy configs of the model as environment
        variables. The proxy-cli service gets them as CLI options.
        """
        proxy_server_command = (
            "python3 -c 'import os; "
            "from http.server import BaseHTTPRequestHandler, HTTPServer; "
            'body = os.environ.get("HTTPS_PROXY", "").encode(); '
            'Handler = type("Handler", (BaseHTTPRequestHandler,), '
            '{"do_GET": lambda self: ('
            "self.send_response(200), "
            'self.send_header("Content-Type", "text/plain; charset=utf-8"), '
            'self.send_header("Content-Length", str(len(body))), '
            "self.end_headers(), "
            "self.wfile.write(body)"
            ")}); "
            'HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()\''
        )
        return ops.pebble.Layer(
            {
                "services": {
                    SERVICE_NAME: {
                        "override": "replace",
                        "command": WORKLOAD_COMMAND,
                        "startup": "enabled",
                        "environment": proxy_env,
                    },
                    "proxy-display": {
                        "override": "replace",
                        "command": proxy_server_command,
                        "startup": "enabled",
                        "environment": proxy_env,
                    },
                    "proxy-cli": {
                        "override": "replace",
                        "command": self._get_proxy_cli_command(),
                        "startup": "enabled",
                    },
                },
            }
        )

    def _reconcile(self, event: ops.EventBase) -> None:
        """Make the workload use the current proxy configs of the model."""
        # Juju doesn't emit an event when the proxy configs change, so the charm can only
        # notice a change when it handles the next event, such as update-status.
        if not self.container.can_connect():
            return
        proxy_env = self._get_proxy_environ()
        self.container.add_layer("fastapi", self._get_pebble_layer(proxy_env), combine=True)
        self.container.replan()

    def _on_restart_action(self, event: ops.ActionEvent):
        """Handle the restart action."""
        self.unit.status = ops.MaintenanceStatus("restarting workload")
        try:
            self.container.restart(SERVICE_NAME)
            self.wait_for_ready()
        except ops.pebble.ConnectionError:
            # Pebble isn't running yet, or the container is going away.
            # Checking with 'can_connect' before restarting wouldn't help: the
            # container can stop being reachable between the check and the restart.
            self.unit.status = ops.WaitingStatus("waiting for workload container")
            event.fail("cannot connect to workload container")
            return
        self.unit.status = ops.ActiveStatus()

    def _on_config_changed(self, event: ops.ConfigChangedEvent):
        """Handle config-changed event — api-token might now hold a different secret's ID."""
        self._configure_api_token()

    def _on_secret_changed(self, event: ops.SecretChangedEvent):
        """Handle secret-changed event — the api-token secret has a new revision."""
        if event.secret.label == API_TOKEN_LABEL:
            self._configure_api_token()

    def _configure_api_token(self) -> None:
        """Read the user-provided api-token secret and configure the workload with it."""
        api_token_id = self.config.get("api-token")
        # A 'secret' config option is always a string, but self.config is typed as the union
        # of every config type, so narrow it here to satisfy static type checks.
        if not isinstance(api_token_id, str):
            return
        try:
            # Attaching a label lets the secret-changed handler recognise this secret.
            secret = self.model.get_secret(id=api_token_id, label=API_TOKEN_LABEL)
            # 'refresh' tells Juju to start tracking the latest revision.
            content = secret.get_content(refresh=True)
        except ops.SecretNotFoundError:
            self.unit.status = ops.BlockedStatus("api-token secret not found or not granted")
            return
        if "token" not in content:
            self.unit.status = ops.BlockedStatus("api-token secret has no 'token' key")
            return
        token = content["token"]
        # Reconfiguring the workload can be slow, so tell the user what's happening.
        self.unit.status = ops.MaintenanceStatus("reconfiguring workload")
        logger.info("api-token resolved (%d chars); reconfiguring workload", len(token))
        # Use 'token' to configure your workload, for example:
        # boo.configure(api_token=token)
        self.unit.status = ops.ActiveStatus()

    def _ensure_app_secret(self) -> ops.Secret:
        """Get or create the app-managed workload password (idempotent, leader only)."""
        try:
            return self.model.get_secret(label=APP_SECRET_LABEL)
        except ops.SecretNotFoundError:
            return self.app.add_secret(
                {"password": secrets.token_hex(32)},
                label=APP_SECRET_LABEL,
                rotate=ops.SecretRotate.MONTHLY,
                expire=datetime.timedelta(days=90),
            )

    def _configure_workload_password(self, password: str) -> None:
        """Tell the workload which password it should accept."""
        # Use 'password' to configure your workload, for example:
        # boo.configure(workload_password=password)
        # If this 'configure' call is slow, set maintenance status before the call.
        logger.info("workload password configured (%d chars)", len(password))

    def _on_secret_rotate(self, event: ops.SecretRotateEvent):
        """Handle secret-rotate event — the rotation policy says it's time for a new password."""
        if event.secret.label == APP_SECRET_LABEL:
            self._set_new_password(event.secret)

    def _on_secret_expired(self, event: ops.SecretExpiredEvent):
        """Handle secret-expired event — the current password must not be used any more."""
        if event.secret.label == APP_SECRET_LABEL:
            self._set_new_password(event.secret)

    def _set_new_password(self, secret: ops.Secret) -> None:
        """Add a new revision of the app-managed workload password."""
        password = secrets.token_hex(32)
        # Don't remove the old revision here: other units might still be using it.
        # Juju emits secret-remove once no unit is tracking it any more.
        secret.set_content({"password": password})
        self._configure_workload_password(password)

    def _on_secret_remove(self, event: ops.SecretRemoveEvent):
        """Handle secret-remove event — no unit is using this revision any more."""
        # Without this, every rotation leaves another revision behind.
        if event.secret.label == APP_SECRET_LABEL:
            event.remove_revision()

    def is_ready(self) -> bool:
        """Check whether the workload is ready to use."""
        # We'll first check whether all Pebble services are running.
        for name, service_info in self.container.get_services().items():
            if not service_info.is_running():
                logger.info("the workload is not ready (service '%s' is not running)", name)
                return False
        # The Pebble services are running, but the workload might not be ready to use.
        # So we'll check whether all Pebble 'ready' checks are passing.
        checks = self.container.get_checks(level=ops.pebble.CheckLevel.READY)
        for check_info in checks.values():
            if check_info.status != ops.pebble.CheckStatus.UP:
                return False
        return True

    def wait_for_ready(self) -> None:
        """Wait for the workload to be ready to use."""
        for _ in range(3):
            if self.is_ready():
                return
            time.sleep(1)
        logger.error("the workload was not ready within the expected time")
        raise RuntimeError("workload is not ready")
        # The runtime error is for you (the charm author) to see, not for the user of the charm.
        # Make sure that this function waits long enough for the workload to be ready.


if __name__ == "__main__":  # pragma: nocover
    ops.main(BooCharm)
