"""Single-render orchestration on top of the durable job record (contract C-2).

``submit_render`` stages the workflow + its input files into a temporary folder, submits it through the C-1
provider port, removes the staging folder (X9), records the cloud job in the job store and hands the job to a
``lifecycle.JobWatcher``. Status, logs, cancellation, the runtime limit and cost are owned by ``lifecycle``; this
module keeps the workflow helpers shared with the queue and model sync.

No provider SDK, ComfyUI or bridge-config import at module import time (tests run without them).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

from . import cost as costmod
from . import lifecycle, warm_machine
from .job_store import HaloFuseError, JobStore
from .provider.backend import SubmitSpec

_log = logging.getLogger(__name__)

DEFAULT_MAX_RUNTIME_S = 21600          # 6 h; settings key max_runtime_seconds (C-2 §9)
WALL_CLOCK_MARGIN_S = 600              # provider-side backstop = local limit + 10 min (B2)
DEFAULT_CONTAINER_INACTIVITY_S = 1800  # same value as config.DEFAULT_CONTAINER_INACTIVITY_SECONDS

_MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".sft", ".onnx")


def _apply_model_aliases(workflow: dict) -> tuple[dict, list]:
    """C2 (2026-11-30): the artist's model aliases (Library > aliases: a local file name -> its cloud library name)
    applied to an outgoing workflow. Returns the new workflow and the list of changes - never silent: callers
    record the changes in the job's log. No aliases saved -> the workflow unchanged."""
    from . import model_library
    try:
        aliases = model_library.load_aliases()
    except Exception:  # noqa: BLE001 - an unreadable alias file must not block a render
        _log.warning("model aliases could not be read; sending model names unchanged")
        return workflow, []
    if not aliases:
        return workflow, []
    return model_library.apply_aliases(workflow, aliases)


def _alias_note(changes: list) -> str:
    shown = ", ".join(f"{c['from']} -> {c['to']}" for c in changes[:5])
    more = f" (+{len(changes) - 5} more)" if len(changes) > 5 else ""
    return f"Model aliases applied: {shown}{more}."


def _normalize_model_paths(prompt: dict) -> None:
    """Convert Windows backslashes to forward slashes in model-path inputs.

    ComfyUI on Windows records sub-foldered model names with backslashes (e.g.
    'FLUX2\\model.safetensors'); the cloud runs Linux, where a backslash is a
    literal character, not a path separator. Rewrite those in place so a
    Windows-authored workflow resolves against the Linux /assets mount. The
    assets library must still mirror your local model folder layout.
    """
    if not isinstance(prompt, dict):
        return
    for node in prompt.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            continue
        for key, value in inputs.items():
            if isinstance(value, str) and "\\" in value and value.lower().endswith(_MODEL_EXTS):
                inputs[key] = value.replace("\\", "/")
    # A model the library holds in another sub-folder of the same model folder (model_sync library search).
    from . import model_sync
    model_sync.apply_relocations(prompt)
    # Input files: the cloud reads each one under the name it is staged as (forward slashes, no annotation, output /
    # temp files under their staging folder). Staging plans the rewritten value to the same local file, so this
    # may run before _stage_input_files on the same dict (submit_render and the render queue do).
    from .workflow_analysis import rewrite_input_values
    rewrite_input_values(prompt)


def _batch_count(settings: dict) -> int:
    try:
        return max(1, min(int(settings.get("batch_count") or 1), 100))
    except (TypeError, ValueError):
        return 1


def _build_env(settings: dict, batch_count: int) -> dict:
    return {
        "MODEL_BASE_DIR": settings["model_base_dir"],
        "BATCH_COUNT": str(batch_count),
    }


def _build_chunk_env(settings: dict) -> dict:
    """Env for a manifest-mode (queue chunk) job. batch_count travels per entry
    inside the manifest itself; the runner's manifest branch never reads
    BATCH_COUNT (the runner's run_manifest() takes it from the parsed
    JSON, only the single-workflow fallback path reads the env var), so it is
    intentionally omitted here rather than sent as a value nothing will honour.
    """
    return {"MODEL_BASE_DIR": settings["model_base_dir"]}


