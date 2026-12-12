# Connection and local data

## Connection prerequisites

Give the user three short prerequisites: **connect both devices to the same Wi-Fi, allow Local Network access when asked, and keep the phone connection page open during transfer**. Use everyday language; do not lead with service names, network topology, or unusual connection arrangements. Explain extra troubleshooting only when a connection actually fails.

- Use the same Wi-Fi for the normal setup. If discovery fails despite that, check whether the network blocks communication between devices, as can happen on guest or public Wi-Fi.
- On iPhone, allow Auday's **Local Network** request. If it was denied, check **Settings → Privacy & Security → Local Network**. On macOS, allow the responsible desktop app or helper if prompted; the system may attribute a child tool's network access to its parent app. Do not claim permissions are granted merely because the listener started.
- On Windows, keep the required local-network access for the managed connection program available. If Windows Firewall or an organization policy blocks discovery, identify that specific block and use an allowed trusted-network path; do not disable the firewall. A manual host/port connection can help when multicast discovery alone is unavailable, but does not bypass network policy or authentication.
- Keep the phone's connection page in the foreground with access enabled during live reads. The desktop agent starts the bundled connection program as needed; there is no separate service for the user to start. Bluetooth is not required for this route.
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

The user enters the password locally. On Windows, `pair-window` opens a real local console whose password entry is not echoed; piped password input is refused. Saved secrets use Windows Credential Manager for the current user. Mac uses its local pairing window and Keychain. Never redirect password entry through agent tool input, chat, command arguments, or a file. `awaiting_local_password_input` is not a successful pairing. After the local prompt succeeds, run `status --live`, then `sync`.

Known local endpoints can use `--host <address> --port <port>`. On Mac, Apple peer-to-peer discovery and pairing both require `--peer-to-peer`; the client then connects to the Bonjour service endpoint, not a guessed IP address. Physical wireless behavior remains a separate validation requirement.

The phone stores its communication password in the iOS Keychain. Closing the page stops access and does not regenerate the password. The listener can get a different port each time access starts. Choosing **New password** stops access and requires every paired computer to pair again. Avoid resetting it to troubleshoot an unreachable address.

The phone generates a 16-character random Base32 secret, displayed in four groups. Case, whitespace, and hyphens are normalized. It contains 80 bits of randomness before key derivation. HKDF does not increase that entropy. Do not replace it with a six-digit PIN, a user-chosen phrase, or a bypass of authentication.

The secret is shared by authorized clients. This version does not provide per-computer credentials or revocation. Changing the password or closing access stops future reads, not already-exported copies.

### If discovery fails or the port changes

A successful scan can return an empty list. An error starting or running the browser is reported separately. Keep access enabled in the foreground. On iPhone versions that show the local address and port, tap that row to copy it. If only the port is visible, obtain the reachable phone address separately. An IPv6 endpoint looks like `[2001:db8::7]:50123`. Pass the host without brackets and the port as separate arguments.

For an existing synchronized profile, use the current endpoint with the saved OS credential. Only save a replacement after authenticating the same source phone. Use `--service` to go back to discovery when it works again.

```text
<auday> reconnect --host <address> --port <current-port>
<auday> reconnect --service <discovered-name>
<auday> status --live
```

Choose one reconnect command. A connection that has never synced has no verified archive identity to compare. For that case or a new pairing, run `<auday> pair-window --host <address> --port <current-port>` and enter the existing password locally. The address must be reachable from this computer. Manual entry does not bypass network isolation. Cross-network VPN operation has not been verified.

Compatible phones show recent authenticated activity, text or audio transfer, and whether the computer confirmed saving the text database. A generic transfer-ended message from an older client carries no success guarantee. Check the desktop result for file publication and audio outcomes. A timeout does not establish that the password changed.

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

Some results carry `"needsUserDecision": true` with `choices`. Stop, explain the situation in the user's language, present the choices with their consequences, and wait for the answer. Never pick one yourself, and never pass `--new-library` or clear a setting on the user's behalf.

- `saved_data_root_unavailable`: the saved archive location cannot be found, usually because its drive is disconnected. Nothing is created at that path. Ask whether to reconnect and retry, use another location (`--home <path> data-root --save`), or return to the default (`data-root --clear`). A new location needs pairing and a first full sync; the old archive stays where it is and can be selected again later with `--home <that path> data-root --save`. `data-root --clear` works without the missing drive or a runtime.
- `another_library_exists` (from `pair` or `pair-window`) or `not_paired_here` (from `sync`): this phone profile already has a library at another location (`otherLibraries`). Ask whether to keep using it (`--home <that dataRoot> data-root --save`) or start a separate library here (repeat with `--new-library`, then a first full sync).

