"""Bind a firmware upload to successful CI for its exact source and compiler."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import math
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN

ESPHOME_COMPILER = f"{DOMAIN}_esphome_compiler"
ESPHOME_GIT = f"{DOMAIN}_esphome_git"
APPROVAL_LOCAL_REF = "refs/git-ha-ppens/esphome-approvals"
# The house's existing Prometheus REST readers use a ten-second request deadline.
OBSERVATION_TIMEOUT = 10


class CompilerHold(Exception):
    """Missing or changed evidence holds the queue until revalidation succeeds."""


def _image(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", value):
        raise CompilerHold("compiler image has no immutable SHA256 identity")
    return value


def _seconds(value: str) -> float:
    units = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    if not (match := re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)", value)):
        raise CompilerHold("monitoring scrape timing is missing or invalid")
    seconds = float(match[1]) * units[match[2]]
    if not math.isfinite(seconds) or seconds <= 0:
        raise CompilerHold("monitoring scrape timing is missing or invalid")
    return seconds


def _observation(query: dict, targets: dict, now: float) -> tuple[str, float, float]:
    """Read one current cAdvisor container and its actual scrape deadline."""
    if query.get("status") != "success" or targets.get("status") != "success":
        raise CompilerHold("compiler monitoring did not return successful evidence")
    data = query["data"]
    rows = data.get("result", [])
    if data.get("resultType") != "vector" or len(rows) != 1:
        raise CompilerHold("running compiler observation is missing or ambiguous")
    metric = rows[0]["metric"]
    if metric.get("__name__") != "container_last_seen" or not metric.get("id"):
        raise CompilerHold("running compiler observation is not a container identity")
    labels = {key: metric.get(key) for key in ("host", "job", "instance")}
    if not all(labels.values()):
        raise CompilerHold("running compiler observation has incomplete target labels")
    matches = [target for target in targets["data"]["activeTargets"]
               if all(target.get("labels", {}).get(key) == value for key, value in labels.items())]
    if len(matches) != 1 or matches[0].get("health") != "up":
        raise CompilerHold("running compiler scrape target is missing, ambiguous or unhealthy")
    target = matches[0]
    max_age = _seconds(target["scrapeInterval"]) + _seconds(target["scrapeTimeout"])
    timestamps = [float(value) for value in rows[0]["value"]]
    timestamps.append(datetime.fromisoformat(target["lastScrape"].replace("Z", "+00:00")).timestamp())
    if len(timestamps) != 3 or any(not math.isfinite(stamp) or not 0 <= now - stamp <= max_age
                                   for stamp in timestamps):
        raise CompilerHold("running compiler evidence is stale or has an invalid timestamp")
    return _image(metric.get("image")), min(timestamps), max_age


async def _running_image(hass: HomeAssistant, config: dict, expected: str,
                         not_before: float | None, poll_interval: float) -> str:
    base = config["prometheus_url"].rstrip("/")
    session = async_get_clientsession(hass)
    loop = asyncio.get_running_loop()
    deadline = None
    while True:
        remaining = OBSERVATION_TIMEOUT if deadline is None else min(OBSERVATION_TIMEOUT, deadline - loop.time())
        if remaining <= 0:
            raise CompilerHold("no fresh builder observation after compilation; waiting for revalidation")
        async with asyncio.timeout(remaining):
            async with session.get(base + "/api/v1/query", params={"query": config["query"]}) as response:
                response.raise_for_status()
                query = await response.json()
            async with session.get(base + "/api/v1/targets", params={"state": "active"}) as response:
                response.raise_for_status()
                targets = await response.json()
        image, observed_at, max_age = _observation(query, targets, datetime.now(UTC).timestamp())
        if image != expected or not_before is None or observed_at >= not_before:
            return image
        # A cached sample can predate a short incremental compile. Await the
        # actual next scrape here, without compiling again on every retry.
        if deadline is None:
            deadline = loop.time() + max_age
        await asyncio.sleep(min(poll_interval, max(0, deadline - loop.time())))


async def async_check_compiler(hass: HomeAssistant, expected: tuple[str, str] | None = None, *,
                               not_before: float | None = None, poll_interval: float = 1) -> tuple[str, str] | None:
    """Check before compilation and again at upload; no source checkout is changed."""
    if not (config := hass.data.get(ESPHOME_COMPILER)):
        return None
    try:
        async with asyncio.timeout(OBSERVATION_TIMEOUT):
            git = hass.data.get(ESPHOME_GIT)
            if git is None:
                raise CompilerHold("source Git identity is not initialized")
            source = await git.get_head_sha()
            if not re.fullmatch(r"[0-9a-f]{40}", source):
                raise CompilerHold("source commit is missing or incomplete")
            if await git._run_git("status", "--porcelain", "--untracked-files=all", "--", "esphome"):
                raise CompilerHold("firmware inputs differ from the source commit; waiting for a checked commit")
            # Use a separate local ref; never overwrite FETCH_HEAD used by a pull.
            await git._run_git("fetch", "--no-write-fetch-head", "--no-tags", "origin",
                               f"{config['approval_ref']}:{APPROVAL_LOCAL_REF}")
            text = await git.show_file(APPROVAL_LOCAL_REF, f"approvals/{source}.json")
            if text is None:
                raise CompilerHold(f"no successful all-node compiler approval for source {source}")
            approval = json.loads(text)
            paths = (await git._run_git("ls-tree", "-r", "--name-only", source, "--", "esphome")).splitlines()
            nodes = sorted(path.split("/", 1)[1] for path in paths if path.count("/") == 1
                           and path.endswith((".yaml", ".yml")) and path not in ("esphome/secrets.yaml", "esphome/secrets.yml"))
            if (approval.get("source_sha") != source or approval.get("job_status") != "success"
                    or approval.get("job_name") != "compile:esphome"
                    or any(type(approval.get(key)) is not int or approval[key] <= 0 for key in ("pipeline_id", "job_id"))
                    or not nodes or approval.get("configurations") != nodes):
                raise CompilerHold(f"compiler approval does not prove successful all-node compilation of {source}")
            image = _image(approval.get("compiler_image"))
            if expected is not None and expected != (source, image):
                raise CompilerHold("source or approved compiler changed during compilation; waiting for revalidation")
        running = await _running_image(hass, config, image, not_before, poll_interval)
        if image != running:
            raise CompilerHold(f"CI approved {image}; running builder is {running}; waiting for matching revalidation")
        async with asyncio.timeout(OBSERVATION_TIMEOUT):
            if source != await git.get_head_sha():
                raise CompilerHold("source changed while checking compiler approval")
            if await git._run_git("status", "--porcelain", "--untracked-files=all", "--", "esphome"):
                raise CompilerHold("firmware inputs changed while checking compiler approval")
            return source, image
    except CompilerHold:
        raise
    except Exception as err:
        raise CompilerHold(f"compiler approval unavailable ({type(err).__name__}); waiting for revalidation") from err