# Add video/audio loaders here as one-line entries, e.g. "VHS_LoadVideo": ["video"].
INPUT_FILE_NODES: dict[str, list[str]] = {
    "LoadImage":            ["image"],
    "LoadImageMask":        ["image"],
    "VHS_LoadVideo":        ["video"],
    "VHS_LoadVideoFFmpeg":  ["video"],
    "LoadVideo":            ["file"],
}


class _StagedFile(NamedTuple):
    node_id: str
    class_type: str
    field: str
    src: Path
    dest_rel: str


def _collect_input_files(workflow: dict, input_dir: Path) -> list[_StagedFile]:
    """Pure: scan workflow for input-file references; return planned copies.

    Checks each node whose class_type is in INPUT_FILE_NODES, reads the listed
    widget fields, and builds a _StagedFile record per string value. Non-string
    values (node links such as ["12", 0]) are silently skipped. Values annotated
    [output]/[temp] are skipped with a warning. Subfolder paths are preserved.
    Deduped on dest_rel. No filesystem access — fully unit-testable.
    """
    seen: set[str] = set()
    result: list[_StagedFile] = []
    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        fields = INPUT_FILE_NODES.get(class_type)
        if not fields:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for field in fields:
            value = inputs.get(field)
            if not isinstance(value, str):
                continue
            if value.endswith(" [output]") or value.endswith(" [temp]"):
                _log.warning(
                    "node %s (%s) field %r: %r has an [output]/[temp] annotation; skipping",
                    node_id, class_type, field, value,
                )
                continue
            filename = value[: -len(" [input]")] if value.endswith(" [input]") else value
            filename = filename.replace("\\", "/")
            if filename in seen:
                continue
            seen.add(filename)
            result.append(_StagedFile(
                node_id=node_id,
                class_type=class_type,
                field=field,
                src=input_dir / filename,
                dest_rel=filename,
            ))
    return result


def _missing_inputs_error(missing: list) -> HaloFuseError:
    for sf in missing:
        _log.warning(
            "node %s (%s) field %r: %r not found locally",
            sf.node_id, sf.class_type, sf.field, str(sf.src),
        )
    parts = []
    for sf in missing[:10]:
        name = sf.dest_rel
        for prefix in ("halofuse-output/", "halofuse-temp/"):
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        parts.append(f"'{name}' (node {sf.node_id}, {sf.class_type})")
    more = f" (+{len(missing) - 10} more)" if len(missing) > 10 else ""
    files_text = ", ".join(parts) + more
    return HaloFuseError(
        "input_missing",
        f"HaloFuse could not start this render because input file(s) are missing on this computer: "
        f"{files_text}. Upload or select the file in the node, then try again.",
        400,
    )


def _stage_input_files(workflow: dict, staging_dir: Path) -> None:
    """Copy each planned input file into staging_dir, mirroring its relative path.

    Raises HaloFuseError (400) if any referenced input file does not exist locally. Calls
    folder_paths at runtime (ComfyUI-provided; not importable at module load time).
    """
    import folder_paths  # ComfyUI-provided; available at runtime
    planned = _plan_inputs(workflow, Path(folder_paths.get_input_directory()))
    missing = [sf for sf in planned if not sf.src.exists()]
    if missing:
        raise _missing_inputs_error(missing)
    staged = 0
    for sf in planned:
        dest = staging_dir / sf.dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sf.src, dest)
        _log.info(
            "staged node %s (%s) %s -> %s",
            sf.node_id, sf.class_type, sf.src, sf.dest_rel,
        )
        staged += 1
    _log.info("staged %d input file(s)", staged)


