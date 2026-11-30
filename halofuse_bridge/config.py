"""Bridge preferences (non-secret) and the legacy client shim.

Settings live outside the installed node folder, under ComfyUI's system-user directory (see settings_dir), so they
survive a Manager uninstall or a delete-and-reinstall, and ComfyUI never serves that folder over HTTP.

Since HaloFuse 0.4 the settings file holds preferences only:
- the cloud endpoint is deployment configuration, resolved by the trusted layer (`provider.resolve_endpoint`), and
  can no longer be changed through the settings routes;
- the account email and password live in `credentials.py` (system keychain, or an explicitly chosen and honestly
  labelled unencrypted fallback). A plaintext password left by an older version is migrated there, never printed.
"""
from __future__ import annotations

import contextlib
import copy
import json
import math
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from . import legacy_names
from .provider import image_contract

_log = logging.getLogger("halofuse_bridge.config")

_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_NAME = "halofuse_settings.json"
SETTINGS_DIR_NAME = legacy_names.SETTINGS_DIR_NAME

# Cache so settings_dir() resolves (and migrates the pre-0.2.2 copy) only once per process.
_settings_dir_cache: Path | None = None
_override_dir: Path | None = None
_settings_ok = True

# image and command are node-version constants (always taken from here, never from a stale saved settings file).
# Cached-image affinity still resolves the image to a digest at submit time.
DEFAULTS = {
    "image": image_contract.IMAGE,
    "command": list(image_contract.COMMAND),
    "instance_type": "g7e.2xlarge",
    "assets_library_path": "/models",
    "assets_library_space": "",
    "model_base_dir": "/assets",
    "image_affinity": "required",
    "batch_count": 1,
    # Pre-render model sync: largest single model the bridge will upload in-node, in GB. A practicality guard
    # against huge non-resumable transfers, not a server limit. 0 disables the guard.
    "upload_guard_gb": 50,
    # Owner 2026-11-23: a model the workflow needs that is on this computer but not in the cloud library is
    # uploaded without asking (same folder layout as the local models folder), then the render starts. Models
    # larger than upload_guard_gb still ask. False = ask every time (the earlier behaviour).
    "auto_upload_models": True,
    # Owner 2026-11-23: a model that is neither on this computer nor in the cloud library is downloaded from a public
    # source (the workflow's links, the ComfyUI-Manager model list, Hugging Face by exact file name) into ComfyUI's
    # model folder, then uploaded. Models larger than download_ask_above_gb (0 = never ask), of unknown size or from a
    # personal upload ask first. The C2C "Never download models" switch always wins (model_fetch.downloads_blocked).
    "auto_download_models": True,
    "download_ask_above_gb": 20,
    # Job lifecycle and spend limits (WS2, REQUESTS R-WS2-01). Money values are estimates; None = no cap.
    "max_runtime_seconds": 21600,
    "cancel_confirm_timeout_seconds": 90,
    "max_job_cost_usd": None,
    "daily_spend_cap_usd": None,
    "idle_session_warn_seconds": 120,
    # Runner launch presets and allowlisted passthrough (WS4, REQUESTS R-WS4-5; TM-013).
    "launch_preset": "safe",
    "comfy_extra_args": [],
    "extra_env": {},
    "oom_ladder": "",
    # Panel preview mode (WS6, REQUESTS R-WS6-01).
    "preview_mode": "final",
    # Live preview step method (C-4 6a): none | latent2rgb (Fast) | taesd (Detailed). Used only in live mode.
    "preview_method": "latent2rgb",
    # Transport T2 (file polling) for live previews: off until provider probe P2 (PREVIEW_DESIGN section 1).
    "live_preview_files": False,
    # The artist's own custom node packs (owner 2026-11-23): resolved, pinned entries (user_nodes.py), installed at
    # job start by runtimes that support it. Repository names, ids and pins only: never a URL or a token.
    "user_nodes": [],
    # Owner 2026-11-24: the Workflow Check adds the pack a missing node needs to user_nodes by itself (public GitHub
    # repository and a licence the catalog policy installs only; user_nodes.apply_to_report). Off: one click per pack.
    "auto_add_packs": False,
    # Warm cloud machine (owner 2026-11-23, warm_machine.py): renders start / reuse one held GPU machine that stays on
    # until the artist shuts it down. warm_hold_seconds = how long the cloud keeps it after its last job when
    # HaloFuse is not running (nothing re-arms the hold then): the billing backstop.
    "keep_warm": False,
    "warm_hold_seconds": 1800,
    # Owner 2026-11-24 (L9.340): warm_mode off | always | smart. A settings file without it keeps its old meaning
    # (keep_warm true = always, see load_settings). warm_idle_timeout_seconds = the artist's warm duration: HaloFuse
    # shuts the machine down after it has been idle (no render) this long; keep-alive jobs never count as activity.
    # It is separate from warm_hold_seconds (the cloud's own backstop while ComfyUI is closed).
    "warm_mode": "off",
    "warm_idle_timeout_seconds": 3600,
    # Housekeeping between the workflows of one cloud job (runtime hf/housekeeping.py).
    "clean_between_renders": True,
    "unload_models_between_renders": False,
    # Memory behaviour between workflows (L9.340): keep (models stay loaded) | auto (unload when GPU memory use is above
    # vram_unload_high_pct; again only after it fell below vram_unload_low_pct: hysteresis) | always (= the older
    # unload_models_between_renders true). A file without it keeps its old meaning (load_settings).
    "memory_behavior": "keep",
    "vram_unload_high_pct": 90,
    "vram_unload_low_pct": 75,
    # Model transfers on this computer (L9.340): simultaneous downloads / uploads, 1-4 each.
    "transfer_max_downloads": 2,
    "transfer_max_uploads": 2,
    # Owner 2026-11-23 (node previews): render with ComfyUI's cache off (--cache-none) - matters for warm sessions,
    # queues and render repeats; add one-frame previews to the CLOUD COPY for IMAGE/MASK outputs no output node shows
    # (off | first | last | first_last); save delivered outputs by input name / date / node title next to the job
    # folder ("" = off; a folder inside ComfyUI's output folder).
    "ignore_cache": False,
    "auto_preview": "off",
    "organized_output_dir": "HaloFuse/by-name",
    # Opt-in F2: add SaveLatent before core VAE decode nodes on the cloud copy (draft.insert_latent_checkpoints).
    "latent_checkpoints": False,
}

