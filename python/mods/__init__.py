"""EchoRadio Flask application factory."""
from __future__ import annotations

import os

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

VERSION = "3.0.0"


def create_app() -> Flask:
    from mods import engine, state, sysstats
    from mods.auth import admin_enabled, check_csrf, csrf_token, is_admin
    from mods.config import Config
    from mods.logger import logger
    from mods.routes import register_routes
    from mods.utils import public_base_url
    from mods.views import first_use_redirect

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(__name__, static_folder=os.path.join(root, "static"),
                template_folder=os.path.join(root, "templates"))
    app.config.from_object(Config)
    Config.apply_server_config(app)
    # nginx (and Cloudflare Tunnel in front of it) set the forwarded headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    register_routes(app)

    import time as _time

    from flask import g, request

    @app.before_request
    def _timing_start():
        g._t0 = _time.perf_counter()

    @app.teardown_request
    def _timing_end(_exc=None):
        t0 = g.pop("_t0", None)
        if t0 is not None:
            sysstats.note_request(request.endpoint, _time.perf_counter() - t0)

    app.before_request(first_use_redirect)
    app.before_request(check_csrf)

    from flask import url_for

    def asset_url(filename: str) -> str:
        """Static URL with a cache-busting version derived from the file's mtime."""
        try:
            v = int(os.stat(os.path.join(app.static_folder, filename)).st_mtime)
        except OSError:
            v = 0
        return url_for("static", filename=filename, v=v)

    @app.context_processor
    def inject_globals():
        return {
            "csrf_token": csrf_token,
            "is_admin": is_admin(),
            "admin_enabled": admin_enabled(),
            "app_version": VERSION,
            "public_base_url": public_base_url,
            "asset_url": asset_url,
        }

    @app.template_filter("pct")
    def pct(value):
        try:
            return f"{round(float(value) * 100)}%"
        except (TypeError, ValueError):
            return "0%"

    @app.template_filter("tz_option")
    def tz_option(tz):
        """Picker text for a zone: "Europe/London", or "UTC-8" for a fixed offset."""
        import delay
        return delay.zone_label(tz) if tz in delay.FIXED_ZONES else str(tz).replace("_", " ")

    @app.template_filter("size_mb")
    def size_mb(value):
        """Megabytes as text, switching to one-decimal gigabytes from 1000 MB ("3.1 GB")."""
        try:
            mb = float(value)
        except (TypeError, ValueError):
            return "0 MB"
        return f"{mb / 1000:.1f} GB" if mb >= 1000 else f"{round(mb)} MB"

    logger.info("Echo Radio %s starting (data at %s)", VERSION, Config.DATA_ROOT)
    state.start_housekeeper(lambda: app.config.get("RETENTION_HOURS", 30))

    sysstats.start_sampler()
    if os.environ.get("ECHORADIO_AUTOSTART", "1") != "0":
        # One liquidsoap process runs every switched-on stream; start it in the background so a
        # long type-check never holds up the web worker.
        n = len(engine.active())
        if n:
            logger.info("Starting liquidsoap for %d stations", n)
            engine.apply(log=logger.info, delay=0.5)
        engine.start_watchdog(log=logger.warning)
    return app