def _stage_chunk_input_files(entries: list[dict], staging_dir: Path, log=None) -> None:
    """Merge every entry's referenced input files into one staging pass for a
    queue chunk's single shared /input mount.

    A dest_rel referenced by more than one workflow in the chunk collapses to
    one copy: ComfyUI has one input directory (not one per workflow), so the
    same filename can only resolve to one physical file at the single moment
    this whole chunk is staged — restaging it twice would just copy the same
    source over itself. That said, this does remove a property the old
    one-job-per-item queue had: each item used to stage lazily, right before
    its own submission, so swapping a same-named input file between queue
    items (deliberately or not) would land the *new* file on the *later*
    item. Staging a whole chunk up front means every workflow in it now sees
    whatever was on disk at chunk-submit time, whichever one referenced it
    first or last. Not treated as an error — reusing one input image (e.g. a
    ControlNet pose) across every item in a batch is a normal, desirable
    pattern this cannot tell apart from an accidental collision — but always
    logged so it is visible.
    """
    if log is None:
        log = lambda _m: None  # noqa: E731
    import folder_paths  # ComfyUI-provided; available at runtime
    input_dir = Path(folder_paths.get_input_directory())

    planned: dict[str, _StagedFile] = {}
    referenced_by: dict[str, list[int]] = {}
    for idx, entry in enumerate(entries, start=1):
        for sf in _plan_inputs(entry["workflow"], input_dir):
            planned[sf.dest_rel] = sf
            referenced_by.setdefault(sf.dest_rel, []).append(idx)

    for dest_rel, item_numbers in referenced_by.items():
        if len(item_numbers) > 1:
            positions = ", ".join(str(n) for n in item_numbers)
            log(f"[bridge] note: {len(item_numbers)} workflows in this batch "
                f"(items {positions}) share input file {dest_rel!r}; each gets "
                "the same content")

    missing = [sf for sf in planned.values() if not sf.src.exists()]
    if missing:
        raise _missing_inputs_error(missing)
    staged = 0
    for sf in planned.values():
        dest = staging_dir / sf.dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sf.src, dest)
        staged += 1
    _log.info("staged %d input file(s) for %d-workflow batch", staged, len(entries))


def _extract_validation_error(lines: list[str]) -> str | None:
    """Pull a human-readable reason out of a ComfyUI prompt-validation rejection.

    The runner prints the raw /prompt 400 body, which carries node_errors with the
    offending input and value (for example a model name not present on /assets).
    """
    for line in lines:
        s = line.strip()
        if '"node_errors"' not in s:
            continue
        try:
            data = json.loads(s)
        except ValueError:
            continue
        msgs = []
        for node_id, info in (data.get("node_errors") or {}).items():
            ctype = info.get("class_type", "node")
            for err in info.get("errors", []):
                detail = err.get("details") or err.get("message") or "invalid"
                if err.get("type") == "value_not_in_list":
                    detail += (" — not found on the cloud. Make sure this model exists "
                               "under /assets at that path; the HaloFuse cloud model library must "
                               "mirror your local model folders.")
                msgs.append(f"{ctype} {node_id}: {detail}")
        if msgs:
            return " | ".join(msgs)
    return None





def _close(client) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


# ---- settings + submit ------------------------------------------------------------------------------------------

def _load_settings() -> dict:
    from .config import load_settings  # lazy: config imports the provider SDK on some branches
    return load_settings()


def _container_inactivity_s(settings: dict) -> int:
    from .config import container_inactivity_seconds
    return int(container_inactivity_seconds(settings))


def _plan_inputs(workflow: dict, input_dir: Path):
    """H-a: WS5 node-definition driven planning (X2: fail closed if workflow_analysis cannot be imported)."""
    try:
        from .workflow_analysis import plan_inputs  # type: ignore[attr-defined]  # WS5
    except Exception as exc:  # noqa: BLE001
        _log.error("workflow_analysis unavailable during input planning (%s); failing closed", type(exc).__name__)
        raise HaloFuseError(
            "input_check_unavailable",
            "HaloFuse could not verify the workflow's input files, so the render was not sent.",
            500,
        ) from None
    return list(plan_inputs(workflow, input_dir))