# The only keys the browser may read or write. Never the endpoint or a credential. `runtime_image` is the NAME of a
# built-in runtime contract (provider/image_contract.py: "legacy" / "halofuse"); an image reference or command is
# never taken from the browser (owner 2026-11-23: the cloud runtime is chosen in the panel's Advanced section).
PUBLIC_KEYS = [
    "instance_type", "assets_library_path", "assets_library_space",
    "model_base_dir", "image_affinity", "batch_count", "upload_guard_gb", "auto_upload_models",
    "auto_download_models", "download_ask_above_gb",
    "max_runtime_seconds", "max_job_cost_usd", "daily_spend_cap_usd",
    "launch_preset", "comfy_extra_args", "extra_env", "oom_ladder", "preview_mode", "preview_method",
    "runtime_image", "user_nodes", "auto_add_packs", "ignore_cache", "auto_preview", "organized_output_dir",
    "latent_checkpoints",
    "keep_warm", "warm_hold_seconds", "clean_between_renders", "unload_models_between_renders",
    "warm_mode", "warm_idle_timeout_seconds", "memory_behavior", "vram_unload_high_pct", "vram_unload_low_pct",
    "transfer_max_downloads", "transfer_max_uploads",
]

WARM_MODES = ("off", "always", "smart")
MEMORY_BEHAVIORS = ("keep", "auto", "always")
IDLE_TIMEOUT_MIN_S, IDLE_TIMEOUT_MAX_S = 300, 7 * 86400   # presets 30 min - 24 h; a custom value may go 5 min - 7 days

# Public keys whose value may be explicitly cleared with null.
_NULLABLE_KEYS = ("max_job_cost_usd", "daily_spend_cap_usd")
_LAUNCH_PRESETS = ("safe", "fast", "max_memory", "debug")
_PREVIEW_MODES = ("none", "check", "draft", "live", "final")
PREVIEW_METHODS = ("none", "latent2rgb", "taesd")
_OOM_LADDER_RE = re.compile(r"^[a-z0-9_,]{0,64}$")

