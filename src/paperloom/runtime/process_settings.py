"""This computer's own settings, and the running process that follows them.

The outbound proxy, low-memory mode and cloud backup describe the computer PaperLoom runs on
rather than research work (``config.INSTALLATION_SETTINGS``). Every entry point calls
``apply`` with the saved settings, and saving them in the browser calls it again, so new
tasks, requests and PDF reads follow at once. Tasks do not record these settings
(``config.task_settings``), and an import from another computer keeps this computer's own
settings and machine variables (``keep_local``, ``local_variables``).
"""
from __future__ import annotations

from dataclasses import replace
import os
from typing import Any

from ..config import INSTALLATION_SETTINGS, AppConfig, PDFConfig
from .network_proxy import PROXY_VARIABLES, apply_proxy

# Variables in .env that describe this computer: how it reaches the network and how it is
# deployed. They are never taken from another computer's backup.
MACHINE_VARIABLES = (*PROXY_VARIABLES, "PAPERLOOM_PUBLIC_HOST", "PAPERLOOM_PRIVATE_SOCKET",
                     "PAPERLOOM_PROXY_SECRET", "PAPERLOOM_LOW_MEMORY", "PAPERLOOM_RATE_LIMIT_DIR",
                     "ARXIV_PDF_BACKEND")

# The saved low-memory setting, as this process last applied it.
_low_memory = False


def apply(config: AppConfig) -> None:
    """Make this process follow the saved settings from its next task, request or PDF on.

    An invalid proxy setting raises ValueError and changes nothing.
    """
    global _low_memory
    apply_proxy(config.network)
    _low_memory = config.low_memory is True


def low_memory_forced() -> bool:
    """The deployment turns low-memory mode on (``start.sh --low-memory`` or the systemd unit).

    Such a unit also caps the service's memory, so the setting cannot turn the mode off.
    """
    return os.environ.get("PAPERLOOM_LOW_MEMORY") == "1"


def low_memory_mode() -> bool:
    return low_memory_forced() or _low_memory


def runtime_pdf(config: PDFConfig) -> PDFConfig:
    """Limit execution without changing settings or persisted job and batch snapshots."""
    if not low_memory_mode():
        return config
    return replace(config, parser="pymupdf", use_docling_if_available=False)


def keep_local(imported: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    """An imported config.yaml payload with this computer's own installation settings."""
    for name in INSTALLATION_SETTINGS:
        if name in local:
            imported[name] = local[name]
        else:
            imported.pop(name, None)
    return imported


def local_variables(config: AppConfig) -> list[str]:
    """Names in .env that an import from another computer leaves as they are here."""
    return [config.cloud_backup.username_env, config.cloud_backup.password_env, *MACHINE_VARIABLES]