def _job_env(settings: dict, base: dict, *, max_runtime_s: int, preview_mode: str | None, nonce: str,
             preview_method: str | None = None) -> dict:
    """Env for a cloud job: the base contract + the runner-side runtime backstop + WS4 launch preset (R-WS4-4)."""
    env = dict(base)
    env["JOB_TIMEOUT_SECONDS"] = str(int(max_runtime_s))
    from . import user_nodes

    env.update(user_nodes.job_env(settings))   # the artist's own custom nodes (empty when not supported)
    # Housekeeping between the workflows of one job (runner hf/housekeeping.py; default: clean on, models kept).
    # Only a non-default choice is sent; images without housekeeping ignore both variables.
    if settings.get("clean_between_renders") is False:
        env["HF_CLEAN_BETWEEN"] = "0"
    memory = warm_machine.memory_behavior(settings)   # keep | auto | always (L9.340)
    if memory == "always":
        env["HF_UNLOAD_BETWEEN"] = "1"                  # images before L9.340 understand only this switch
    if memory != "keep":
        env["HF_MEMORY_MODE"] = memory
    if memory == "auto":
        env["HF_VRAM_HIGH_PCT"] = str(warm_machine.percent_setting(settings, "vram_unload_high_pct", 90))
        env["HF_VRAM_LOW_PCT"] = str(warm_machine.percent_setting(settings, "vram_unload_low_pct", 75))
    try:
        from . import presets  # type: ignore[attr-defined]  # WS4
    except ImportError:
        return env
    env.update(presets.job_env(settings.get("launch_preset") or "safe",
                               extra_args=settings.get("comfy_extra_args") or None,
                               extra_env=settings.get("extra_env") or None,
                               preview=(preview_mode or settings.get("preview_mode")) == "live", nonce=nonce,
                               oom_ladder=settings.get("oom_ladder") or None,   # R-WS4-9
                               preview_method=preview_method or settings.get("preview_method") or None,
                               ignore_cache=settings.get("ignore_cache") is True))
    return env


def new_event_nonce() -> str:
    """Per-job token that authenticates the runner's [hf] event lines (C-3); not a secret."""
    return secrets.token_hex(8)


def build_tags(store: JobStore, job_id: str) -> tuple:
    """Cloud job tags (C-2 §1): re-discovery after a lost store and the own-jobs filter."""
    return ("halofuse", store.install_tag, f"hf-job-{job_id}")


def max_runtime_for(settings: dict, override=None) -> int:
    value = override if override not in (None, "") else settings.get("max_runtime_seconds")
    try:
        value = int(float(value)) if value not in (None, "") else DEFAULT_MAX_RUNTIME_S
    except (TypeError, ValueError):
        value = DEFAULT_MAX_RUNTIME_S
    return max(1, value)


def stage_and_submit(backend, *, settings: dict, instance_type: str, files: dict, workflows_for_inputs: list,
                     env: dict, tags: tuple, max_wall_clock_s: int | None, instance_handle: str | None = None,
                     log=None):
    """Write ``files`` + referenced input files into a temp dir, submit through the port, always remove the dir.

    The temp dir holds copies of the artist's input images/videos, so it is deleted whether submit succeeds or
    fails (X9). The C-1 adapter uploads ``input_dir`` inside ``submit``; nothing reads it afterwards.
    """
    tmp = Path(tempfile.mkdtemp(prefix="halofuse-input-"))
    try:
        for name, text in files.items():
            (tmp / name).write_text(text, encoding="utf-8")
        if "workflow.json" in files:
            for wf in workflows_for_inputs:
                _stage_input_files(wf, tmp)
        else:
            _stage_chunk_input_files([{"workflow": wf} for wf in workflows_for_inputs], tmp, log=log)
        spec = SubmitSpec(
            image=settings["image"], command=tuple(settings["command"]),
            instance_type=instance_type, env=dict(env), input_dir=tmp,
            max_wall_clock_s=max_wall_clock_s, container_inactivity_s=_container_inactivity_s(settings),
            tags=tuple(tags), instance_handle=instance_handle,
            assets_path=settings.get("assets_library_path") or None,
            assets_space=settings.get("assets_library_space") or None,
            image_affinity=settings.get("image_affinity") or None,
        )
        return backend.submit(spec)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_CLIENT_REFS: dict[str, str] = {}
