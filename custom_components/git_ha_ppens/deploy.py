"""LOCAL PATCH (tycstation): apply a pull — restart, reload, or nothing.

The decision needs each file's old text, which only git holds, and a failed
reload must fall back to a restart, which an automation cannot catch; hence
it is done here rather than in an automation on the pull event.

A pulled ESPHome node config is compiled and flashed over the air after the
apply, through HA's own ESPHome dashboard link (the firmware update entities'
path to the Device Builder), one node at a time; the first failure stops the
rest and raises a notification (async_flash_esphome).
"""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .apply_plan import ESPHOME_ALL, ESPHOME_DIR, HA_WRITTEN, Plan, build_plan, read_changes
from .const import DOMAIN
from .git_manager import GitManager

_LOGGER = logging.getLogger(__name__)
_LOCK = f"{DOMAIN}_apply_lock"
# The commit HA runs: HEAD at boot, then each applied plan's head; pulls diff from it.
APPLIED = f"{DOMAIN}_applied_head"
# Set when an apply ends without a restart it needed: the base..merged range then
# holds pulled changes too, so every plan restarts until HA has (boot clears it).
RESTART_OWED = f"{DOMAIN}_restart_owed"
# Set when a reload in KEEP_ON_REFUSED_RELOAD refuses pulled files: APPLIED stays put,
# so a later pull plans base..merged as box-side (skipping HA_WRITTEN). Every reload,
# dashboard and pre-reload helper snapshot from the refused pull stays owed until an
# apply completes (boot clears it).
RELOADS_OWED = f"{DOMAIN}_reloads_owed"
REFUSED_ID = f"{DOMAIN}_restart_refused"
RELOAD_REFUSED_ID = f"{DOMAIN}_reload_refused"
# Reloads that validate their files whole and keep the last good state in memory
# on HomeAssistantError; restarting Core would fail their setup at boot instead.
KEEP_ON_REFUSED_RELOAD = frozenset({("tyc_lightdesk", "reload")})
RELOAD_TIMEOUT = 300
# ESPHome nodes a pull changed and that are not flashed yet; a restart resumes them.
ESPHOME_STORE = f"{DOMAIN}.esphome_owed"
ESPHOME_LOCK = f"{DOMAIN}_esphome_lock"
ESPHOME_QUEUE_LOCK = f"{DOMAIN}_esphome_queue_lock"
ESPHOME_GUARD = f"{DOMAIN}_esphome_guard"
ESPHOME_GIT = f"{DOMAIN}_esphome_git"
ESPHOME_WAIT = f"{DOMAIN}_esphome_wait"
ESPHOME_FAILED_ID = f"{DOMAIN}_esphome_failed"
ESPHOME_NOTIFY = f"{DOMAIN}_esphome_notify"
ESPHOME_STATUS_SIGNAL = f"{DOMAIN}_esphome_status"
ESPHOME_NOTIFY_LOCK = f"{DOMAIN}_esphome_notify_lock"
ESPHOME_NOTIFY_TAG = "git-ha-ppens-esphome"
EVENT_ESPHOME = f"{DOMAIN}_esphome"
COMPILE_TIMEOUT = 1800  # a first build after an ESPHome bump compiles the framework
UPLOAD_TIMEOUT = 600
# The Device Builder keeps its firmware job queue in this file of its config directory, which is
# HA's esphome/ (as in the ESPHome add-on). An upload HA stopped waiting for keeps running there;
# its own job status says when it has finished. HA's dashboard link has no job-status read.
BUILDER_JOBS = ".device-builder.json"
BUILDER_DONE = ("completed", "failed", "cancelled")
ESPHOME_SETTLE = f"{DOMAIN}_esphome_settle"
UPLOAD_SETTLE_POLL = 60
UPLOAD_HELD = "an ESPHome upload may still be running in the Device Builder"
ONLINE_TIMEOUT = 300  # the new firmware has to boot and reconnect to HA's API
ONLINE_POLL = 1
# ESPHome safe_mode marks the default boot good after one minute. A single
# reconnect does not prove that the application survived that startup interval.
BOOT_STABLE_SECONDS = 60
# Home Assistant's Marketplace (built in since 2026.11) books an installed version only when it
# installs it itself and never reads manifest.json: an integration git updated stays listed as
# an update. Before a restart it installs what git already carries, which writes the same files.
MARKETPLACE = "marketplace"
_REPOSITORY = re.compile(r"https://github\.com/([^/]+/[^/?#]+)")
# Template, platform, rest and intent_script reloads report bad config only here.
WATCHED_LOGGERS = (
    "homeassistant.config",
    "homeassistant.helpers.reload",
    "homeassistant.setup",
)


async def async_init_applied(hass: HomeAssistant, git: GitManager) -> None:
    """Once per run, before the first pull: at boot HA has just loaded HEAD. ESPHome
    nodes a restart cut off (or a pull before it owed) are flashed once HA has started."""
    hass.data[ESPHOME_GIT] = git
    if not hass.data.get(APPLIED):
        hass.data[APPLIED] = await git.get_head_sha()
        async_schedule_esphome(hass)


def _merge_owed_reloads(hass: HomeAssistant, plan: Plan) -> None:
    """Carry reloads, dashboards and helper checks owed from an earlier refused apply."""
    if not (owed := hass.data.get(RELOADS_OWED)):
        return
    for action in owed["reloads"]:
        if action not in plan.reloads:
            plan.reloads.append(action)
    for path in owed["dashboards"]:
        if path not in plan.dashboards:
            plan.dashboards.append(path)
    for ref in owed["helpers"]:
        if ref not in plan.helpers:
            plan.helpers.append(ref)
    for ref in owed["gone"]:
        if ref not in plan.gone:
            plan.gone.append(ref)
    for reason in owed["reasons"]:
        if reason not in plan.reasons:
            plan.reasons.append(reason)


