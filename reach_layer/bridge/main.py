"""reach_layer/bridge/main.py

Bridge channel entry point. Loads config, builds the app, runs uvicorn.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from reach_layer_base import load_reach_config

from src.server import create_app

_env_local = Path(__file__).resolve().parents[2] / ".env.local"
if _env_local.exists():
    load_dotenv(_env_local)
load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

# httpx (and httpx2, which this repo's stack also uses) logs the full
# request URL at INFO, so leaving those loggers at the root INFO level
# would leak anything carried in a URL (e.g. the caller's phone number).
# Neither package is imported directly here — silencing both by name is
# enough regardless of which one httpcore/the installed client resolves to.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)

_HERE = Path(__file__).resolve().parent
# The unified Reach Layer config is shared across cli/web/voice/mcp/bridge and
# lives one level up from any single channel's directory.
_LOCAL_REACH_CONFIG_DIR = _HERE.parent / "config"


def _dpg_config_path() -> Path:
    """Resolve the DPG framework defaults path.

    Returns:
        Path to the dpg.yaml defaults.
    """
    local = _LOCAL_REACH_CONFIG_DIR / "dpg.yaml"
    if local.exists():
        return local
    return Path("config/dpg.yaml")


def _domain_config_path() -> Path:
    """Resolve the domain overrides configuration path.

    Args:
        None.

    Returns:
        Path to domain config.

    Raises:
        FileNotFoundError: If ``CONFIG_FOLDER`` is set but the expected
            ``domain.yaml`` does not exist under it.
    """
    config_folder = os.getenv("CONFIG_FOLDER")
    if config_folder:
        # Matches what automation/docker/docker-compose.dev.yml actually
        # mounts for this service: CONFIG_FOLDER/domain.yaml, regardless of
        # the source filename on the host. This is not universal across
        # reach_layer channels — reach_layer_mcp reads reach_layer.yaml
        # instead (see reach_layer/mcp/main.py) — so treat this as the
        # bridge's own compose-mount convention, not a shared one.
        resolved = Path(config_folder) / "domain.yaml"
        if not resolved.exists():
            raise FileNotFoundError(
                f"CONFIG_FOLDER='{config_folder}' is set but "
                f"'{resolved}' does not exist."
            )
        return resolved
    local = _LOCAL_REACH_CONFIG_DIR / "domain.yaml"
    if local.exists():
        return local
    return Path("config/domain.yaml")


def _load_config() -> dict:
    """Load and scope the unified Reach Layer config to the bridge channel.

    Returns:
        The scoped config dict, with ``reach_layer.channels.bridge``
        guaranteed to exist (possibly empty).
    """
    return load_reach_config(
        channel_name="bridge",
        dpg_path=str(_dpg_config_path()),
        domain_path=str(_domain_config_path()),
    )


def _init_telemetry(reach_config: dict) -> None:
    """Send logs, traces and metrics to the collector; never stop startup if that fails.

    Args:
        reach_config: The loaded Reach Layer config, which holds the collector endpoint.
    """
    try:
        from dpg_telemetry import init_otel
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        init_otel("reach_layer.bridge", reach_config)
        HTTPXClientInstrumentor().instrument()
    except Exception as exc:
        logger.warning("bridge.telemetry_disabled",
                       extra={"operation": "main.init_telemetry", "status": "failure",
                              "error": f"{type(exc).__name__}: {exc}"})


def _instrument_app(app) -> None:
    """Trace each request to the app, except health checks; never stop startup if that fails.

    Args:
        app: The bridge FastAPI application.
    """
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls="/health")
    except Exception as exc:
        logger.warning("bridge.telemetry_disabled",
                       extra={"operation": "main.instrument_app", "status": "failure",
                              "error": f"{type(exc).__name__}: {exc}"})


def main() -> None:
    """Load config and run the bridge service."""
    reach_config = _load_config()
    _init_telemetry(reach_config)
    bridge = reach_config.get("reach_layer", {}).get("channels", {}).get("bridge", {})
    server = bridge.get("server", {})

    config = {
        "agent_core_url": bridge.get("agent_core_url", "http://agent_core:8000"),
        "channel": "bridge",
        "terminal_word": bridge.get("terminal_word", ""),
        "hangup_tool_name": bridge.get("hangup_tool_name", ""),
        "tool_status_phrases": bridge.get("tool_status_phrases", {}),
        "timeout_s": float(bridge.get("timeout_s", 60.0)),
        # Caps on metadata.user_context (max_keys, max_key_length, max_value_length).
        "user_context": dict(bridge.get("user_context") or {}),
    }

    logger.info("bridge.startup",
                extra={"operation": "main.startup", "status": "success"})
    app = create_app(config)
    _instrument_app(app)
    uvicorn.run(app,
                host=server.get("host", "0.0.0.0"),
                port=int(server.get("port", 8008)))


if __name__ == "__main__":
    main()
