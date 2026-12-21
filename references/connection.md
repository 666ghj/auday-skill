# Connection and local data

## Connection prerequisites

Give the user three short prerequisites: **connect both devices to the same Wi-Fi, allow Local Network access when asked, and keep the phone connection page open until your computer connects**. Use everyday language; do not lead with service names, network topology, or unusual connection arrangements. Explain extra troubleshooting only when a connection actually fails.

- Use the same Wi-Fi for the normal setup. If discovery fails despite that, check whether the network blocks communication between devices, as can happen on guest or public Wi-Fi.
- On iPhone, allow Auday's **Local Network** request. If it was denied, check **Settings → Privacy & Security → Local Network**. On macOS, allow the responsible desktop app or helper if prompted; the system may attribute a child tool's network access to its parent app. Do not claim permissions are granted merely because the listener started.
- On Windows, keep the required local-network access for the managed connection program available. If Windows Firewall or an organization policy blocks discovery, identify that specific block and use an allowed trusted-network path; do not disable the firewall. A manual host/port connection can help when multicast discovery alone is unavailable, but does not bypass network policy or authentication.
- Wait for the iPhone to confirm background sync before switching apps or locking it. On supported versions the system can show progress on the Lock Screen and Dynamic Island. Follow the phone's notice if background time is limited. Keep the page visible on older phones and during initial pairing. Navigating back from the page ends access.
- The end of one sync leaves access enabled. Updated phones close access after ten minutes in the background without an accepted request or an active transfer. iOS may suspend the app or end a task earlier. If the next command times out, bring the same access page back to the foreground. When access is still enabled, leave it on and retry once with the same profile. If it has closed, enable it again and check the current port before retrying. A network request cannot wake an idle phone for an unattended sync. The desktop agent starts the bundled connection program as needed; there is no separate service for the user to start. Bluetooth is not required for this route.
- Proximity alone does not establish the default connection. Apple peer-to-peer Wi-Fi is an experimental macOS-only path, separately enabled on both ends, not the normal phone-page behavior. Windows rejects `--peer-to-peer`. Do not promise connection without shared LAN connectivity based on simulator results.