# Keys that are never returned by load_settings() and never written by save_settings().
_PRIVATE_KEYS = ("host", "endpoint", "email", "password")

_INSTANCE_TYPE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Queue chunking: the maximum number of workflows per manifest job (see render_queue.py and the runner's
# multi-workflow mode). Deliberately NOT in PUBLIC_KEYS: it can only be changed by hand-editing the settings file.
# A user raising it risks losing a larger chunk's worth of completed work at once if its job is killed.
DEFAULT_QUEUE_CHUNK_SIZE = 10


def queue_chunk_size(settings: dict) -> int:
    try:
        return max(1, int(settings.get("queue_chunk_size") or DEFAULT_QUEUE_CHUNK_SIZE))
    except (TypeError, ValueError):
        return DEFAULT_QUEUE_CHUNK_SIZE


# Container-inactivity threshold, in seconds, sent on every job submission (single render and queue chunk alike).
# Fires when stdout/stderr, CPU and GPU are ALL quiet for the whole window: a wedged container. 1800 s matches the
# platform default. Deliberately NOT in PUBLIC_KEYS (same mechanism as DEFAULT_QUEUE_CHUNK_SIZE): 0 would disable
# the detector, the only automatic backstop while no maximum runtime is sent.
DEFAULT_CONTAINER_INACTIVITY_SECONDS = 1800


def container_inactivity_seconds(settings: dict) -> int:
    try:
        return int(settings.get("container_inactivity_seconds") or DEFAULT_CONTAINER_INACTIVITY_SECONDS)
    except (TypeError, ValueError):
        return DEFAULT_CONTAINER_INACTIVITY_SECONDS


# ---- location ---------------------------------------------------------------------------------------

def settings_dir() -> Path:
    """The bridge's private settings folder (created on first use)."""
    global _settings_dir_cache
    if _override_dir is not None:
        _override_dir.mkdir(parents=True, exist_ok=True)
        return _override_dir
    if _settings_dir_cache is not None:
        return _settings_dir_cache

    import folder_paths  # ComfyUI-provided; available at runtime

    if hasattr(folder_paths, "get_system_user_directory"):
        # System User directory: internal-only, never exposed through ComfyUI's HTTP /userdata endpoints.
        directory = Path(folder_paths.get_system_user_directory(SETTINGS_DIR_NAME))
    else:
        # Older ComfyUI without the System User Protection API (Manager's legacy convention).
        directory = Path(folder_paths.get_user_directory()) / "default" / SETTINGS_DIR_NAME
    legacy_names.adopt_dir(directory)  # the 0.3 folder (old name) moves here once, with every file in it
    directory.mkdir(parents=True, exist_ok=True)
    legacy_names.adopt_file(directory, SETTINGS_NAME, legacy_names.SETTINGS_FILE)
    _migrate_legacy_settings(directory / SETTINGS_NAME)
    _settings_dir_cache = directory
    return directory


def settings_path() -> Path:
    directory = settings_dir()
    if _override_dir is not None:  # an override folder may hold a file under the 0.3 name
        legacy_names.adopt_file(directory, SETTINGS_NAME, legacy_names.SETTINGS_FILE)
    return directory / SETTINGS_NAME


# Backwards-compatible name used by older code.
_settings_path = settings_path


@contextlib.contextmanager
def override_settings_dir(path):
    """Point every settings/credential/deployment file at *path* (tests and tooling only)."""
    global _override_dir, _settings_ok
    previous, previous_ok = _override_dir, _settings_ok
    _override_dir = Path(path)
    _settings_ok = True
    _reset_credential_store()
    try:
        yield _override_dir
    finally:
        _override_dir, _settings_ok = previous, previous_ok
        _reset_credential_store()


def _reset_credential_store() -> None:
    from . import credentials

    credentials.set_default_store(None)


def _old_settings_file(directory) -> Path | None:
    """The 0.3-named settings file inside *directory* (matched by hash), or None."""
    return legacy_names.find(directory, legacy_names.SETTINGS_FILE)


def legacy_settings_paths() -> list[Path]:
    """Every file that may hold a plaintext credential from an older version (CREDENTIALS_DESIGN s4 a-d).

    The current file comes first; old copies are found by hash (legacy_names), so only existing ones are listed.
    """
    current = settings_path()
    paths = [current]
    if _override_dir is None:
        try:
            import folder_paths

            if hasattr(folder_paths, "get_system_user_directory"):
                # the pre-system-user location: user/default/<0.3 folder>/<0.3 file>
                user_default = Path(folder_paths.get_user_directory()) / "default"
                old = _old_settings_file(legacy_names.find(user_default, legacy_names.SETTINGS_DIR))
                if old is not None:
                    paths.append(old)
            # a 0.3 folder left next to the new one (it could not be moved and was copied instead)
            name = current.parent.name
            if name.endswith(SETTINGS_DIR_NAME):
                sibling = legacy_names.find(current.parent.parent, legacy_names.SETTINGS_DIR,
                                            prefix=name[:-len(SETTINGS_DIR_NAME)])
                old = _old_settings_file(sibling)
                if old is not None:
                    paths.append(old)
        except Exception:  # noqa: BLE001 - outside ComfyUI there is no old location
            pass
    for old in (_old_settings_file(_ROOT), legacy_names.find(_ROOT, legacy_names.SETTINGS_FILE, suffix=".migrated")):
        if old is not None:
            paths.append(old)
    return paths


def _migrate_legacy_settings(new_path: Path) -> None:
    """Copy a pre-0.2.2 in-folder settings file into place, once (the original is renamed aside, never deleted).

    The credential migration (credentials.py) later scrubs the password from every copy.
    """
    legacy = _old_settings_file(_ROOT)
    if new_path.is_file() or legacy is None:
        return
    try:
        shutil.copyfile(legacy, new_path)
        legacy.rename(legacy.with_name(legacy.name + ".migrated"))
    except OSError:
        pass


# ---- read / write -------------------------------------------------------------------------------------

def _read_raw() -> tuple[dict, bool]:
    """(file dict, ok). A missing file is ok; unreadable or non-object JSON is not."""
    path = settings_path()
    if not path.is_file():
        return {}, True
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    legacy_names.migrate_keys(data)  # 0.3 setting key names -> HaloFuse names (written back on the next save)
    return data, True


def settings_file_ok() -> bool:
    """False after load_settings() found a corrupt settings file (reported, not silently replaced)."""
    return _settings_ok


def load_settings() -> dict:
    global _settings_ok
    raw, ok = _read_raw()
    if not ok and _settings_ok:
        _log.warning("the HaloFuse settings file is unreadable; defaults are used until it is saved again")
    _settings_ok = ok
    data = copy.deepcopy(DEFAULTS)
    data.update(raw)
    for key in _PRIVATE_KEYS:
        data.pop(key, None)
    # image / command / manifest come from the runtime contract (provider/image_contract.py), chosen by the
    # environment or the `runtime_image` contract name; a stale saved image or command is never honoured.
    contract = image_contract.select(settings=raw)
    data["image"] = contract.image
    data["command"] = list(contract.command)
    data["manifest_name"] = contract.manifest_name
    data["runtime_image"] = contract.name
    _migrate_warm_keys(raw, data)
    return data


def _migrate_warm_keys(raw: dict, data: dict) -> None:
    """Settings written before L9.340 keep their meaning: keep_warm true = Always Warm (with the saved hold), and
    unload_models_between_renders true = memory behaviour "always". An invalid saved value falls back the same way."""
    if raw.get("warm_mode") not in WARM_MODES:
        data["warm_mode"] = "always" if raw.get("keep_warm") is True else "off"
    data["keep_warm"] = data["warm_mode"] != "off"
    if raw.get("memory_behavior") not in MEMORY_BEHAVIORS:
        data["memory_behavior"] = "always" if raw.get("unload_models_between_renders") is True else "keep"
    data["unload_models_between_renders"] = data["memory_behavior"] == "always"


def _valid_pref(key: str, value) -> bool:
    if key == "instance_type":
        return isinstance(value, str) and bool(_INSTANCE_TYPE_RE.match(value))
    if key in ("assets_library_path", "assets_library_space", "model_base_dir"):
        return isinstance(value, str) and len(value) <= 512 and "\x00" not in value
    if key == "image_affinity":
        return value in ("required", "preferred")
    if key == "batch_count":
        return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 1000
    if key == "upload_guard_gb":
        return _number(value) and value >= 0
    if key in ("auto_upload_models", "auto_download_models", "keep_warm", "clean_between_renders",
               "unload_models_between_renders", "auto_add_packs"):
        return isinstance(value, bool)
    if key == "download_ask_above_gb":
        return _number(value) and 0 <= value <= 100000
    if key == "warm_hold_seconds":
        return isinstance(value, int) and not isinstance(value, bool) and 300 <= value <= 86400
    if key == "warm_mode":
        return value in WARM_MODES
    if key == "memory_behavior":
        return value in MEMORY_BEHAVIORS
    if key == "warm_idle_timeout_seconds":
        return isinstance(value, int) and not isinstance(value, bool) and             IDLE_TIMEOUT_MIN_S <= value <= IDLE_TIMEOUT_MAX_S
    if key in ("vram_unload_high_pct", "vram_unload_low_pct"):
        return isinstance(value, int) and not isinstance(value, bool) and 10 <= value <= 99
    if key in ("transfer_max_downloads", "transfer_max_uploads"):
        return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 4
    if key == "max_runtime_seconds":
        return isinstance(value, int) and not isinstance(value, bool) and 60 <= value <= 7 * 86400
    if key in _NULLABLE_KEYS:
        return value is None or (_number(value) and value >= 0)
    if key == "launch_preset":
        return value in _LAUNCH_PRESETS
    if key == "preview_mode":
        return value in _PREVIEW_MODES
    if key == "preview_method":
        return value in PREVIEW_METHODS
    if key == "runtime_image":
        return isinstance(value, str) and value in image_contract.CONTRACTS
    if key == "user_nodes":
        from . import user_nodes

        return user_nodes.valid_entries(value)
    if key == "oom_ladder":
        return _valid_oom_ladder(value)
    if key in ("ignore_cache", "latent_checkpoints"):
        return isinstance(value, bool)
    if key == "auto_preview":
        from .auto_preview import MODES
        return value in MODES
    if key == "organized_output_dir":
        from .organize import valid_dir_setting
        return valid_dir_setting(value)
    if key == "comfy_extra_args":
        if not (isinstance(value, list) and len(value) <= 64
                and all(isinstance(a, str) and 0 < len(a) <= 256 for a in value)):
            return False
        return not value or _runner_allowlist_accepts("validate_extra_args", value)
    if key == "extra_env":
        if not (isinstance(value, dict) and len(value) <= 64
                and all(isinstance(k, str) and isinstance(v, str) and len(k) <= 128 and len(v) <= 1024
                        for k, v in value.items())):
            return False
        return not value or _runner_allowlist_accepts("validate_extra_env", value)
    return False


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_oom_ladder(value) -> bool:
    if not isinstance(value, str) or not _OOM_LADDER_RE.match(value):
        return False
    if not value or value == "off":
        return True
    steps = value.split(",")
    if any(not s for s in steps):
        return False
    try:
        from . import presets
    except ImportError:
        return False
    return all(s in presets.LADDER_STEPS for s in steps)


def _runner_allowlist_accepts(validator: str, value) -> bool:
    """Free-form flags/env are only accepted when WS4's allowlist (presets.py) is installed and accepts them."""
    try:
        from . import presets  # owned by WS4; absent until it lands
    except ImportError:
        return False
    check = getattr(presets, validator, None)
    if check is None:
        return False
    try:
        result = check(value)
    except Exception:  # noqa: BLE001 - any rejection reason means "not allowed"
        return False
    return result is not False


def invalid_prefs(values: dict) -> list[str]:
    """Names of web-writable keys in *values* whose value would be rejected (unknown keys are ignored)."""
    if not isinstance(values, dict):
        return []
    return [k for k in PUBLIC_KEYS if k in values
            and not (values[k] is None and k not in _NULLABLE_KEYS)
            and not _valid_pref(k, values[k])]


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_settings(values: dict) -> dict:
    """Save the web-writable preferences. The endpoint and credentials are never taken from *values*."""
    global _settings_ok
    values = dict(values) if isinstance(values, dict) else {}
    legacy_names.migrate_keys(values)  # a panel cached from 0.3 may still send the old key names
    path = settings_path()
    raw, ok = _read_raw()
    if not ok and path.exists():
        backup = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d%H%M%S')}")
        os.replace(path, backup)
        _log.warning("kept the unreadable HaloFuse settings file as %s", backup.name)
        raw = {}
    if any(k in values for k in ("host", "endpoint")):
        _log.warning("ignored a request to change the service endpoint (it is deployment configuration)")
    _sync_legacy_switches(values, raw)
    for key in PUBLIC_KEYS:
        if key in values and (values[key] is not None or key in _NULLABLE_KEYS) and _valid_pref(key, values[key]):
            raw[key] = values[key]
    _keep_legacy_switches_in_step(raw)
    if raw.get("host") or raw.get("endpoint"):
        from . import credentials

        credentials.carry_over_endpoint(path.parent, raw.get("host") or raw.get("endpoint"))
    raw.pop("host", None)
    raw.pop("endpoint", None)
    _atomic_write(path, raw)
    _settings_ok = True
    return load_settings()


LIVE_HOST_KEYS = ("live_comfy_enabled", "live_tunnel_hostname")


def save_live_host_settings(values: dict) -> dict:
    """The Live ComfyUI switch and the named-tunnel hostname (live_tunnel.py). Not web-writable prefs: only the
    /halofuse/live/host routes write them, each validated here."""
    raw, ok = _read_raw()
    if not ok:
        raw = {}
    if isinstance(values.get("live_comfy_enabled"), bool):
        raw["live_comfy_enabled"] = values["live_comfy_enabled"]
    host = values.get("live_tunnel_hostname")
    if isinstance(host, str) and len(host) <= 253 and re.match(r"^[A-Za-z0-9.-]*$", host):
        raw["live_tunnel_hostname"] = host.strip()
    _atomic_write(settings_path(), raw)
    return load_settings()


def _sync_legacy_switches(values: dict, raw: dict) -> None:
    """An older panel saves only keep_warm / unload_models_between_renders: translate them into the new choices
    (without overriding a new key sent in the same request, and without turning Smart into Always)."""
    current = {**DEFAULTS, **raw}
    _migrate_warm_keys(raw, current)
    if "warm_mode" not in values and isinstance(values.get("keep_warm"), bool):
        if not values["keep_warm"]:
            values["warm_mode"] = "off"
        elif current["warm_mode"] == "off":
            values["warm_mode"] = "always"
    if "memory_behavior" not in values and isinstance(values.get("unload_models_between_renders"), bool):
        if values["unload_models_between_renders"]:
            values["memory_behavior"] = "always"
        elif current["memory_behavior"] == "always":
            values["memory_behavior"] = "keep"


def _keep_legacy_switches_in_step(raw: dict) -> None:
    """The old keys stay written (an older bridge reading this file keeps working) and always agree with the new."""
    if raw.get("warm_mode") in WARM_MODES:
        raw["keep_warm"] = raw["warm_mode"] != "off"
    if raw.get("memory_behavior") in MEMORY_BEHAVIORS:
        raw["unload_models_between_renders"] = raw["memory_behavior"] == "always"
    high, low = raw.get("vram_unload_high_pct"), raw.get("vram_unload_low_pct")
    if isinstance(high, int) and isinstance(low, int) and low >= high:
        raw["vram_unload_low_pct"] = max(10, high - 5)   # hysteresis needs low < high


def public_settings() -> dict:
    """Non-secret preferences plus safe credential status flags. Never the endpoint, email or password."""
    s = load_settings()
    out = {k: s.get(k, DEFAULTS.get(k, "")) for k in PUBLIC_KEYS}
    try:
        from . import credentials

        status = credentials.default_store().status()
        out["password_set"] = bool(status.get("password_set"))
        out["credentials_configured"] = bool(status.get("credentials_configured"))
        out["hf_token_set"] = bool(credentials.default_store().hf_token_status().get("hf_token_set"))
    except Exception:  # noqa: BLE001 - status is advisory; never break the settings route
        out["password_set"] = False
        out["credentials_configured"] = False
        out["hf_token_set"] = False
    return out


def make_client(settings: dict | None = None):
    """Deprecated legacy shim: the raw provider client behind a redacting proxy (contract C-1 section 6).

    *settings* is accepted for compatibility and ignored: the endpoint and credentials come from the trusted layer
    only. Raises a branded `provider.BackendError` (a RuntimeError) when HaloFuse is not configured.
    """
    from .provider import cloud_adapter

    return cloud_adapter.legacy_sdk_client()
