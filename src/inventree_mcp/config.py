"""Configuration from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

STATE_DIR = Path.home() / ".inventree-mcp"  # token cache and the user's env file


def _env_file_candidates() -> list[Path]:
    explicit = os.environ.get("INVENTREE_MCP_ENV_FILE")
    if explicit:
        return [Path(explicit).expanduser()]
    return [
        STATE_DIR / "mcp.env",  # works for uvx / pip installs
        Path(__file__).resolve().parents[2] / "mcp.env",  # source checkout (project root)
    ]


def load_env_file() -> None:
    """Load KEY=VALUE lines from the first existing env file: $INVENTREE_MCP_ENV_FILE,
    ~/.inventree-mcp/mcp.env, or mcp.env in the project root of a source checkout.
    Variables already set in the environment win."""
    path = next((p for p in _env_file_candidates() if p.is_file()), None)
    if path is None:
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def protected_paths() -> tuple[list[Path], list[Path]]:
    """(folders, files) that hold the server's secrets and must never be uploaded:
    the token cache folder and every env file the server could read."""
    files = [*_env_file_candidates(), STATE_DIR / "mcp.env", Path(__file__).resolve().parents[2] / "mcp.env"]
    return [STATE_DIR], list(dict.fromkeys(files))


def _upload_dirs() -> tuple[Path, ...]:
    raw = _env("INVENTREE_MCP_UPLOAD_DIRS")
    if not raw:
        return (Path.cwd(),)
    return tuple(Path(d.strip()).expanduser() for d in raw.split(os.pathsep) if d.strip())


@dataclass(frozen=True)
class Settings:
    inventree_url: str
    inventree_token: str | None
    inventree_username: str | None
    inventree_password: str | None
    verify_ssl: bool
    mouser_api_key: str | None
    digikey_client_id: str | None
    digikey_client_secret: str | None
    digikey_site: str
    digikey_language: str
    digikey_currency: str
    lcsc_enabled: bool
    pollin_enabled: bool
    upload_dirs: tuple[Path, ...] = ()
    upload_max_mb: float = 50.0
    inventree_internal_url: str | None = None  # where to connect, if not at inventree_url

    @classmethod
    def from_env(cls) -> "Settings":
        load_env_file()
        return cls(
            inventree_url=(_env("INVENTREE_URL", "http://localhost:8080") or "").rstrip("/"),
            inventree_token=_env("INVENTREE_TOKEN"),
            inventree_username=_env("INVENTREE_USERNAME"),
            inventree_password=_env("INVENTREE_PASSWORD"),
            verify_ssl=(_env("INVENTREE_VERIFY_SSL", "true") or "true").lower() != "false",
            mouser_api_key=_env("MOUSER_API_KEY"),
            digikey_client_id=_env("DIGIKEY_CLIENT_ID"),
            digikey_client_secret=_env("DIGIKEY_CLIENT_SECRET"),
            digikey_site=_env("DIGIKEY_LOCALE_SITE", "DE") or "DE",
            digikey_language=_env("DIGIKEY_LOCALE_LANGUAGE", "en") or "en",
            digikey_currency=_env("DIGIKEY_LOCALE_CURRENCY", "EUR") or "EUR",
            lcsc_enabled=(_env("LCSC_ENABLED", "true") or "true").lower() != "false",
            pollin_enabled=(_env("POLLIN_ENABLED", "true") or "true").lower() != "false",
            upload_dirs=_upload_dirs(),
            upload_max_mb=float(_env("INVENTREE_MCP_UPLOAD_MAX_MB", "50") or "50"),
            inventree_internal_url=(_env("INVENTREE_INTERNAL_URL") or "").rstrip("/") or None,
        )