async def async_plan_pull(hass: HomeAssistant, git: GitManager, pre_pull_head: str) -> Plan:
    """Plan box-side commits since the last apply (minus files HA wrote) and the
    pull itself; a plan that cannot be built restarts."""
    plan = Plan()
    if owed := hass.data.get(RESTART_OWED):
        plan.add("(pull)", f"a restart is still owed ({owed})", None)
    _merge_owed_reloads(hass, plan)
    try:
        plan.head = await git.get_head_sha()
        base = hass.data.get(APPLIED) or pre_pull_head
        merged = getattr(git, "last_pre_merge_head", "") or pre_pull_head
        changes: list[tuple[str, str | None, str | None]] = []
        # Box-side commits: HA wrote some files itself, and an ESPHome node edited
        # box-side was edited (and installed) in the Device Builder; only a pull flashes.
        for start, end, skip, box in ((base, merged, HA_WRITTEN, True), (merged, plan.head, (), False)):
            if start != end:
                paths = await git.diff_name_only(start, end, strict=True)
                paths = [p for p in paths if p not in skip and not (box and p.startswith(ESPHOME_DIR))]
                changes += await read_changes(git, start, end, paths)
        return await hass.async_add_executor_job(build_plan, changes, plan)
    except Exception as err:  # noqa: BLE001 - fail closed on anything unexpected
        plan.add("(pull)", f"planning failed: {type(err).__name__}: {err}", None)
        return plan


class _Errors(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage()[:300])


def _outside_new_config(hass: HomeAssistant, before: dict[str, str]) -> str | None:
    """A changed helper whose old value its new config rejects: a reload keeps it
    (or clamps it, or leaves the select unknown) where a restart's restore resets it."""
    for entity_id, old in before.items():
        if (state := hass.states.get(entity_id)) is None:
            continue
        attrs, domain = state.attributes, entity_id.split(".", 1)[0]
        try:
            if domain == "input_select":
                valid = old in attrs.get("options", [])
            elif domain == "input_number":
                valid = attrs["min"] <= float(old) <= attrs["max"]
            elif domain == "input_text":
                valid = attrs.get("min", 0) <= len(old) <= attrs.get("max", 255)
            else:
                valid = True
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            return f"{entity_id}: {old!r} is outside its new config"
    return None


def _helper_entities(hass: HomeAssistant, refs: list[str]) -> dict[str, str | None]:
    """Entity id per `<domain>.<yaml key>`; YAML helpers register unique_id = key."""
    registry = er.async_get(hass)
    entities: dict[str, str | None] = {}
    for ref in refs:
        domain, key = ref.split(".", 1)
        entities[ref] = registry.async_get_entity_id(domain, domain, key)
    return entities


def _unreachable_helper(hass: HomeAssistant, plan: Plan) -> str | None:
    """A changed helper without an entity, or a changed/removed one renamed in the registry:
    a rename since boot unlinks it from its collection (helpers/collection.py), so the
    reload never updates or removes it."""
    entities = _helper_entities(hass, [*plan.helpers, *plan.gone])
    for ref, entity_id in entities.items():
        if entity_id is None and ref in plan.helpers:
            return f"{ref} has no registered entity to check"
        if entity_id not in (None, ref):
            return f"{ref} is renamed to {entity_id}, which a reload may not reach"
    return None


async def _reload(hass: HomeAssistant, plan: Plan) -> tuple[str | None, list[str], list[str]]:
    """Run reloads in order; return (restart failure, non-restarting reload refusals, deferred reloads)."""
    refused: list[str] = []
    deferred: list[str] = []
    if unreachable := _unreachable_helper(hass, plan):
        return unreachable, refused, deferred
    entities = _helper_entities(hass, plan.helpers)
    current_before = {
        entity_id: state.state
        for entity_id in entities.values()
        if (state := hass.states.get(entity_id))
        and state.state not in ("unknown", "unavailable")
    }
    prior_owed = hass.data.get(RELOADS_OWED)
    before = {**current_before, **(prior_owed["before"] if prior_owed else {})}
    errors = _Errors()
    loggers = [logging.getLogger(name) for name in WATCHED_LOGGERS]
    for watched in loggers:
        watched.addHandler(errors)
    try:
        ordered = plan.ordered_reloads()
        for idx, (domain, service) in enumerate(ordered):
            try:
                async with asyncio.timeout(RELOAD_TIMEOUT):
                    await hass.services.async_call(domain, service, blocking=True)
            except HomeAssistantError as err:
                msg = f"{domain}.{service} raised {type(err).__name__}: {err}"
                if (domain, service) in KEEP_ON_REFUSED_RELOAD and not isinstance(err, ServiceNotFound):
                    refused.append(msg)
                    deferred.extend(f"{d}.{s}" for d, s in ordered[idx + 1 :])
                    if plan.dashboards:
                        deferred.append("YAML dashboards")
                    hass.data[RELOADS_OWED] = {
                        "reloads": list(plan.reloads),
                        "dashboards": list(plan.dashboards),
                        "helpers": list(plan.helpers),
                        "gone": list(plan.gone),
                        "reasons": [
                            r
                            for r in plan.reasons
                            if not r.startswith("(owed) ")
                        ]
                        or ["(owed) refused reload pending retry"],
                        "before": before,
                    }
                    # Return immediately so dashboard refresh or _outside_new_config cannot
                    # restart Core while the refused files still sit on disk.
                    return None, refused, deferred
                return msg, refused, deferred
            except Exception as err:  # noqa: BLE001 - any failure, timeout included, restarts
                return f"{domain}.{service} raised {type(err).__name__}: {err}", refused, deferred
            if errors.messages:
                return f"{domain}.{service} logged: {errors.messages[0]}", refused, deferred
        if plan.dashboards:
            # This is the same force-load used by Lovelace's Refresh action. It
            # replaces the server cache before emitting lovelace_updated, which
            # makes existing non-editing browser tabs fetch the new configuration.
            # Match dashboard roots when possible; an included fragment has no
            # exposed dependency list, so it refreshes every YAML dashboard.
            # An !include change need not alter the root file's mtime. Storage
            # dashboards and frontend JS/CSS resources are untouched.
            from homeassistant.components.lovelace.const import LOVELACE_DATA  # noqa: PLC0415
            from homeassistant.components.lovelace.dashboard import LovelaceYAML  # noqa: PLC0415

            if (data := hass.data.get(LOVELACE_DATA)) is None:
                return "YAML dashboard refresh: lovelace is not loaded", refused, deferred
            dashboards = [d for d in data.dashboards.values() if isinstance(d, LovelaceYAML)]
            changed = {hass.config.path(path) for path in plan.dashboards}
            includes = bool(changed - {d.path for d in dashboards})
            try:
                async with asyncio.timeout(RELOAD_TIMEOUT):
                    for dashboard in dashboards:
                        if includes or dashboard.path in changed:
                            await dashboard.async_load(force=True)
            except Exception as err:  # noqa: BLE001 - same fallback as service reloads
                return f"YAML dashboard refresh raised {type(err).__name__}: {err}", refused, deferred
            if errors.messages:
                return f"YAML dashboard refresh logged: {errors.messages[0]}", refused, deferred
        return _outside_new_config(hass, before), refused, deferred
    finally:
        for watched in loggers:
            watched.removeHandler(errors)