_CLIENT_REF_LOCK = threading.Lock()


def submit_render(workflow: dict, *, instance_type: str | None = None, render_repeats=None, max_runtime_s=None,
                  max_job_cost_usd=None, label: str = "Render", client_ref: str | None = None,
                  preview_mode: str | None = None, store: JobStore | None = None, policy: lifecycle.LifecyclePolicy | None = None,
                  start_watcher: bool = True, preview_method: str | None = None, ui_workflow: dict | None = None,
                  workflow_name: str | None = None) -> dict:
    """Submit one render. Returns the job record. Raises HaloFuseError (branded) on failure."""
    if not isinstance(workflow, dict) or not workflow:
        raise HaloFuseError("bad_request", "No workflow provided.", 400)
    store = lifecycle._store(store)
    if preview_method not in (None, "", "none", "latent2rgb", "taesd"):
        raise HaloFuseError("bad_request", "The step preview must be Off, Fast or Detailed.", 400)
    if client_ref:
        with _CLIENT_REF_LOCK:
            known = _CLIENT_REFS.get(client_ref) or store.find_by_client_ref(client_ref)
        if known and store.get(known):
            return store.get(known)
    settings = _load_settings()
    policy = policy or lifecycle.default_policy(settings)
    costmod.check_daily_cap(store, settings, time.time())
    _normalize_model_paths(workflow)
    workflow, alias_changes = _apply_model_aliases(workflow)
    workflow, auto_added = with_auto_previews(workflow, settings)
    workflow, latent_added = with_latent_checkpoints(workflow, settings)
    sku = instance_type or settings.get("instance_type")
    repeats = _batch_count({"batch_count": render_repeats if render_repeats is not None
                            else settings.get("batch_count")})
    max_rt = max_runtime_for(settings, max_runtime_s)
    cap = costmod.setting_number({"v": max_job_cost_usd}, "v") if max_job_cost_usd not in (None, "") \
        else costmod.setting_number(settings, "max_job_cost_usd")
    wf_text = json.dumps(workflow)
    nonce = new_event_nonce()
    rec = store.create(kind="render", label=label or "Render", fields={
        "client_ref": client_ref, "render_repeats": repeats, "event_nonce": nonce,
        "preview_mode": preview_mode if preview_mode in ("none", "check", "draft", "live", "final") else None,
        "preview_method": preview_method or settings.get("preview_method") or "latent2rgb",
        "cloud": {"instance_type": sku},
        "workflow": {"sha256": hashlib.sha256(wf_text.encode("utf-8")).hexdigest(), "path": "workflow.json"},
        "limits": {"max_runtime_s": max_rt, "max_wall_clock_s_sent": max_rt + WALL_CLOCK_MARGIN_S,
                   "max_job_cost_usd": cap},
        "workflow_name": _workflow_name(workflow_name), "auto_preview": auto_added or None,
        "ignore_cache": settings.get("ignore_cache") is True,
        # the runtime contract this render ran on (provider/image_contract.py name): the Live tab tells whether that
        # image relays live previews at all (live_previews.runtime_support)
        "runtime": settings.get("runtime_image") or None,
    })
    job_id = rec["job_id"]
    _write_ui_workflow(store, job_id, ui_workflow)
    if client_ref:
        with _CLIENT_REF_LOCK:
            _CLIENT_REFS[client_ref] = job_id
    store.write_file(job_id, "workflow.json", wf_text)
    if alias_changes:
        store.append_event(job_id, "note", text=_alias_note(alias_changes), data={"model_aliases": alias_changes})
    if auto_added:
        store.append_event(job_id, "note", text=f"Auto-preview: {len(auto_added)} one-frame preview(s) added to the "
                                                f"cloud copy of the workflow (your graph is unchanged).",
                           data={"auto_preview": auto_added})
    if latent_added:
        store.append_event(job_id, "note", text=f"Latent checkpoints: {len(latent_added)} SaveLatent node(s) added "
                                                "to the cloud copy before VAE decode (your graph is unchanged).",
                           data={"latent_checkpoints": len(latent_added)})
    store.append_event(job_id, "note", text=f"Render created on {sku} ({repeats} render repeat(s), "
                                            f"maximum runtime {max_rt} s).")
    def send(handle):
        backend = None
        try:
            backend = lifecycle.open_backend(settings)
            _record_rate(store, job_id, backend, sku)
            return stage_and_submit(
                backend, settings=settings, instance_type=sku, files={"workflow.json": wf_text},
                workflows_for_inputs=[workflow],
                env=_job_env(settings, _build_env(settings, repeats), max_runtime_s=max_rt,
                             preview_mode=preview_mode, nonce=nonce, preview_method=preview_method),
                tags=build_tags(store, job_id),
                max_wall_clock_s=max_rt + WALL_CLOCK_MARGIN_S, instance_handle=handle)
        finally:
            if backend is not None:
                lifecycle.close_backend(backend)

    try:
        where, handle = warm_machine.route(job_id, sku, store=store, settings=settings)
    except Exception as exc:  # noqa: BLE001 - session affinity "required" and no warm machine
        err = lifecycle.as_halofuse_error(exc)
        lifecycle._fail_without_cloud(store, job_id, err.code, err.message)
        raise err from None
    if where == "wait":  # the warm machine is starting: submit when it is ready (the record shows why it waits)
        threading.Thread(target=_send_when_warm, args=(store, job_id, sku, settings, send, policy, start_watcher),
                         daemon=True, name=f"halofuse-warm-wait-{job_id[:8]}").start()
        return store.get(job_id)
    try:
        ref = send(handle)
    except Exception as exc:  # noqa: BLE001
        err = lifecycle.as_halofuse_error(exc)
        lifecycle._fail_without_cloud(store, job_id, err.code, err.message)
        raise err from None
    return _attach_cloud_job(store, job_id, ref, sku, policy=policy, start_watcher=start_watcher, warm=bool(handle))