Apple documents that the simulator does not implement local network privacy; verify the real permission prompt on a physical device. See [local network privacy](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy) and [the iPhone permission setting](https://support.apple.com/en-us/102229).

## Install and diagnose

For a new installation, complete [first-run setup](first-run.md) first. `<auday>` below is the platform-specific bootstrap prefix defined there: `bootstrap.sh` through `/bin/sh` on Mac, or `bootstrap.ps1` through Windows PowerShell. Never assume another Auday checkout or a global Python installation exists. The agent resolves and runs the commands:

```text
<auday> check
<auday> doctor
<auday> discover
```

`check` downloads nothing and runs without Python. Other commands can prepare the private base environment. On Mac, phone connection needs Xcode Command Line Tools with Swift 5.9 or later to compile the bridge. If missing, start `xcode-select --install`, explain required system actions, and check again after they finish. On Windows, setup prepares Python 3.13.16 with TLS-PSK and `zeroconf`; no Swift installation or compilation is needed. Do not claim pairing is ready while the host's connection prerequisites are unavailable.

The iPhone must have a compatible **Connect to your workflow** page. A missing pairing on a fresh installation is expected. Discovery reports untrusted service names; the password handshake authenticates the peer. If there are several services, let the user identify the intended phone rather than guessing.

## Pair

```text
<auday> pair-window --service <discovered-name>
```

The user enters the password locally. On Windows, `pair-window` opens a real local console whose password entry is not echoed; piped password input is refused. Saved secrets use Windows Credential Manager for the current user. Mac uses its local pairing window and Keychain. Never redirect password entry through agent tool input, chat, command arguments, or a file. `awaiting_local_password_input` is not a successful pairing. After the local prompt succeeds, run `status --live`, then follow [Choose audio for this sync](#choose-audio-for-this-sync).

Known local endpoints can use `--host <address> --port <port>`. On Mac, Apple peer-to-peer discovery and pairing both require `--peer-to-peer`; the client then connects to the Bonjour service endpoint, not a guessed IP address. Physical wireless behavior remains a separate validation requirement.

The phone stores its communication password in the iOS Keychain. Closing the page stops access and does not regenerate the password. The listener can get a different port each time access starts. Choosing **New password** stops access and requires every paired computer to pair again. Avoid resetting it to troubleshoot an unreachable address.

After a Skill update or a switch between local builds, macOS may ask whether the newly built `auday-link` can read the existing pairing from Keychain. A request can time out while that prompt is open, before the computer reaches the phone. If the user recognizes the helper they just launched, have them handle the macOS prompt locally and retry. Keep the existing iPhone password. Never ask for a login password in chat or change Keychain permissions on the user's behalf.

The phone generates a 16-character random Base32 secret, displayed in four groups. Case, whitespace, and hyphens are normalized. It contains 80 bits of randomness before key derivation. HKDF does not increase that entropy. Do not replace it with a six-digit PIN, a user-chosen phrase, or a bypass of authentication.

The secret is shared by authorized clients. This version does not provide per-computer credentials or revocation. Changing the password or closing access stops future reads, not already-exported copies.

### If discovery fails or the port changes

A successful scan can return an empty list. An error starting or running the browser is reported separately. Keep the access page in the foreground during discovery. On iPhone versions that show the local address and port, tap that row to copy it. If only the port is visible, obtain the reachable phone address separately. An IPv6 endpoint looks like `[2001:db8::7]:50123`. Pass the host without brackets and the port as separate arguments.

For an existing synchronized profile, use the current endpoint with the saved OS credential. Only save a replacement after authenticating the same source phone. Use `--service` to go back to discovery when it works again.

```text
<auday> reconnect --host <address> --port <current-port>
<auday> reconnect --service <discovered-name>
<auday> status --live
```

Choose one reconnect command. A connection that has never synced has no verified archive identity to compare. For that case or a new pairing, run `<auday> pair-window --host <address> --port <current-port>` and enter the existing password locally. The address must be reachable from this computer. Manual entry does not bypass network isolation. Cross-network VPN operation has not been verified.

Compatible phones show authenticated activity and separate text and audio outcomes. A text-save confirmation covers the desktop database only. Audio can succeed, partially succeed, or fail. A generic transfer-ended message or a missing confirmation does not establish the outcome. Check the computer for verified file counts, interrupted downloads and Markdown publication. A timeout alone does not establish that the password changed.

## Query and fetch

```text
<auday> status
<auday> status --live
<auday> sync
<auday> search "launch checklist" --limit 20
<auday> search --kind memory --limit 30
<auday> read <record-id>
<auday> assets --limit 20
<auday> audio <asset-id>
<auday> audio <asset-id> <asset-id> ...
<auday> audio --all
```

`--home` and `--profile` are global options placed before the command, with `--home` first when both are provided. Use separate profiles for separate phones. Passwords are never command arguments. Existing integrations with an appropriate Python runtime may still invoke `auday.py` directly.

### Choose audio for this sync

If every recording is cached, sync skips the audio question. If a previously verified recording disappears or changes during local file publication, the result reports `audio_cache_changed`. Keep the saved text and run `sync` again to preview the missing recordings before downloading them.

The phone sets the read-only access scope. The desktop choice controls which authorized files to download during this update.

- **All text** syncs without an audio question. The computer cannot use an audio flag to expand this scope.
- **Text and audio** lets `sync` check the recording catalogue and the local cache first. With missing recordings, the default choice is **all**. After confirmation, save the text and download the missing recordings. **On demand** saves the text and catalogue without downloading audio files now. When the catalogue is empty or all recordings are verified locally, sync proceeds without asking.
- If the user has already chosen, run `<auday> sync --audio all` or `<auday> sync --audio on-demand` directly. Use the latter for text-only work or to refresh the catalogue before fetching specific recordings.

Agents should run `<auday> sync` with non-interactive stdin and read stdout even on a non-zero exit. A result with `needsUserDecision: true` and `error: "audio_sync_choice"` is a preview. No text or recording files have been downloaded yet. Ask **one question** in the user's language and wait. Replace the example figures below with the actual preview values.

> There are 15 recordings left (about 60 MB). Downloading all of them would add about 5–15 seconds. Save them all now (default), or just sync text and the recording list and fetch audio as needed?

Use `pending`, `estimatedBytesRange` and `estimatedSeconds`. The time range covers additional audio transfer only. Text sync and indexing take their own time. Estimates account for reusable files and partial downloads. The phone may provide a size estimate or the client may estimate from duration. The rate comes from prior transfers for this phone and protocol when available, otherwise from a configured or assumed speed. Network conditions, format and short clips affect accuracy. If an estimate is missing, say it is unknown. If `diskSpaceSufficient` is false, offer on-demand sync or freeing space before retrying. If it is null, explain the uncertainty. Never silently switch to a different mode.

After the user answers, run **one** matching command. Substitute the preview's `snapshot` locally and keep the original archive location, phone profile and `--mode`.

```text
<auday> sync --audio all --expected-snapshot <snapshot>
<auday> sync --audio on-demand --expected-snapshot <snapshot>
```

If the snapshot changed, obtain a fresh preview and ask again before downloading a different set. Do not automatically drop the snapshot check. A person using an interactive terminal can press Enter to accept all, type `on-demand` to defer audio, or type `cancel` to stop. Agents must never send Enter on the user's behalf.

### Archive location

Without any setting, the archive lives in a folder the user can open: `~/Auday` on Mac and `%USERPROFILE%\Auday` on Windows. It deliberately avoids Documents and Desktop, which iCloud or OneDrive often synchronize; a synchronized SQLite database can be damaged or evicted. Private runtimes, caches and models stay in the hidden application directory (`~/Library/Application Support/AudayWorkflow`, `%LOCALAPPDATA%\AudayWorkflow`), so the archive folder holds only phone profiles.

When the user wants the archive elsewhere, such as a workspace or an external drive, save that location once:

```text
<auday> --home "<absolute-archive-folder>" data-root --save
```

Commands without `--home` use, in order, the `AUDAY_HOME` environment variable, the saved location, an existing archive at the earlier default location, then the visible default. Both bootstrap entrypoints and `auday.py` follow this order. `<auday> data-root` shows the active location (`dataRoot`), why it was chosen (`source`), where runtimes live (`runtimeRoot`), and copies of the profile at other known locations; `data-root --clear` returns to the default. `doctor` and `status` report `dataRoot` and `dataRootSource` as well. A saved location also holds only the archive. A root given only through `--home` or `AUDAY_HOME` is self-contained, which keeps isolated test environments separate; a root that already contains its own runtime keeps using it.

Installations from before this change kept the archive in the hidden application directory. While that location holds a paired profile and the visible folder does not, commands keep using it (`dataRootSource: "legacy"`), so an upgrade never starts an empty library. Tell the user where the archive is. Moving it is a separate choice: a new location needs pairing and a first full sync.

A pairing belongs to its location. A new, empty location needs pairing and a first full sync of its own; later syncs there are incremental.

### Decisions for the user

For `audio_sync_choice`, follow [Choose audio for this sync](#choose-audio-for-this-sync). Storage decisions also carry `"needsUserDecision": true` with `choices`. Stop, explain the situation in the user's language, present the choices with their consequences, and wait for the answer. Never pick one yourself, and never pass `--new-library` or clear a setting on the user's behalf.

- `saved_data_root_unavailable`: the saved archive location cannot be found, usually because its drive is disconnected. Nothing is created at that path. Ask whether to reconnect and retry, use another location (`--home <path> data-root --save`), or return to the default (`data-root --clear`). A new location needs pairing and a first full sync; the old archive stays where it is and can be selected again later with `--home <that path> data-root --save`. `data-root --clear` works without the missing drive or a runtime.
- `another_library_exists` (from `pair` or `pair-window`) or `not_paired_here` (from `sync`): this phone profile already has a library at another location (`otherLibraries`). Ask whether to keep using it (`--home <that dataRoot> data-root --save`) or start a separate library here (repeat with `--new-library`, then a first full sync).

### Search and text refresh

The date selector in Auday for Mac applies to that app's own imports. The Skill maintains a separate snapshot for each phone profile. `search --date YYYY-MM-DD` filters local results. Neither `sync --mode incremental` nor `sync --audio on-demand` limits text by date. To retrieve only selected recordings, page through the existing `assets` catalogue, check recording start times and time zones, then pass the selected IDs to `audio`.

The default keyword search combines whitespace-separated terms with AND and supports substring matching. It is distinct from the [local semantic mode](semantic-search.md), selected with `search --mode semantic` after preparing the local model and index. Keyword results carry `syncedAt`; use `nextOffset` with `--offset` to continue. `--date` matches a record's preserved ISO date, not a reconstructed date in the computer's current time zone. Some derived records lack `start`, so browse by kind or follow their sources.

`sync` defaults to incremental mode. With a phone advertising `incrementalRecords`, it reads a complete lightweight record manifest and downloads only new, changed, or locally damaged bodies in batches. Unchanged verified bodies are reused. Missing source IDs are removed from the searchable SQLite projection only after the entire captured snapshot verifies. Scope is part of snapshot identity; a changed scope revalidates all bodies. Text-only mode returns no audio catalogue and rejects audio requests.

Use `<auday> sync --mode full` for a user-requested full text refresh or recovery verification. It downloads and verifies every text record even when the snapshot identity is unchanged. Choose audio independently. To refresh all text without downloading recordings, use `<auday> sync --mode full --audio on-demand`. Semantic indexing remains a separate operation. With an older phone, incremental requests explicitly report `effectiveMode: "full"` and `fallbackReason: "phone_does_not_support_incremental_records"`; an unchanged intact legacy snapshot still avoids downloading bodies. Do not describe this fallback as incremental transfer.

The result distinguishes `downloadedRecords`, `reusedRecords`, `changedRecords` (new or changed local payloads), and `deletedRecords`. A first sync, or the first manifest sync of an older cache without verified wire fingerprints, needs all bodies once. The phone still prepares a fixed full snapshot and the lightweight manifest and audio catalogue remain complete; this is not a persistent change-log protocol or a claim that snapshot preparation becomes incremental.

An unchanged snapshot with verified local bodies and query columns skips the text manifest and body transfer. The audio catalogue may still be read to estimate missing recordings. Check `preflightSeconds` for the initial check and `timings` for the text and file-library stages. Cached `status` includes the last saved sync summary; `syncReportSaved: false` means the source sync completed but its final diagnostic summary could not be persisted.

With Skill 0.3.0 and an on-demand companion, enabling access and pairing do not prepare the archive. `status --live` may show `snapshotState: "idle"` and null counts. Run `sync` to request preparation; it waits for that one attempt before reading the snapshot. Large text records are downloaded in verified chunks and reassembled completely. An interrupted transfer can resume on the next sync, while the last complete cache remains usable.

During snapshot preparation, each `prepareSnapshot` request and status poll has up to 60 seconds in total. Discovery and the secure handshake must still finish within the first 10 seconds. The preparation loop stops after 30 minutes. An ordinary `status --live` keeps its 10-second request limit.

With compatible versions, the iPhone connection page shows progress for the current phase. Preparing days, checking saved notes, checking the catalogue, downloading changed text, organizing readable files and sending recordings each have their own totals. A new phase starts its own percentage. Cached audio is excluded. For a single recording the phone can show bytes sent since the accepted resume point. Short phases may pass too quickly to display a count. Older versions can still sync with fewer details. Wait for the desktop result before reporting success, especially if some recordings fail.

Each confirmed sync transfers and verifies one saved-data snapshot, then finishes. New recordings or transcripts arriving while it runs are excluded from that snapshot. The text sync checks source freshness once before committing the snapshot. Later audio downloads do not extend that observation. `sourceSnapshotAt` remains the capture time; `syncedAt` describes the local synchronization. `sourceSnapshotCurrent` is true only when that final check confirms the same device, snapshot, and scope are still current. A failed check, an unknown flag, or a newer snapshot leaves it false. This is not live monitoring after completion.

A confirmed sync on two compatible endpoints holds one lease until text, readable files and the selected audio are accounted for. During an all-audio sync the computer may publish the prepared files while receiving audio. The phone waits for the combined result. Check `timings.overlapSeconds` when comparing durations, as those steps overlap. Older versions still report individual outcomes and may show only the last phase.

When the user says that new content is available or asks to refresh, run one [sync with the chosen audio mode](#choose-audio-for-this-sync). Once text is saved, run `<auday> index-status`. If audio fails after the database commit, report the saved text separately and resume only the requested audio.

If an existing semantic index is configured, run `<auday> index` once after the sync. It reuses unchanged vectors and updates changed records. If no index exists, finish the text update without downloading a model or enabling a new capability. Missing dependencies or an index-update failure should be reported as a separate remaining limitation, not retried indefinitely. State the completed snapshot's capture time and whether more phone content may be available for the next explicit update. Do not restart merely because `sourceSnapshotCurrent` is false, and do not run a background update loop.

Operations that change the same local profile—sync, audio preparation, and audio download—wait for one another. Other profiles and cached reads remain available. A compatible phone also keeps the selected snapshot available under a temporary lease throughout a transfer, so another computer's update does not switch the content halfway through. Leases are released on success or failure; they do not make phone access permanent.

### Download and resume recordings

With a compatible phone, the skill streams audio files in batches over authenticated TLS connections. Older phones use the existing chunked protocol. Older desktop skills continue to fetch recordings on demand. Both transfer paths verify each completed file's SHA-256 before publishing it. The adjacent `.asset.json` preserves provenance and timeline mappings. A catalogue entry alone does not mean the recording is available offline.

For selected recordings, use `<auday> audio <asset-id>` or pass multiple IDs to one command. When the user wants all recordings from an already synchronized catalogue, run `<auday> audio --all`. The computer can reuse verified recordings offline. If a stream drops, the client attempts one automatic recovery after verifying that the original lease is still active. It does not reopen access on the phone. If the interruption persists, repeat the requested audio command to resume eligible partial files and skip completed ones. Never download the archive merely to test a connection.

For a single recording, check the returned `path`, asset metadata and `cacheHit`. For a batch, inspect `requested`, `downloaded`, `cached`, `failed`, `stopped`, `remaining` and `complete`. Explicit IDs return individual paths. `--all` omits those paths to keep large results manageable. A per-file failure can leave other files available. A connection or snapshot error can stop the batch.

After choosing all audio, inspect `audio` for the batch result even on a non-zero exit. Check `audio.complete` separately from `libraryStatus`, which describes the Markdown files. `audioDownloaded` alone can also be true after a partial download. When reporting a slow transfer include the software versions, file count, `audio.transport`, `audio.bytesDownloaded` and `audio.seconds` when present. For a single download, include `timings` and `transferRequests` when present.

## Recovery

| Result | Action |
| --- | --- |
| `not_paired` or missing OS credential | Start the local pairing prompt |
| `phone_connection_timed_out` or `phone_unreachable` | Keep access open, verify Wi-Fi and the current port, and reconnect if the manual address is stale |
| `phone_response_timed_out` | The secure connection succeeded but a snapshot reply was late. Bring the access page to the foreground and check `status --live`. The phone may have finished preparing even though the computer stopped waiting. Keep the current pairing. |
| `phone_authentication_failed` | The secure handshake failed. Verify the selected phone and existing password locally. Pair again if it changed |
| `local_network_permission_denied` | Check Local Network permission for the responsible desktop app or helper |
| `local_network_discovery_failed` or `phone_service_not_found_keep_connection_page_open` | Check the access page and discovery settings. Use a reachable manual address if available |
| `authentication_or_connection_failed` | The failing stage is uncertain. Check network reachability before pairing |
| `awaiting_phone_or_wrong_password` | Check the active phone page, reachable LAN, local-network permission, and matching password; do not retry without a bound |
| `another_library_exists` or `not_paired_here` | Ask the user; see [Decisions for the user](#decisions-for-the-user) |
| `saved_data_root_unavailable` | Ask the user; see [Decisions for the user](#decisions-for-the-user) |
| `snapshot_changed` | Check which stages completed. Refresh the preview if the user's choice was tied to a previous snapshot |
| `snapshot_busy` | Other transfers hold the phone's retained snapshots; let them finish, then retry the requested update once |
| `snapshot_preparation_failed` | Report `preparationError` when present: the phone's stage and code, such as `projection:duplicate_highlight_record`. Retry sync once after resolving it. A `projection:invalid_snapshot` or `projection:duplicate_<category>_record` code comes from the phone's saved data and recurs on every retry; report it with the Auday app version instead of retrying again. `audio` batches stopped this way carry the same field |
| `snapshot_preparation_timed_out` | The phone kept preparing for 30 minutes. Keep the page open and check status; do not start an unbounded retry loop |
| `record_chunk_hash_mismatch` or `record_hash_mismatch` | The cache was not replaced; retry the sync once |
| `source_device_changed` | Use a new profile; do not merge unrelated device archives |
| Interrupted audio | Repeat the same audio request to resume |
| `audio_hash_mismatch` | A corrupt partial is retained separately; a new attempt starts clean |
| `audio_access_denied` | Explain the text-only scope; request a phone-side scope change only if audio is needed |
| Phone offline | Use cached records and downloaded audio, stating the last successful sync time |

The cache is private local data. Do not commit it or move it into a cloud-synced folder without the user's direction. After a text-only sync the audio catalogue is empty and audio requests are denied. Previously saved files stay on disk. The Skill keeps local fingerprints so it can recognize unchanged recordings if the same phone shares them again. Reuse requires matching metadata and verified file contents. A missing fingerprint or a changed recording can require another download.

The cache is a persistent SQLite file, with `default` as the normal profile:

| Host | Default database |
| --- | --- |
| Mac | `~/Auday/<profile>/library.sqlite` |
| Windows | `%USERPROFILE%\Auday\<profile>\library.sqlite` |

A saved or `AUDAY_HOME` [location](#archive-location) replaces the `Auday` folder in these paths; an upgraded installation may still use the earlier location reported by `status`. It survives closing the agent or restarting the computer. Every successful sync also updates the profile's [maintained file library](library.md) in `library/`. `libraryStatus` reports this stage separately: a failed file refresh does not undo the verified SQLite sync. Run `<auday> library` to refresh the files from the saved database without contacting the phone. Downloaded audio remains in the profile's `audio/` directory. Resolve and show the actual local path when the user wants to browse it. The [readable export workflow](context.md#readable-files) remains available for separate static snapshots.
