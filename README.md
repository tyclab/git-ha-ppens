# git-ha-ppens (fork)

A fork of [manuveli/git-ha-ppens](https://github.com/manuveli/git-ha-ppens) for Home Assistant
configurations that are deployed from git. In that setup the git repository is the source of the
configuration: changes are reviewed and merged there, and Home Assistant pulls them and has to put
them into effect safely. Edits made in the Home Assistant UI are committed and pushed back.

This fork adds what that needs on top of upstream: a pull is applied (reload, restart or nothing),
nothing unreviewed is merged or force-pushed, secrets are never committed, and the Git services are
for administrators only.

Upstream's README for the base version describes the features, setup and options this fork keeps:
[README at v0.7.0](https://github.com/manuveli/git-ha-ppens/blob/v0.7.0/README.md).

## Base version

The branch `tyc` (the default branch) is upstream release **v0.7.0** with the deployment behaviour below. `main` and the older tags are upstream's history and are not released from here.
Installing an upstream release replaces the fork’s deployment patches.

## Deployment behaviour

The patched code is marked `LOCAL PATCH` in the source.

1. **Fail closed when the pre-deploy check cannot run.** If the configuration check itself raises,
   the pull is blocked and rolled back instead of going ahead unchecked. The reason shows in the
   "Pull blocked" notification.
2. **Apply a pull from its diff.** Each changed file, and each changed top-level key of
   `configuration.yaml` and `packages/`, is mapped to a reload, a restart or nothing. A reload never
   fires a start trigger, so these restart: a new or changed template item with one; an automation
   with one that is new, whose start trigger is new or changed, or that has no other trigger. Any
   other changed automation with a start trigger is reloaded: it ran its start when Home Assistant
   last started. A changed helper `initial` restarts too, and so does a path the mapping does not
   know. A reload that fails, logs an error or leaves a changed helper unapplied falls back to a
   restart. The exception is `tyc_lightdesk.reload` refusing broken `lightdesk/` tables with
   `HomeAssistantError`: a restart would fail the integration's setup, so its last good tables stay
   in memory, the reloads after it (scripts, automations), the dashboard refresh and the helper
   check do not run, and a "Reload refused" notification names them. The applied commit stays where
   it was, and every later pull runs them again with its own until an apply succeeds or Home
   Assistant restarts. Changed YAML dashboards are refreshed, so open browser tabs see the new
   version. The `git_ha_ppens_pull` event carries `changed_files` and the applied plan (`apply`),
   for the automatic and the manual pull alike.
3. **Abort and alert on conflict.** A conflicted pull is aborted and the working tree stays on its
   last commit; a push rejected because the remote moved stops. Either conflict raises a
   "Sync blocked" notification and an error event.
4. **Refuse to commit secret-shaped paths.** Before any commit the integration makes (auto-commit,
   the commit and sync services, the backup commit before a pull), staged paths such as
   `secrets.yaml`, `.storage/`, `.ssh/`, `*.bak*` or private keys are refused: the index is reset,
   nothing is committed or pushed, and a "Commit refused" notification names the paths.
5. **Push what a pull healed.** With auto-push on, commits that a rejected push left behind are
   pushed after the auto-pull that resolves the divergence, and after any fetch that finds the
   branch ahead and not behind.
6. **Admin-only services.** All Git services are registered as admin services: a call from a
   non-admin user is refused before Git runs. Administrators and automations keep access.
7. **Flash pulled ESPHome nodes.** A pull that changes a node configuration under `esphome/` compiles
   that node through Home Assistant's ESPHome dashboard link, one node at a time. Shared inputs
   select every node for compilation; README, license and hidden files do not. Release provenance
   changes also select compilation, since they can accompany a compiler update.
   An image already running on the node is not uploaded. After upload, the node must report the
   compiled image's ESP32 ELF fingerprint and ESPHome version, deliver fresh native state packets,
   and stay connected for ESPHome's default 60-second boot-good interval. Removed entities do not
   count against the new firmware. The first failure stops the batch and persists every unfinished
   node, including work queued by a concurrent pull. A pull that needs a Home Assistant restart
   waits for the active batch. An upload Home Assistant stopped waiting for (a timeout, a dropped
   connection, a restart) may still run in the builder, because closing the dashboard connection
   does not cancel the builder's job; it holds such restarts until the builder's own job status
   (`esphome/.device-builder.json`) reports that upload completed, failed or was cancelled, read
   every minute. The held restart then runs by itself; the notices say what is held and how it
   resumes. Interrupted uploads and boot checks stop at startup. The next firmware merge, or the
   admin service `git_ha_ppens.flash_esphome`, retries the failed node and resumes the pending batch.
8. **Stop the file watcher with Home Assistant.** The file watcher stops when Home Assistant stops,
   before its event loop closes.
9. **Book in the Marketplace what git installed.** Home Assistant's Marketplace books an installed
   version only when it installs it itself and never reads `manifest.json`, so a custom integration
   that a pull updated stays listed as an update. Before a restart that a pull needs, the
   Marketplace's record of each integration it still offers in the version git already carries
   (same repository by the manifest's `issue_tracker` or `documentation`, a leading `v` ignored)
   is set to that version and saved. Nothing is downloaded and no file is touched. The record is
   the Marketplace's own state inside Home Assistant (read in 2026.11.3 and 2026.12.0), which has
   no call for this; if it is not as expected, nothing is booked, a warning is logged and the
   restart goes on.
10. **Remove what a dead fetch left behind.** A fetch that dies leaves its partial download as
    `tmp_pack_*` in the repository's `objects/pack`, and git's automatic maintenance never removes
    it. Before each git command that fetches (the periodic fetch, a pull, the check after a rejected
    push), those older than one hour that no process holds open are deleted. A pack folder that is a
    link into another repository is left alone. The fetch, pull, push and sync services take the same
    lock as the automatic operations, so two git operations of the integration never overlap there.

The mapping in patch 2 knows one repository layout: `packages/`, `blueprints/`, `custom_sentences/`,
`lightdesk/`, `dashboards/` and `esphome/` at the top level, and tooling files Home Assistant never
reads (such as `Makefile`, `tests/` or CI configuration). In a repository laid out differently, more
pulls end in a restart.

An optional YAML setting defers ESPHome work until a binary sensor is explicitly on:

```yaml
git_ha_ppens:
  esphome_guard: binary_sensor.firmware_updates_allowed
  esphome_notify: notify.mobile_app_your_phone
```

Missing, unknown, unavailable and off states defer the queue. State changes resume it
automatically; the guard and device activity are checked again after compilation, before OTA.
An off guard is a deliberate hold and sends no push. Its optional `problem` attribute names
invalid inputs; that or an unavailable guard is an actionable wait. Offline nodes wait without
uploading. Busy voice/media devices wait for idle, becoming actionable after the existing
five-minute return deadline. `sensor.git_ha_ppens_esphome_status` and diagnostics expose the
persisted state and unfinished nodes. The optional notify service receives one tagged push per
fault; a changed fault replaces it and ending the fault clears it. Progress sends no push.

Image verification requires a native text sensor with object ID `firmware_fingerprint`, reporting
the running ESP32 application's `app_elf_sha256` as 64 lowercase hexadecimal digits. The dashboard
link must provide read-only `GET /build-identity?configuration=<node.yaml>` returning
`configuration` and `app_elf_sha256` for the compiled upload artifact, without firmware bytes.
A legacy node without that sensor is never skipped: its first upload must bring the sensor,
and its value must match before another node proceeds. An existing but stale or unreadable
fingerprint holds the queue.

Each node must compile successfully in the Device Builder before upload. Its local firmware
inputs are the tree of `esphome/` at HEAD, which must be committed and stay unchanged from
compilation to upload. A merge that leaves `esphome/` alone holds nothing. A merge that changes
it during compilation holds that node without a push: the merge's own pull queues the node
again, and the existing timer retries. Uncommitted or unreadable inputs hold the queue as a
fault and retry through the same timer.
The running image is verified against the Builder's compiled artifact, independently
of the toolchain used by the configuration repository's CI.

## Versions and tags

Releases are tagged `v<upstream base>.<n>`: the upstream version the fork is built on, plus a
fourth number counted up for each release of the fork. The `version` in
`custom_components/git_ha_ppens/manifest.json` matches the tag without the `v`.

A release is a GitHub release of a tag on `tyc`, with no attached file: an installer copies
`custom_components/git_ha_ppens` from the tagged source.

This repository has no tests and no CI of its own. The patches are tested in the configuration
repository that vendors this fork, before a release reaches a live system.

## Installation

In the Home Assistant Marketplace (HACS), add `https://github.com/tyclab/git-ha-ppens` as a custom
repository of type **Integration**, install **git-ha-ppens** from it and restart Home Assistant.

Do not track upstream's repository for the same integration at the same time: installing an upstream
update replaces these files and drops every patch. The fork keeps upstream's domain
(`git_ha_ppens`), so an existing config entry stays as it is.

For a manual install, copy `custom_components/git_ha_ppens` from a release tag into the
`custom_components` directory of your configuration and restart Home Assistant.

## License

MIT. See [LICENSE](LICENSE).