def _cancel_requested(store: JobStore, job_id: str) -> bool:
    rec = store.get(job_id) or {}
    return (rec.get("cancel") or {}).get("state") == "cancel_requested"


def _cancel_unsubmitted(store: JobStore, job_id: str) -> None:
    """Stop was pressed while the render waited for the warm machine: it never reached the cloud (nothing billed)."""
    def fn(r):
        r["cancel"].update(state="cancel_confirmed", confirmed_at=time.time())
        r["outcome"] = "cancelled"
    store.mutate(job_id, fn)
    store.append_event(job_id, "cancel", text="Stopped before it was sent to the cloud; nothing was billed.",
                       data={"state": "cancel_confirmed"})
    if store.get(job_id).get("state") not in ("finalizing",):
        lifecycle.transition(store, job_id, "finalizing", note="cancelled")
    lifecycle.transition(store, job_id, "cancelled")


def _send_when_warm(store: JobStore, job_id: str, sku: str, settings: dict, send, policy, start_watcher) -> None:
    """Deferred submit of a render that waits for the warm machine. Never raises (the record carries any failure)."""
    try:
        handle = warm_machine.wait_ready(store=store, should_stop=lambda: _cancel_requested(store, job_id))
        if _cancel_requested(store, job_id):
            _cancel_unsubmitted(store, job_id)
            return
        if handle is None:
            if str(settings.get("session_affinity") or "preferred").lower() == "required":
                lifecycle._fail_without_cloud(store, job_id, "session_failed",
                                              "The warm cloud machine did not start, so this render was not sent.")
                return
            why = warm_machine.last_failure(store)
            store.append_event(job_id, "note", level="warning", data={"code": "warm_unavailable"},
                               text="The warm machine did not start; this render runs on its own machine."
                                    + (f" Reason: {why}" if why else ""))
        ref = send(handle)
    except Exception as exc:  # noqa: BLE001
        err = lifecycle.as_halofuse_error(exc)
        lifecycle._fail_without_cloud(store, job_id, err.code, err.message)
        return
    _attach_cloud_job(store, job_id, ref, sku, policy=policy, start_watcher=start_watcher, warm=bool(handle))