async def _restart(hass: HomeAssistant, why: list[str]) -> None:
    # A pull can arrive while another pull's background firmware task is active.
    # Serialise our restart with that task, including its boot verification.
    async with hass.data.setdefault(ESPHOME_LOCK, asyncio.Lock()):
        state = await _esphome_store(hass).async_load() or {}
        if state.get("active"):
            hass.data[RESTART_OWED] = UPLOAD_HELD
            _LOGGER.error("Pull apply: restart held: %s", UPLOAD_HELD)
            persistent_notification.async_create(
                hass,
                "Home Assistant has not restarted to apply the pulled changes because "
                f"the upload of {state['active']} may still be running in the Device Builder. "
                "It restarts by itself once the Device Builder reports that upload finished.",
                title="git-ha-ppens: Restart held by ESPHome upload",
                notification_id=REFUSED_ID,
            )
            _watch_upload(hass)
            return
        await _restart_now(hass, why)


def _git_carries(directory: str) -> tuple[set[str], str] | None:
    """The GitHub repositories (lower case) the integration in a directory names in issue_tracker
    or documentation, and its version; None without a manifest that carries a version."""
    try:
        data = json.loads(Path(directory, "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        return None
    named = {
        match[1].lower()
        for key in ("issue_tracker", "documentation")
        if (match := _REPOSITORY.match(str(data.get(key) or "")))
    }
    return named, data["version"]


async def _book_marketplace(hass: HomeAssistant) -> None:
    """Write into the Marketplace's record the version git installed, for each integration it
    still offers in exactly that version. Nothing is downloaded and no file is touched: git
    already put the files there. Until v0.7.0.13 this went through update.install, which
    replaced the directory first: a commit by the file watcher in between, a file a second
    writer added, a timeout during the extraction or a release published meanwhile could lose
    a patch or book another version (review of 2026-12-02).

    The record is the Marketplace's own state (homeassistant/components/marketplace, read in
    2026.11.3 and 2026.12.0): it offers no call that books without installing. Whatever is
    not as expected there books nothing and is logged. Never stops the restart."""
    try:
        for entry in hass.config_entries.async_entries(MARKETPLACE):
            if (manager := getattr(entry, "runtime_data", None)) is None:
                continue
            booked: list[str] = []
            for repository in manager.repositories.list_installed:
                data = repository.data
                offered = repository.display_available_version
                # No domain: not an integration. No installed version: it follows a branch.
                if not data.domain or not data.installed_version or not repository.pending_update:
                    continue
                carried = await hass.async_add_executor_job(
                    _git_carries, hass.config.path("custom_components", data.domain)
                )
                if (
                    carried is None
                    or data.full_name.lower() not in carried[0]
                    or carried[1].removeprefix("v") != offered.removeprefix("v")
                ):
                    continue
                data.installed_version = offered
                booked.append(f"{data.domain} {offered}")
            if booked:
                await manager.data.async_write()
                _LOGGER.info("Pull apply: the Marketplace's record now carries what git installed: %s", ", ".join(booked))
    except Exception as err:  # noqa: BLE001 - the Marketplace's internals; the badge stays, the restart goes on
        _LOGGER.warning("Pull apply: the Marketplace's record was not written: %s: %s", type(err).__name__, err)


async def _restart_now(hass: HomeAssistant, why: list[str]) -> None:
    await _book_marketplace(hass)
    _LOGGER.warning("Pull apply: restarting Home Assistant (%s)", "; ".join(why))
    try:
        await hass.services.async_call("homeassistant", "restart", blocking=True)
    except Exception as err:  # noqa: BLE001 - the core refuses on invalid config
        hass.data[RESTART_OWED] = str(err)[:200] or type(err).__name__  # '' would read as none owed
        _LOGGER.error("Pull apply: restart refused, the pull is not live: %s", err)
        persistent_notification.async_create(
            hass,
            f"Home Assistant refused the restart a pulled change needs, so it is "
            f"not live; every later pull restarts until one succeeds.\n\n{err}\n\n"
            + "\n".join(f"- {reason}" for reason in why),
            title="git-ha-ppens: Restart refused",
            notification_id=REFUSED_ID,
        )


async def async_apply(hass: HomeAssistant, plan: Plan) -> str:
    """Apply a plan, serialised; returns nothing, reloaded, refused, restart or skipped.
    Its ESPHome nodes are owed first, then flashed now or after the restart."""
    await async_queue_esphome(hass, plan.esphome)
    outcome = await _apply(hass, plan)
    if plan.esphome and (outcome != "restart" or hass.data.get(RESTART_OWED)):
        async_schedule_esphome(hass)
    return outcome


async def _apply(hass: HomeAssistant, plan: Plan) -> str:
    async with hass.data.setdefault(_LOCK, asyncio.Lock()):
        if hass.state is not CoreState.running:
            return "skipped"
        _merge_owed_reloads(hass, plan)
        why = plan.reasons
        refused: list[str] = []
        deferred: list[str] = []
        if plan.restart:
            failure: str | None = "restart planned"
        elif owed := hass.data.get(RESTART_OWED):  # a plan made before the refusal
            failure = f"a restart is still owed ({owed})"
        elif missing := [a for a in plan.ordered_reloads() if not hass.services.has_service(*a)]:
            failure = f"{missing[0][0]}.{missing[0][1]} is not loaded"
        elif plan.reloads or plan.dashboards:
            failure, refused, deferred = await _reload(hass, plan)
        else:
            failure = None
        if failure is None and refused:
            _LOGGER.error(
                "Pull apply: reload refused, last good state stays (%s)",
                "; ".join([*why, *refused]),
            )
            deferred_note = (
                f"\n\nDeferred until the refused reload succeeds: {', '.join(deferred)}"
                if deferred
                else ""
            )
            persistent_notification.async_create(
                hass,
                "Home Assistant kept its last good in-memory tables instead of restarting "
                "because a reload refused the pulled files; fix them and pull again.\n\n"
                + "\n".join(refused)
                + deferred_note
                + "\n\n"
                + "\n".join(f"- {reason}" for reason in why),
                title="git-ha-ppens: Reload refused",
                notification_id=RELOAD_REFUSED_ID,
            )
            return "refused"
        if failure is None:
            if hass.data.pop(RELOADS_OWED, None) is not None or any(
                action in KEEP_ON_REFUSED_RELOAD for action in plan.reloads
            ):
                persistent_notification.async_dismiss(hass, RELOAD_REFUSED_ID)
            if plan.head:
                hass.data[APPLIED] = plan.head
            outcome = "reloaded" if plan.reloads or plan.dashboards else "nothing"
            _LOGGER.info("Pull apply: %s (%s)", outcome, "; ".join(why) or "no change")
            return outcome
        if not plan.restart:
            why = [*why, *refused, failure]
        await _restart(hass, why)
        return "restart"


@callback
def async_schedule_apply(hass: HomeAssistant, plan: Plan) -> None:
    """Apply now, or once started: a pull during startup lands after YAML loaded."""

    async def _apply(hass: HomeAssistant) -> None:
        await async_apply(hass, plan)

    async_at_started(hass, _apply)


def _esphome_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    return Store(hass, 1, ESPHOME_STORE)


async def async_queue_esphome(hass: HomeAssistant, configurations: list[str]) -> None:
    """Owe these node configs (or ESPHOME_ALL) a flash; persisted across restarts."""
    if not configurations:
        return
    async with hass.data.setdefault(ESPHOME_QUEUE_LOCK, asyncio.Lock()):
        store = _esphome_store(hass)
        state = await store.async_load() or {}
        state["owed"] = sorted({*state.get("owed", []), *configurations})
        # A later change or the explicit retry service starts a new attempt;
        # already-scheduled tasks cannot clear a stopped batch themselves.
        if not state.get("active"):
            state.pop("failure", None)
        await store.async_save(state)


async def _save_esphome(hass: HomeAssistant, **changes: Any) -> None:
    """Update the running batch without losing nodes queued by another pull."""
    async with hass.data.setdefault(ESPHOME_QUEUE_LOCK, asyncio.Lock()):
        store = _esphome_store(hass)
        await store.async_save({**(await store.async_load() or {}), **changes})


async def async_retry_esphome(hass: HomeAssistant, configurations: list[str]) -> None:
    """An administrator has checked the builder/node and explicitly asks to retry."""
    async with hass.data.setdefault(ESPHOME_LOCK, asyncio.Lock()):
        await _save_esphome(hass, active=None, verifying=None, failure=None)
        await async_queue_esphome(hass, configurations)
    async_schedule_esphome(hass)


async def _set_esphome_status(hass: HomeAssistant, status: str, *, reason: str = "",
                              configuration: str = "", actionable: bool = False) -> None:
    """The persisted fact is the source for the sensor and fault delivery."""
    async with hass.data.setdefault(ESPHOME_QUEUE_LOCK, asyncio.Lock()):
        store = _esphome_store(hass)
        state = await store.async_load() or {}
        fact = {"state": status, "reason": reason, "configuration": configuration,
                "configurations": sorted({*state.get("owed", []), *state.get("remaining", [])}),
                "actionable": actionable}
        state["status"] = fact
        await store.async_save(state)
    async_dispatcher_send(hass, ESPHOME_STATUS_SIGNAL, fact)
    await _notify_esphome_status(hass)


async def _notify_esphome_status(hass: HomeAssistant) -> None:
    """Deliver each saved fault once; a restart retries an undelivered fact."""
    if not (service := hass.data.get(ESPHOME_NOTIFY)):
        return
    async with hass.data.setdefault(ESPHOME_NOTIFY_LOCK, asyncio.Lock()):
        state = await _esphome_store(hass).async_load() or {}
        fact = state.get("status", {})
        previous = state.get("notified_fact")
        active = fact.get("actionable") and fact.get("state") in ("failed", "waiting")
        if (active and previous == fact) or (not active and not previous):
            return
        domain, action = service.split(".", 1)
        if not hass.services.has_service(domain, action):
            _LOGGER.error("ESPHome fault delivery: configured service %s is unavailable", service)
            return
        payload = {"message": "clear_notification", "data": {"tag": ESPHOME_NOTIFY_TAG}}
        if active:
            payload = {"title": f"ESPHome update {fact['state']}",
                       "message": f"{fact.get('configuration') or 'Queue'}: {fact['reason']}\n"
                                  + "Not completed: " + ", ".join(fact["configurations"]),
                       "data": {"tag": ESPHOME_NOTIFY_TAG, "priority": "high"}}
        try:
            await hass.services.async_call(domain, action, payload, blocking=True)
        except Exception:  # noqa: BLE001 - retain the undelivered fact for the next invocation/start
            _LOGGER.exception("ESPHome fault delivery failed through %s", service)
            return
        await _save_esphome(hass, notified_fact=fact if active else None)


@callback
def async_schedule_esphome(hass: HomeAssistant) -> None:
    """Flash whatever is owed once HA has started (at boot: what a restart cut off)."""

    async def _start(hass: HomeAssistant) -> None:
        hass.async_create_background_task(
            async_flash_esphome(hass), f"{DOMAIN} ESPHome flash", eager_start=False
        )

    async_at_started(hass, _start)


def _dashboard(hass: HomeAssistant) -> Any:
    """HA's ESPHome dashboard link (esphome-ha-link to the Device Builder), or None."""
    from homeassistant.components.esphome.dashboard import (  # noqa: PLC0415 - only when flashing
        async_get_dashboard,
    )

    return async_get_dashboard(hass)


def _node_entry(hass: HomeAssistant, name: str) -> Any:
    for entry in hass.config_entries.async_entries("esphome"):
        data = getattr(entry, "runtime_data", None)
        info = getattr(data, "device_info", None)
        if info is not None and info.name == name:
            return entry
    return None


def _firmware(hass: HomeAssistant, name: str) -> tuple[bool, str, str] | None:
    """Native API availability, compilation time and ESPHome version."""
    if entry := _node_entry(hass, name):
        data = entry.runtime_data
        return bool(data.available), data.device_info.compilation_time, data.device_info.esphome_version
    return None


def _node_entities(hass: HomeAssistant, name: str) -> list[str]:
    if entry := _node_entry(hass, name):
        return [entity.entity_id for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
                if not entity.disabled]
    return []


def _available(hass: HomeAssistant, entity_id: str) -> bool:
    state = hass.states.get(entity_id)
    # An available sensor can have no value (for example radar distance with no target).
    return state is not None and state.state != "unavailable"


class _Deferred(Exception):
    """A hold. `unexpected` is a fault (one push); `retry` re-checks on the timer without being one."""

    def __init__(self, entities: list[str], name: str, *, unexpected: bool = False, retry: bool = False,
                 reason: str = "", check: Any = None) -> None:
        super().__init__(reason or "waiting for " + ", ".join(entities))
        self.entities = entities
        self.name = name
        self.unexpected = unexpected
        self.retry = retry
        self.check = check


class _Unchanged(Exception):
    """The exact compiled image is already running; there is nothing to upload."""


def _require_connected(hass: HomeAssistant, name: str) -> tuple[bool, str, str]:
    if not (firmware := _firmware(hass, name)) or not firmware[0]:
        raise _Deferred(_node_entities(hass, name), name, unexpected=True,
                        reason=f"{name} is not connected to HA; no upload attempted",
                        check=lambda: _require_connected(hass, name))
    return firmware


def _node_identity(hass: HomeAssistant, name: str) -> str | None:
    """Read a current native packet. None means this is legacy firmware, not a skip."""
    from aioesphomeapi import TextSensorInfo, TextSensorState  # noqa: PLC0415

    _require_connected(hass, name)
    if not (entry := _node_entry(hass, name)):
        raise _Deferred([], name, unexpected=True, reason=f"{name}: native API entry is missing")
    data = entry.runtime_data
    infos = [info for info in data.info.get(TextSensorInfo, {}).values()
             if info.object_id == "firmware_fingerprint"]
    if not infos:
        return None
    if len(infos) == 1:
        info = infos[0]
        key = (TextSensorState, info.device_id, info.key)
        state = data.state.get(TextSensorState, {}).get((info.device_id, info.key))
        if key not in data.stale_state and state is not None and re.fullmatch(r"[0-9a-f]{64}", state.state):
            return state.state
    raise _Deferred(_node_entities(hass, name), name, unexpected=True,
                    reason=f"{name}: firmware fingerprint is missing, stale or invalid; no upload attempted",
                    check=lambda: _node_identity(hass, name))


async def _compiled_identity(dashboard: Any, configuration: str) -> str:
    try:
        async with asyncio.timeout(COMPILE_TIMEOUT):
            identity = await dashboard.api.request("GET", "build-identity", params={"configuration": configuration})
        value = identity.get("app_elf_sha256", "")
        if identity.get("configuration") != configuration or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("missing or invalid compiled ESP32 fingerprint")
        return value
    except Exception as err:  # noqa: BLE001 - no trustworthy image means no upload
        raise _Deferred([], "", unexpected=True,
                        reason=f"{configuration}: compiled image identity unavailable ({type(err).__name__}); no upload attempted") from err


def _check_safe(hass: HomeAssistant, name: str = "") -> None:
    blocked = []
    unexpected = False
    problem = ""
    if guard := hass.data.get(ESPHOME_GUARD):
        if not hass.states.is_state(guard, "on"):
            blocked.append(guard)
            state = hass.states.get(guard)
            unexpected = state is None or state.state not in ("on", "off") or bool(state.attributes.get("problem"))
            problem = str(state.attributes.get("problem") or "") if state else ""
    for entity_id in _node_entities(hass, name):
        domain = entity_id.split(".", 1)[0]
        if domain in ("assist_satellite", "media_player"):
            state = hass.states.get(entity_id)
            allowed = ("idle",) if domain == "assist_satellite" else ("idle", "off")
            if state is None or state.state not in allowed:
                blocked.append(entity_id)
    if blocked:
        reason = "waiting for " + ", ".join(blocked) + (f": {problem}" if problem else "")
        raise _Deferred(blocked, name, unexpected=unexpected, reason=reason,
                        check=lambda: _check_safe(hass, name))


async def _defer(hass: HomeAssistant, deferred: _Deferred) -> None:
    if unsub := hass.data.pop(ESPHOME_WAIT, None):
        unsub()

    @callback
    def changed(event: Any) -> None:
        if unsub := hass.data.pop(ESPHOME_WAIT, None):
            unsub()
        async_schedule_esphome(hass)

    listener = async_track_state_change_event(hass, deferred.entities, changed)
    hass.data[ESPHOME_WAIT] = listener
    state = await _esphome_store(hass).async_load() or {}
    previous_wait = state.get("wait") or {}
    reason = str(deferred)
    since = previous_wait.get("since") if previous_wait.get("reason") == reason else None
    since = since or datetime.now(UTC).timestamp()
    await _save_esphome(hass, wait={"since": since, "reason": reason})
    # Native activity gets the same deadline as a node's return. Deliberate
    # binary-guard holds are indefinite and silent; unknown inputs are faults.
    busy = any(entity != hass.data.get(ESPHOME_GUARD) for entity in deferred.entities)
    overdue = datetime.now(UTC).timestamp() - since >= ONLINE_TIMEOUT
    await _set_esphome_status(hass, "waiting", reason=reason,
                              actionable=deferred.unexpected or (busy and overdue))
    if (busy or deferred.unexpected or deferred.retry) and hass.data.get(ESPHOME_WAIT) is listener:
        handle = asyncio.get_running_loop().call_later(
            ONLINE_TIMEOUT if overdue else max(0, ONLINE_TIMEOUT - (datetime.now(UTC).timestamp() - since)), changed, None)

        @callback
        def cancel_wait() -> None:
            listener()
            handle.cancel()

        hass.data[ESPHOME_WAIT] = cancel_wait
    _LOGGER.info("ESPHome apply: %s", deferred)
    # The interlock may have cleared while the interrupted-upload marker was saved.
    if deferred.check is None:
        return
    try:
        deferred.check()
    except _Deferred:
        return
    changed(None)


async def _came_back(hass: HomeAssistant, name: str, expected: str, expected_hash: str) -> bool:
    """Require a stable boot and fresh native packets, including deep-sleep nodes."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ONLINE_TIMEOUT
    stable_since = None
    disconnected = False
    data = None

    @callback
    def lost_connection() -> None:
        nonlocal disconnected
        disconnected = True

    try:
        while loop.time() < deadline:
            now = _firmware(hass, name)
            if now is not None:
                if stable_since is not None and (disconnected or not now[0]):
                    return False
                try:
                    identity_matches = _node_identity(hass, name) == expected_hash
                except _Deferred:
                    identity_matches = False
                if stable_since is not None and not identity_matches:
                    return False
                if now[0] and now[2] == expected and identity_matches:
                    if stable_since is None:
                        stable_since = loop.time()
                        if entry := _node_entry(hass, name):
                            data = entry.runtime_data
                            data.disconnect_callbacks.add(lost_connection)
                    # Removed entities are no longer subscriptions in HA. Cached
                    # deep-sleep values can look available, but remain stale until
                    # RuntimeEntryData.async_update_state receives a real packet.
                    if (_fresh_readings(hass, name)
                            and all(_available(hass, entity) for entity in _node_entities(hass, name))
                            and loop.time() - stable_since >= BOOT_STABLE_SECONDS):
                        return True
            await asyncio.sleep(ONLINE_POLL)
        return False
    finally:
        if data is not None:
            data.disconnect_callbacks.discard(lost_connection)


def _fresh_readings(hass: HomeAssistant, name: str) -> bool:
    from aioesphomeapi import CameraState, EntityState, Event  # noqa: PLC0415

    if not (entry := _node_entry(hass, name)):
        return False
    data = entry.runtime_data
    # Buttons subscribe with the generic EntityState but never send a packet.
    # Event/camera subscriptions do not promise an initial state either. A valid
    # NaN sensor packet is still a fresh reading, unlike a restored unknown value.
    keys = [key for key in data.state_subscriptions if key[0] not in (CameraState, EntityState, Event)]
    return bool(keys) and all(
        key not in data.stale_state and (key[1], key[2]) in data.state.get(key[0], {})
        for key in keys
    )


async def _firmware_tree(git: Any) -> str:
    """The tree of the committed firmware inputs, esphome/ at HEAD; "" when it cannot be read."""
    tree = await git._run_git("rev-parse", "--verify", "--quiet", "HEAD:esphome", check=False)
    return tree if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree or "") else ""


async def _source_identity(hass: HomeAssistant, name: str, expected: str | None = None) -> str:
    """Keep the local firmware inputs unchanged between compile and upload.

    The inputs are the tree of esphome/ at HEAD: a merge that leaves esphome/ alone moves HEAD but
    holds nothing. A merge that changes esphome/ during the compile holds the node without a push;
    its own pull queues the node again and the timer retries. Uncommitted or unreadable inputs are
    a fault."""
    retry = False
    try:
        git = hass.data[ESPHOME_GIT]
        source = await _firmware_tree(git)
        if not source:
            reason = "firmware inputs are unavailable"
        elif expected is not None and source != expected:
            reason, retry = "firmware inputs changed during compilation", True
        elif await git._run_git("status", "--porcelain", "--untracked-files=all", "--", "esphome"):
            reason = "firmware inputs have uncommitted changes"
        elif source != await _firmware_tree(git):
            reason, retry = "firmware inputs changed while checking compilation inputs", True
        else:
            return source
    except Exception as err:  # noqa: BLE001 - unreadable inputs must not reach upload
        reason = f"firmware source unavailable ({type(err).__name__})"
    raise _Deferred([], name, unexpected=not retry, retry=retry, reason=reason)


async def _flash(hass: HomeAssistant, dashboard: Any, device: dict[str, Any]) -> str | None:
    """Compile, upload over the air, wait for the node; why it failed, or None."""
    configuration, name = device["configuration"], device["name"]
    lines: deque[str] = deque(maxlen=15)
    try:
        _require_connected(hass, name)
        _check_safe(hass, name)
        _node_identity(hass, name)  # stale or missing reading holds before any compile
        source = await _source_identity(hass, name)
        await _set_esphome_status(hass, "running", configuration=configuration)
        if dashboard.supports_build_queue:
            async with asyncio.timeout(COMPILE_TIMEOUT):
                compiled = await dashboard.api.compile(configuration, lines.append)
        else:  # the HA update entities' lock: one compile at a time on an old builder
            async with hass.data.setdefault("esphome_update_lock", asyncio.Lock()):
                async with asyncio.timeout(COMPILE_TIMEOUT):
                    compiled = await dashboard.api.compile(configuration, lines.append)
        if not compiled:
            return "compile failed:\n" + "\n".join(lines)
        devices = (await dashboard.api.get_devices())["configured"]
        expected = next((d.get("current_version") for d in devices if d["configuration"] == configuration), None)
        if not expected:
            return "Device Builder did not report the compiled ESPHome version; no upload attempted"
        expected_hash = await _compiled_identity(dashboard, configuration)
        _require_connected(hass, name)
        if _node_identity(hass, name) == expected_hash:
            raise _Unchanged
        _check_safe(hass, name)
        await _save_esphome(hass, active=configuration, active_since=datetime.now(UTC).timestamp())
        await _source_identity(hass, name, source)
        # Saving the interrupted-upload marker yields; check the interlock at the write boundary too.
        _check_safe(hass, name)
        _require_connected(hass, name)
        _node_identity(hass, name)
        lines.clear()
        async with asyncio.timeout(UPLOAD_TIMEOUT):
            uploaded = await dashboard.api.upload(configuration, "OTA", lines.append)
        if not uploaded:
            return "upload failed:\n" + "\n".join(lines)
        await _save_esphome(hass, active=None, verifying=configuration)
        if not await _came_back(hass, name, expected, expected_hash):
            return (f"flashed, but {name} did not reconnect to HA with ESPHome {expected} "
                    f"and expected firmware fingerprint with fresh readings and a stable boot within {ONLINE_TIMEOUT} s")
    except _Unchanged:
        raise
    except _Deferred:
        await _save_esphome(hass, active=None)
        raise
    except Exception as err:  # noqa: BLE001 - timeouts and dashboard errors fail the node
        return f"{type(err).__name__}: {err}"
    return None


def _builder_upload_status(path: str, configuration: str, since: float | None) -> str | None:
    """The Device Builder's status of its newest upload of this node since HA marked it."""
    if since is None:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            jobs = json.load(handle)["_firmware_jobs"]
        newest = max(((datetime.fromisoformat(job["created_at"]).timestamp(), job["status"]) for job in jobs
                      if job.get("job_type") == "upload" and job.get("configuration") == configuration),
                     default=None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None  # unreadable or another format: the upload stays uncertain
    return newest[1] if newest is not None and newest[0] >= since else None


async def _settle_upload(hass: HomeAssistant) -> str | None:
    """Clear the uncertain-upload marker once the Device Builder reports that job finished.

    Returns its final status, "" when no upload was marked, or None while it may still run."""
    state = await _esphome_store(hass).async_load() or {}
    if not (configuration := state.get("active")):
        return ""
    status = await hass.async_add_executor_job(
        _builder_upload_status, hass.config.path(ESPHOME_DIR, BUILDER_JOBS), configuration, state.get("active_since"))
    if status not in BUILDER_DONE:
        return None
    await _save_esphome(hass, active=None, active_since=None)
    _LOGGER.warning("ESPHome apply: the Device Builder reports the upload of %s %s", configuration, status)
    return status


@callback
def _watch_upload(hass: HomeAssistant) -> None:
    """Re-read the Device Builder's job status until the uncertain upload has finished,
    then restore the failure notice without the hold and run the restart it held."""
    if hass.data.get(ESPHOME_SETTLE):
        return

    async def check(_now: Any) -> None:
        hass.data.pop(ESPHOME_SETTLE, None)
        async with hass.data.setdefault(ESPHOME_LOCK, asyncio.Lock()):
            state = await _esphome_store(hass).async_load() or {}
            status = await _settle_upload(hass)
        if status is None:
            _watch_upload(hass)
            return
        if status and (failure := state.get("failure")):
            _failure_notification(hass, failure["configuration"], state.get("remaining", []),
                                  f"{failure['reason']}\n\nThe Device Builder has since reported this upload {status}.")
        if hass.data.get(RESTART_OWED) == UPLOAD_HELD:
            hass.data.pop(RESTART_OWED)
            persistent_notification.async_dismiss(hass, REFUSED_ID)
            await _restart(hass, ["a pull's restart held while an ESPHome upload was running"])

    hass.data[ESPHOME_SETTLE] = async_call_later(hass, UPLOAD_SETTLE_POLL, check)


def _report(hass: HomeAssistant, configuration: str, result: str, reason: str = "") -> None:
    hass.bus.async_fire(
        EVENT_ESPHOME, {"configuration": configuration, "result": result, "reason": reason[:500]}
    )


async def async_flash_esphome(hass: HomeAssistant) -> None:
    """Process nodes serially; keep failed and interrupted batches for an explicit retry."""
    async with hass.data.setdefault(ESPHOME_LOCK, asyncio.Lock()):
        if unsub := hass.data.pop(ESPHOME_WAIT, None):
            unsub()
        store = _esphome_store(hass)
        state = await store.async_load() or {}
        if status := state.get("status"):
            async_dispatcher_send(hass, ESPHOME_STATUS_SIGNAL, status)
            await _notify_esphome_status(hass)
        if state.get("failure"):
            failure = state["failure"]
            uncertain = bool(state.get("active")) and await _settle_upload(hass) is None
            if uncertain:
                _watch_upload(hass)
            _failure_notification(hass, failure["configuration"], state.get("remaining", []),
                                  failure["reason"], uncertain=uncertain)
            return
        owed = sorted({*state.get("owed", []), *state.get("remaining", [])})
        if active := state.get("active") or state.get("verifying"):
            await _failed(hass, active, owed, "upload or boot verification was interrupted; check the node before retrying")
            return
        if not owed:
            await _set_esphome_status(hass, "idle")
            return
        try:
            _check_safe(hass)
        except _Deferred as deferred:
            await _defer(hass, deferred)
            return
        dashboard = _dashboard(hass)
        try:
            if dashboard is None:
                raise RuntimeError("HA has no ESPHome dashboard link")
            devices = {d["configuration"]: d for d in (await dashboard.api.get_devices())["configured"]}
        except Exception as err:  # noqa: BLE001 - keep the list for the next pull or boot
            _LOGGER.error("ESPHome apply: dashboard unavailable, %s still owed: %s", owed, err)
            persistent_notification.async_create(
                hass,
                f"git-ha-ppens could not reach the ESPHome Device Builder, so these nodes "
                f"are not flashed yet; the next pull or restart tries again.\n\n{err}\n\n"
                + "\n".join(f"- {c}" for c in owed),
                title="git-ha-ppens: ESPHome flash waiting",
                notification_id=ESPHOME_FAILED_ID,
            )
            await _set_esphome_status(hass, "waiting", reason=f"Device Builder unavailable: {err}", actionable=True)
            return
        # Separate this batch from nodes arriving during its compile/upload awaits.
        async with hass.data.setdefault(ESPHOME_QUEUE_LOCK, asyncio.Lock()):
            state = await store.async_load() or {}
            batch = {*state.get("owed", []), *state.get("remaining", [])}
            queue = sorted(devices) if ESPHOME_ALL in batch else sorted(batch)
            await store.async_save({**state, "owed": [], "remaining": queue, "active": None})
        for index, configuration in enumerate(queue):
            device = devices.get(configuration)
            if device is None:
                _LOGGER.warning("ESPHome apply: %s is not a Device Builder node, skipped", configuration)
                _report(hass, configuration, "skipped", "not a Device Builder node")
            else:
                _LOGGER.info("ESPHome apply: flashing %s", configuration)
                result = "flashed"
                try:
                    failure = await _flash(hass, dashboard, device)
                except _Unchanged:
                    failure, result = None, "unchanged"
                except _Deferred as deferred:
                    await _defer(hass, deferred)
                    return
                if failure:
                    rest = queue[index + 1:]
                    await _failed(hass, configuration, rest, failure)
                    return
                _LOGGER.info("ESPHome apply: %s %s: %s", configuration, result,
                             _firmware(hass, device["name"]))
                _report(hass, configuration, result)
            await _save_esphome(hass, remaining=queue[index + 1:], active=None, verifying=None)
        persistent_notification.async_dismiss(hass, ESPHOME_FAILED_ID)
        await _save_esphome(hass, wait=None)
        await _set_esphome_status(hass, "idle")


async def _failed(hass: HomeAssistant, configuration: str, remaining: list[str], reason: str) -> None:
    async with hass.data.setdefault(ESPHOME_QUEUE_LOCK, asyncio.Lock()):
        store = _esphome_store(hass)
        state = await store.async_load() or {}
        remaining = sorted(({*remaining, *state.get("owed", []), *state.get("remaining", [])}) - {configuration})
        await store.async_save({**state, "remaining": [configuration, *remaining], "verifying": None,
                               "failure": {"configuration": configuration, "reason": reason}})
    _LOGGER.error("ESPHome apply: %s failed, not flashed: %s; %s", configuration, remaining or "none", reason)
    _report(hass, configuration, "failed", reason)
    uncertain = bool(state.get("active")) and await _settle_upload(hass) is None
    if uncertain:
        _watch_upload(hass)
    await _set_esphome_status(hass, "failed", configuration=configuration, actionable=True, reason=reason + (
        "; Home Assistant restarts wait until the Device Builder reports this upload finished" if uncertain else ""))
    _failure_notification(hass, configuration, remaining, reason, uncertain=uncertain)


def _failure_notification(hass: HomeAssistant, configuration: str, remaining: list[str], reason: str,
                          *, uncertain: bool = False) -> None:
    remaining = [node for node in remaining if node != configuration]
    persistent_notification.async_create(
        hass,
        f"{configuration} update was not verified: {reason}\n\n"
        + (f"Not flashed either: {', '.join(remaining)}\n\n" if remaining else "")
        + ("The Device Builder may still be uploading this image. Home Assistant restarts that pulls "
           "need are held until it reports the upload finished; they then run by themselves. Until then "
           "a later merge does not resume the batch; git_ha_ppens.flash_esphome retries this node and "
           "resumes the pending ESPHome batch at once."
           if uncertain else "Fix the failure, then merge the corrected firmware or use "
           "git_ha_ppens.flash_esphome to retry this node and resume the pending ESPHome batch."),
        title="git-ha-ppens: ESPHome flash failed",
        notification_id=ESPHOME_FAILED_ID,
    )