The default keyword search combines whitespace-separated terms with AND and supports substring matching. It is distinct from the [local semantic mode](semantic-search.md), selected with `search --mode semantic` after preparing the local model and index. Keyword results carry `syncedAt`; use `nextOffset` with `--offset` to continue. `--date` matches a record's preserved ISO date, not a reconstructed date in the computer's current time zone. Some derived records lack `start`, so browse by kind or follow their sources.

`sync` defaults to incremental mode. With a phone advertising `incrementalRecords`, it reads a complete lightweight record manifest and downloads only new, changed, or locally damaged bodies in batches. Unchanged verified bodies are reused. Missing source IDs are removed from the searchable SQLite projection only after the entire captured snapshot verifies. Scope is part of snapshot identity; a changed scope revalidates all bodies. Text-only mode returns no audio catalogue and rejects audio requests.

Use `<auday> sync --mode full` for a user-requested full refresh or recovery verification. It downloads and verifies every record even when the snapshot identity is unchanged. It does not redownload audio or rebuild every semantic vector. With an older phone, incremental requests explicitly report `effectiveMode: "full"` and `fallbackReason: "phone_does_not_support_incremental_records"`; an unchanged intact legacy snapshot still avoids downloading bodies. Do not describe this fallback as incremental transfer.

The result distinguishes `downloadedRecords`, `reusedRecords`, `changedRecords` (new or changed local payloads), and `deletedRecords`. A first sync, or the first manifest sync of an older cache without verified wire fingerprints, needs all bodies once. The phone still prepares a fixed full snapshot and the lightweight manifest and audio catalogue remain complete; this is not a persistent change-log protocol or a claim that snapshot preparation becomes incremental.

An unchanged snapshot with verified local bodies and query columns skips the manifest and body transfer. Sync reports preparation, transfer/commit, and file-library durations separately. Cached `status` includes the last saved sync summary; `syncReportSaved: false` means the source sync completed but its final diagnostic summary could not be persisted.

With Skill 0.3.0 and an on-demand companion, enabling access and pairing do not prepare the archive. `status --live` may show `snapshotState: "idle"` and null counts. Run `sync` to request preparation; it waits for that one attempt before reading the snapshot. Large text records are downloaded in verified chunks and reassembled completely. An interrupted transfer can resume on the next sync, while the last complete cache remains usable.

Every invocation has a finite endpoint: capture one saved-data snapshot, transfer and verify it, then finish. New recordings or transcripts arriving while it runs are excluded from that snapshot. The client checks source freshness once at the end without starting another preparation. `sourceSnapshotAt` remains the capture time; `syncedAt` describes the local synchronization. `sourceSnapshotCurrent` is true only when that final check confirms the same device, snapshot, and scope are still current. A failed check, an unknown flag, or a newer snapshot leaves it false. This is not live monitoring after completion.

When the user says that new content is available or asks to refresh/sync again, run:

```text
<auday> sync
<auday> index-status
```

If an existing semantic index is configured, run `<auday> index` once after the sync. It reuses unchanged vectors and updates changed records. If no index exists, finish the text update without downloading a model or enabling a new capability. Missing dependencies or an index-update failure should be reported as a separate remaining limitation, not retried indefinitely. State the completed snapshot's capture time and whether more phone content may be available for the next explicit update. Do not restart merely because `sourceSnapshotCurrent` is false, and do not run a background update loop.

Operations that change the same local profile—sync, audio preparation, and audio download—wait for one another. Other profiles and cached reads remain available. A compatible phone also keeps the selected snapshot available under a temporary lease throughout a transfer, so another computer's update does not switch the content halfway through. Leases are released on success or failure; they do not make phone access permanent.