def with_auto_previews(workflow: dict, settings: dict) -> tuple[dict, list]:
    """The cloud copy with the opt-in auto-previews (auto_preview.py); the workflow itself when off or on error."""
    mode = settings.get("auto_preview") or "off"
    if mode == "off":
        return workflow, []
    try:
        from . import auto_preview, node_board
        return auto_preview.apply(workflow, mode, node_board.default_defs(workflow))
    except Exception as exc:  # noqa: BLE001 - a preview helper never blocks the render
        _log.warning("HaloFuse auto-preview skipped (%s)", type(exc).__name__)
        return workflow, []


def with_latent_checkpoints(workflow: dict, settings: dict) -> tuple[dict, list]:
    """Opt-in F2: add SaveLatent before core VAE decode nodes on the cloud copy; unchanged when off or on error."""
    if settings.get("latent_checkpoints") is not True:
        return workflow, []
    try:
        from . import draft, routes_preflight
        from . import workflow_analysis as wa
        snap = wa.load_snapshot(routes_preflight.runtime_snapshot_profile(settings))
        res = draft.insert_latent_checkpoints(workflow, snapshot=snap)
        if res.problems or not res.changes:
            return workflow, []
        return res.workflow, res.changes
    except Exception as exc:  # noqa: BLE001 - a recovery helper never blocks the render
        _log.warning("HaloFuse latent checkpoints skipped (%s)", type(exc).__name__)
        return workflow, []


_UI_WORKFLOW_MAX = 8 * 1024 * 1024


def _workflow_name(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().replace("\\", "/")[-200:]


def _write_ui_workflow(store: JobStore, job_id: str, ui_workflow) -> None:
    """The frontend graph (titles, layout) kept locally for the organised copy; never sent to the cloud."""
    if not isinstance(ui_workflow, dict):
        return
    try:
        text = json.dumps(ui_workflow)
    except (TypeError, ValueError):
        return
    if len(text) <= _UI_WORKFLOW_MAX:
        store.write_file(job_id, "workflow_ui.json", text)


def _record_rate(store: JobStore, job_id: str, backend, sku: str) -> None:
    try:
        est = backend.estimate(sku)
        rate = getattr(est, "rate_per_hour_usd", None)
    except Exception:  # noqa: BLE001 - an unpriced SKU must not block the render
        rate = None
    if rate is None:
        store.append_event(job_id, "note", level="warning", text="No price is available for this GPU type; "
                                                                 "the cost estimate stays empty.",
                           data={"code": "rate_unavailable"})
    store.update(job_id, cost={"rate_per_hour_usd": rate})


def _attach_cloud_job(store: JobStore, job_id: str, ref, sku: str, *, policy=None, start_watcher=True,
                      warm: bool = False) -> dict:
    cid = getattr(ref, "job_id", None)

    def fn(r):
        r["cloud"]["job_ids"].append(cid)
        r["cloud"]["current_job_id"] = cid
        r["cloud"]["status"] = getattr(ref, "status", None)
        if warm:
            r["cloud"]["instance_handle_set"] = True
        r["submitted_at"] = time.time()
    rec = store.mutate(job_id, fn)
    if warm:
        warm_machine.attach(job_id, store)
    store.append_event(job_id, "submit", text="Submitted to the HaloFuse cloud.",
                       data={"cloud_job_id": cid, "instance_type": sku})
    if (rec.get("cancel") or {}).get("state") == "cancel_requested" and rec["cancel"].get("mode") == "now":
        lifecycle._issue_backend_cancel(store, job_id, policy=policy)  # Stop was pressed while the render was being submitted
    else:
        lifecycle._advance(store, job_id, lifecycle._provider_state(getattr(ref, "status", None), False))
    if start_watcher:
        lifecycle.start_watch(job_id, store=store, policy=policy)
    return store.get(job_id)