`audio` resumes partial downloads, verifies every chunk and the final SHA-256, and returns a local file path plus asset metadata. The adjacent `.asset.json` preserves provenance and timeline mappings. Audio metadata does not imply that the audio is downloaded. A downloaded result also carries `timings` (`prepareSeconds` for the phone's preparation, `transferSeconds`, `verifySeconds`) and `transferRequests`; include them, with the software versions, when reporting a slow download.

When a task needs several recordings, give all of their IDs to one `audio` command, or use `audio --all` for the whole synchronized catalogue, instead of running one command per recording. One command shares a connection session and a snapshot lease and prints one summary: `requested`, `downloaded`, `cached`, `failed`, `stopped`, `remaining`, and `complete`. An asset-level error such as `audio_unavailable` is listed under `failed` and the batch continues; a connection or snapshot failure sets `stopped` and ends it. Repeat the same command to resume: verified files are reused without the phone, and a partial file continues from its saved size. Explicit IDs also return each `path`. `--all` omits paths; each saved file's `.asset.json` identifies it, and a later `audio <asset-id>` returns the cached path offline. The command exits non-zero unless the batch is `complete`. Fetch the whole catalogue only at the user's request; it may be many gigabytes.

With a compatible phone, the audio catalogue is lightweight: the `audio` command prepares only the requested recording before downloading it. It keeps one snapshot identity for preparation and every chunk. Verified downloaded files can be reused offline without contacting the phone. Allow bounded preparation to finish rather than fetching every asset to test a connection. Do not treat a recent `syncedAt` as proof that the source is current.

## Recovery

| Result | Action |
| --- | --- |
| `not_paired` or missing OS credential | Start the local pairing prompt |
| `phone_connection_timed_out` or `phone_unreachable` | Keep access open, verify Wi-Fi and the current port, and reconnect if the manual address is stale |
| `phone_authentication_failed` | The secure handshake failed. Verify the selected phone and existing password locally. Pair again if it changed |
| `local_network_permission_denied` | Check Local Network permission for the responsible desktop app or helper |
| `local_network_discovery_failed` or `phone_service_not_found_keep_connection_page_open` | Check the access page and discovery settings. Use a reachable manual address if available |
| `authentication_or_connection_failed` | The failing stage is uncertain. Check network reachability before pairing |
| `awaiting_phone_or_wrong_password` | Check the active phone page, reachable LAN, local-network permission, and matching password; do not retry without a bound |
| `another_library_exists` or `not_paired_here` | Ask the user; see [Decisions for the user](#decisions-for-the-user) |
| `saved_data_root_unavailable` | Ask the user; see [Decisions for the user](#decisions-for-the-user) |
| `snapshot_changed` | The incomplete snapshot was not committed; sync the current snapshot once |
| `snapshot_busy` | Other transfers hold the phone's retained snapshots; let them finish, then retry the requested update once |
| `snapshot_preparation_failed` | Report `preparationError` when present: the phone's stage and code, such as `projection:duplicate_highlight_record`. Retry sync once after resolving it. A `projection:invalid_snapshot` or `projection:duplicate_<category>_record` code comes from the phone's saved data and recurs on every retry; report it with the Auday app version instead of retrying again. `audio` batches stopped this way carry the same field |
| `snapshot_preparation_timed_out` | The phone kept preparing for 30 minutes. Keep the page open and check status; do not start an unbounded retry loop |
| `record_chunk_hash_mismatch` or `record_hash_mismatch` | The cache was not replaced; retry the sync once |
| `source_device_changed` | Use a new profile; do not merge unrelated device archives |
| Interrupted audio | Repeat the same audio request to resume |
| `audio_hash_mismatch` | A corrupt partial is retained separately; a new attempt starts clean |
| `audio_access_denied` | Explain the text-only scope; request a phone-side scope change only if audio is needed |
| Phone offline | Use cached records and downloaded audio, stating the last successful sync time |

The cache is private local data, not project source. Do not commit it or move it into a cloud-synced folder without the user's direction. A scope reduction does not silently delete existing files; offline copies cannot be remotely recalled.

The cache is a persistent SQLite file, with `default` as the normal profile:

| Host | Default database |
| --- | --- |
| Mac | `~/Auday/<profile>/library.sqlite` |
| Windows | `%USERPROFILE%\Auday\<profile>\library.sqlite` |

A saved or `AUDAY_HOME` [location](#archive-location) replaces the `Auday` folder in these paths; an upgraded installation may still use the earlier location reported by `status`. It survives closing the agent or restarting the computer. Every successful sync also updates the profile's [maintained file library](library.md) in `library/`. `libraryStatus` reports this stage separately: a failed file refresh does not undo the verified SQLite sync. Run `<auday> library` to refresh the files from the saved database without contacting the phone. Downloaded audio remains in the profile's `audio/` directory. Resolve and show the actual local path when the user wants to browse it. The [readable export workflow](context.md#readable-files) remains available for separate static snapshots.
