# Local connection protocol

This document describes the iPhone protocol consumed by the macOS and Windows clients, including optional capability-negotiated extensions. The desktop repository does not contain the iPhone app or its data adapter. Synthetic loopback peers exercise the contract; they are not installed with the skill and do not certify physical wireless behavior. Both desktop platforms use the same scope and wire format.

## Discovery and authentication

- Bonjour service: `_auday-link._tcp`, domain `local.`.
- TLS PSK identity: `auday-workflow-link-v2`.
- TLS version: 1.2 only; cipher: `TLS_ECDHE_PSK_WITH_CHACHA20_POLY1305_SHA256` (`0xccac`). No plaintext fallback or early-data mode is used. This suite authenticates peers with the pre-shared key and does not exchange X.509 certificates. The Windows SSL context disables certificate/hostname validation specifically for this sole PSK suite; it does not permit an unauthenticated certificate-based alternative.
- The phone generates 16 uniformly selected symbols from `23456789ABCDEFGHJKLMNPQRSTUVWXYZ`. This is 80 bits of entropy. Group separators and case are normalized.
- HKDF-SHA256 derives a 32-byte key using salt `auday-workflow-link-v2` and info `tls-psk`. Derivation does not add entropy or turn this into a password-authenticated key-exchange protocol.

Use a generated secret, not a short human password. Possession of the shared secret grants the currently selected scope. This version has no per-computer authentication or revocation. Discovery metadata is unauthenticated until the handshake completes.

The Mac client uses its native Swift/Network bridge and stores secrets in macOS Keychain. The Windows client uses managed Python 3.13 TLS-PSK with OpenSSL, discovers the same Bonjour service with `zeroconf`, and stores secrets in Windows Credential Manager under the current user with local-machine persistence. Both enforce the same identity, derivation, TLS version, cipher, and framing. Windows does not implement Apple's peer-to-peer Wi-Fi extension; the normal shared-LAN path is supported.

Neither client stores secrets in the JSON connection file, SQLite cache, or a command argument. Windows pairing reads the user's password from a real local console without echo and refuses piped password input; `pair-window` launches that user-facing console. Mac uses its local prompt. Test interfaces accept synthetic secrets through process stdin solely for automated validation; they are not a user credential-entry path.

## Framing and operations

Each TLS connection carries one request. The response is one frame except for the negotiated binary batch described below. A frame is a four-byte unsigned big-endian length followed by UTF-8 JSON. Maximum frame size is 2 MiB. The synthetic test listener bounds concurrent clients and connection lifetime, and listens only on loopback.

The receiver accumulates stream fragments until the declared frame length is complete; a receive callback is not assumed to correspond to a whole frame. The sender marks its response as the final message and drains the connection until the peer closes or the bounded drain timeout expires. `contentProcessed` is not treated as proof of remote delivery. Skill 0.3.1 includes this stream-handling correction; native TLS regression tests include a complete 1.5 MB inline response.

How a client schedules its requests does not change this protocol. For ordinary framed operations within one command the desktop client keeps a single link process for sequential requests (`session`: one JSON request line in, one reply line out). That process reads the saved secret once and, on Windows, tries the address that last answered before repeating service discovery. Every request still makes its own authenticated connection, and nothing is resent after partial delivery. On macOS the client records which sources its link program was built from, so it asks the package manager only when they change. Earlier clients repeated all of this for every request, which for a recording meant once per 256 KiB.

Successful snapshot data replies normally include `ok`, `schemaVersion: 1`, `snapshot`, and `sourceDeviceID`. For an on-demand companion, control-plane status uses `null` for the snapshot and counts until preparation succeeds; this never means an empty archive. Client diagnostic output also includes the negotiated TLS version and cipher.

| `op` | Request fields | Result |
| --- | --- | --- |
| `status` | optional `lease` | Connection scope/capabilities and snapshot readiness; a lease selects its bound preparation/generation; never starts preparation |
| `prepareSnapshot` | optional `retry: true`, `useSnapshotLease: true` | Start or join one on-demand preparation; return immediately, with a lease when requested and supported |
| `acquireSnapshot` | `snapshot` | Acquire a lease for an already prepared generation, when supported |
| `releaseSnapshot` | `lease`, optional `snapshot`, negotiated `syncResult` | Release this token, including a pending preparation without an identity |
| `list` | `offset`, `snapshot`, optional `allowRecordChunks: true` | Up to 100 records or record-transfer descriptors and `nextOffset` |
| `recordManifest` | `offset`, `snapshot`, optional `lease` | With `incrementalRecords`: up to 1,000 `{id, recordTransfer}` descriptors and `nextOffset`, without bodies |
| `readRecords` | `ids` (1–100 unique IDs), `snapshot`, optional `lease` | With `incrementalRecords`: one descriptor per requested ID, optionally with Base64 `data` containing its exact JSON bytes |
| `assets` | `offset`, `snapshot`, optional negotiated `syncResult` | Up to 100 asset descriptors and `nextOffset`; no server paths |
| `read` | `id`, optional `snapshot`, optional `allowRecordChunks: true` | One inline record or record-transfer descriptor |
| `recordChunk` | `id`, `offset`, `length`, `snapshot` | Base64 bytes of one complete JSON record, with size and hashes |
| `prepareAudio` | `id`, `snapshot` | Prepare one permitted on-demand asset and return its size, hash, format, and timeline |
| `audio` | `id`, `offset`, `length`, `snapshot` | Base64 chunk, offset, total size, full hash, and chunk hash |
| `audioStream` | `snapshot`, `lease`, `items` | With `audioStreamV1`, return ordered asset headers and raw file bodies followed by a completion frame |

For the original `audio` operation, chunks are at most 256 KiB. A phone advertising `capabilities.largeAudioChunks: true` accepts an `audio` `length` of up to 1 MiB (1,048,576 bytes), which as Base64 still fits one frame; every capability remains a boolean. The client keeps 256 KiB with any phone that does not advertise it, and a request without `length` still returns at most 256 KiB. Capabilities are those saved by the last sync: if the phone rejects the larger size (`invalid_range`), or a larger frame does not arrive in time, the client continues the file with 256 KiB chunks. Record chunks remain 256 KiB. Unknown operations, including mutation requests, are rejected. Errors use `ok: false` and a bounded error identifier. The server accepts asset IDs, never arbitrary filesystem paths.

When `capabilities.snapshotLeases` is true, snapshot data operations (`list`,
`assets`, `read`, `recordManifest`, `readRecords`, `recordChunk`, `prepareAudio`, and `audio`) also accept the
operation's `lease` token. Clients do not send lease fields or operations to
companions that do not advertise this capability.

### On-demand snapshots and large records

Skill 0.3.0 introduced support for `capabilities.onDemandSnapshot` and `capabilities.chunkedRecords`. The phone opens its authenticated listener without reading the archive. Pairing and `status` are control operations only. `sync` explicitly sends `prepareSnapshot`, then polls `status` while `snapshotState` is `preparing`. The other states are `idle`, `ready`, and `failed`. One sync starts at most one preparation attempt. A failure needs a new explicit sync.

The desktop bounds preparation at 30 minutes. Each `prepareSnapshot` and each
preparation poll gets up to 60 seconds, including at most 10 seconds for
discovery, connection and authentication. These limits are local to the
desktop helper. The phone receives the same request fields as before.
An authenticated reply timeout (`phone_response_timed_out`) ends this sync
without issuing another preparation request. The phone can still complete
its work. A separate `status --live` keeps the ordinary 10-second limit.

The phone coalesces concurrent preparation requests. Source changes mark the existing snapshot non-current and do not automatically read the archive. A later explicit sync refreshes it. Closing access cancels preparation, revokes the snapshot and closes clients. A preparation failure leaves the connection available so the desktop can inspect status or request a retry.

For a lease-capable phone, `prepareSnapshot` with `useSnapshotLease: true` returns
an independent UUID `lease` while the state is either `preparing` or `ready`.
Poll `status` with that token; the result remains bound to this preparation even
if another client starts a later one. Once ready, keep its snapshot identity and
token for every data request. There is no unprotected ready-to-acquire interval.
One explicit sync captures one generation and then ends; newer arrivals are for
the next explicit sync, not a reason to repeat preparation automatically.

Release the token in a finally path after success, cancellation, or failure.
Pending/failed preparation can be released using only the token. A separate
audio operation first checks for a verified local file; if it needs the phone,
`acquireSnapshot` protects the locally cached generation and the same token is
reused through nested audio preparation and every chunk. A missing or evicted
generation stops the operation rather than silently selecting a new version.
The phone expires idle tokens after five minutes, renews them on requests, and
keeps in-flight operations protected. Its bounded retained generations can
return `snapshot_busy` when all available generations are active. A failed
release is safe to report without discarding already verified local data;
idle expiration eventually releases it.

With both `snapshotLeases` and `syncFeedback` advertised, a desktop client may
add `syncResult` to the normal text sync release. Use `textSaved` after the
verified SQLite transaction commits (including a verified unchanged snapshot)
or `textFailed` if text sync did not complete. These two values are reserved for text. Omit them on audio operations,
pending preparation releases and older phones. The field contains no record
content, paths or identifiers. It informs a temporary display on the phone
and changes no permissions, records, lease rules or retry decisions.
Release alone never implies success. The file library, audio, and semantic
index have separate results on the computer. A missing report does not
invalidate the desktop copy.

### One receipt per confirmed job

With `syncTaskV1`, `snapshotLeases`, `syncFeedback` and `syncProgressV1`, the desktop
holds one snapshot lease for the work the user selected. A preview has its own
lease and never represents a completed job. Database commit, file preparation
and an audio batch trailer alone cannot confirm the job. The desktop releases
the job lease once, after all selected work has settled.

| Final `syncResult` | Meaning |
| --- | --- |
| `textComplete` | Text-only access, database and readable library ready |
| `catalogueSaved` | On-demand choice, database, readable library and catalogue ready |
| `allSaved` | Database and readable library ready, all requested audio verified or reused |
| `textFailed` | Text failed before database commit |
| `filesFailed` | Database committed but file publication failed |
| `audioPartial`, `audioFailed` | Text and file library ready, some or all requested audio failed |
| `incomplete` | Text committed but the complete selection could not be confirmed |

After staging the file plan and closing its database read transaction, the desktop
may overlap file-only publication with audio transfer. The owner keeps the profile
and file locks, handles all network traffic and waits for both operations. After a
crash the existing durable plan still supports offline recovery. A job result ends
its progress display. A separate access window on the phone closes after ten
minutes of background inactivity. Accepted requests and active stream writes
renew that interval. This is an idle limit, not a guarantee of background execution.

### Optional phase progress

When the phone advertises both `syncProgressV1` and `snapshotLeases`, a
client holding a lease for the requested snapshot can include
`"syncProgress":{"completed":100,"total":250}` in these requests.
Both counts are integers with `0 <= completed < total`. They refer to
one phase of one sync. Ignore invalid hints. Never use them to select
content, decide whether to retry, or infer that a file was saved.

| Operation | Unit | Meaning |
| --- | --- | --- |
| `readRecords` | Pending text records | Verified records before this batch, excluding reused bodies |
| `audioStream` | Pending recordings | Items processed in earlier batches, including failed attempts and excluding cache hits |
| `status` with `snapshot` and `lease` | Library records | Records processed while preparing readable files after the SQLite commit |

The phone can derive catalogue progress from page offsets, advance the
audio count within a batch, and count bytes sent after the accepted
resume offset for a single recording. The desktop sends no additional
requests for text or audio batches. While building a large file library
it may send occasional status updates over the same authenticated link.
While validating and publishing the staged files the client may send
`"syncProgress":{"phase":"publishing"}` on the same leased `status` request.
With `syncTaskV1` the same hint can include `completed` and `total` for file operations. Without counts it shows activity only. Neither form confirms a save.
This client waits at least 1.5 seconds between updates, backs off on slow
connections and stops reporting after an error. Offline file maintenance
does not contact the phone. The final `syncResult` is independent of
progress. A phone without the capability receives the original requests
and the text lease is released before file maintenance.

The 2 MiB frame limit applies to each message, not an entire logical record. A record that cannot fit inline is represented in `list`/`read` as:

```json
{"id":"reflection:example","recordTransfer":{"encoding":"json-utf8","size":3500000,"sha256":"<64 lowercase hex characters>"}}
```

Clients must opt in with `allowRecordChunks: true`. Otherwise a page containing a large record fails with `chunked_records_required`, rather than silently yielding incomplete text. `recordChunk` requires the exact snapshot identity and returns `id`, `offset`, `size`, `sha256`, `chunkSHA256`, and Base64 `data`. Its raw chunk length is at most 256 KiB. Byte ranges refer to the full UTF-8 JSON representation, so splitting a multibyte character between chunks is valid; decoding happens after reassembly.

The client validates every chunk's identity, offset, length and hash, then the complete record hash and ID. Content-addressed partial files allow a subsequent sync to resume. Only fully verified records participate in the atomic cache replacement. Records keep their original identity and full payload, including all saved source citations. No truncation or artificial extra records is used. An unchanged snapshot still avoids all body downloads.

The desktop JSON parser has a separate 128 MiB per-record resource bound. Malformed, inconsistent, or larger descriptors stop synchronization without replacing the last complete cache. This is not a claim of unlimited archive size. Existing eager companions remain compatible with Skill 0.3.0; on-demand companions advertise `minimumSkillVersion: "0.3.0"`.

The separation of metadata and content follows the same engineering pattern as [LocalSend's preparation/transfer phases](https://github.com/localsend/protocol/blob/main/README.md#4-file-transfer-http-aka-upload-api). Snapshot-bound byte ranges follow the consistency principle of [HTTP Range and If-Range](https://www.rfc-editor.org/rfc/rfc9110.html#section-14). The Auday wire format remains its existing authenticated TLS JSON protocol; these references are design precedents, not claims of HTTP or LocalSend wire compatibility.

### Negotiated page sizes and recovery

When the phone advertises both `bulkPagesV1` and `snapshotLeases`, a client with the
matching snapshot and lease can request `bulk: true` on `recordManifest` (up to
2,000 descriptors), `readRecords` (up to 400 unique IDs) or `assets` (up to 400
entries). The byte budget, integrity checks and chunk fallback still apply.
Pages may contain fewer entries. Follow `nextOffset` until it is null.
Without this opt-in the original limits below apply. `list` is unchanged.

If a leased page or audio stream is interrupted, the desktop can make one
short status probe per lease. It retries only after authentication with the
same snapshot and lease and an appropriate access scope. A stream resumes
at the first unfinished item, validating the full file against its SHA-256.
Authentication failures, invalid frames and missing terminal confirmations
do not trigger automatic retries. A successful audio retry is reported as
`streamRetries: 1` in the audio summary.

### Incremental record transfer

A phone advertising `capabilities.incrementalRecords: true` supports `recordManifest`
and `readRecords` in the same immutable generation and lease as other data operations.
The manifest covers every record in stable page order, with up to 1,000 entries per
page within the response byte budget to reduce connection overhead. Each entry uses the existing
`recordTransfer` schema (`encoding: "json-utf8"`, byte `size`, and `sha256`) for the
phone's exact serialized record bytes. The client verifies page cursors, unique IDs,
and the complete `recordCount` before using absence as a deletion.

`readRecords` returns every requested descriptor, with `data` for bodies that fit
the bounded response. It rejects empty, duplicate, unknown, non-string, or more than
100 IDs. A descriptor without `data` is completed with `recordChunk`; this handles
large individual records and batches whose combined bodies exceed the frame budget.
Clients validate exact size, SHA-256, UTF-8 JSON, ID, and descriptor agreement with
the manifest. A batch may arrive in any order but may not omit or duplicate IDs.
The normal 2 MiB frame and 128 MiB per-record parser limits still apply.

The desktop stores each verified wire fingerprint separately from a checksum of
its saved JSON representation. It never assumes Swift and Python serialize JSON
identically. Default `sync --mode incremental` reuses a record only when device,
access scope, wire fingerprint, and local body checksum agree. Missing or damaged
local rows are fetched again, including when the phone snapshot is unchanged.
`sync --mode full` ignores reuse and retrieves all bodies. It does not expand access
scope, delete downloaded audio or user notes, or rebuild all semantic vectors.

Only a fully verified projection commits, in one SQLite transaction. Removed IDs
leave the query projection; unchanged rows are not rewritten. Interrupted transfers
keep the prior snapshot usable. The manifest and audio catalogue remain complete
metadata transfers, and phone snapshot preparation still projects the full archive.
This protocol does not require a durable change log, retained history cursor, or
server-side per-computer state.

Older companions remain supported through `list`. The result reports requested and
effective modes plus an explicit fallback reason. The first upgraded synchronization
without saved wire fingerprints downloads all bodies once. A capability claim followed
by an invalid manifest or batch fails safely rather than silently falling back and
masking an inconsistent snapshot.

### Choosing what to download

The scope controls access. With audio access enabled, a desktop client can read
the catalogue for one snapshot before asking whether to download all missing
recordings (the default) or defer audio. A preview does not prepare recordings
or transfer text bodies. `estimatedBytes` is an optional positive size hint
from stored metadata. It is excluded from the canonical snapshot digest for
backward compatibility. It is never a download length or an integrity check.
A client may estimate from duration if no size is known. Pending audio is
recomputed from verified local files when the user answers. Release the
preview lease before waiting. Bind the answer to the same phone, scope and
snapshot, and fail closed if that snapshot is unavailable.

With `audioFeedbackV1` the client can mark preview catalogue reads and their
lease release `syncResult: "preview"` so the phone does not announce a finished
sync. For audio downloads the final release can instead carry `audioSaved`,
`audioPartial` or `audioFailed`. Only a successful, complete batch may report
`audioSaved`. Cache-only reuse requires no phone connection. The phone ignores
audio outcomes outside the audio scope. Display feedback is advisory and does
not change the archive or grant any rights.

### Binary audio batches

Only use `audioStream` under `text-and-audio-read-only` when `audioStreamV1`,
`onDemandAudio` and `snapshotLeases` are all true. Use the same TLS-PSK and
control framing as other requests. Each request contains a valid snapshot
and lease plus `items`, an ordered array of 1–64 unique catalogue IDs.
Each item has `id` and integer `offset` (zero for fresh downloads). For resume,
add the prior complete-file `sha256`. No paths are transmitted.

The response consists of the following on the same TLS connection.

1. For each item in order, a length-prefixed JSON header. On success it has
   `ok: true`, `snapshot`, `sourceDeviceID`, `offset` and the same `asset` fields
   returned by `prepareAudio`. Invalid resume ranges or a digest mismatch
   restart at zero. A nonzero accepted offset must match the request and hash.
2. Immediately after a successful header, exactly `asset.size - offset` raw
   bytes without Base64 or per-chunk requests. Each JSON header remains under
   the existing 2 MiB bound. A file body may span many bounded I/O buffers.
   A failed item has only a header with `ok: false`, `id` and `error`. It has no
   bytes. Global errors have no ID and terminate the request.
3. A length-prefixed JSON terminal frame carries `ok: true`, `complete: true`,
   `snapshot`, `sourceDeviceID` and `count` (all items, including failed items).
   Validate it before claiming that the stream finished. EOF alone is not an
   acknowledgement. A terminal frame does not erase any item failures.

Closing access cancels the stream. A read failure after a body starts ends
the connection without injecting JSON into audio. The desktop verifies
the complete SHA-256, including any partial prefix, before publishing each
recording. It keeps verified files across an interrupted batch. Resume
explicitly. An old phone's rejection of the operation before the first
body can use the original chunk protocol. Do not retry authentication,
integrity, snapshot or scope errors on a weaker transport.

### On-demand phone audio

Skill 0.2.0 also accepts a server advertising `capabilities.onDemandAudio: true`. Its catalogue may return an asset with `preparation: "on-demand"` and a stable 64-character `contentRevision` instead of an eagerly prepared file hash and size. This revision describes the source version; it is not a download-integrity hash.

On the original chunk path, before downloading such an asset the client sends `prepareAudio` with `id` and `snapshot`. The reply contains a ready `asset` with the same ID, `size`, `sha256`, `mime`, `duration`, and `timeline`. The phone resolves only that catalogue entry through its existing retained-audio reader. Preparation is bounded by a 90-second client timeout; it neither uploads audio nor prepares the entire recording archive. Range transfer and final hash verification then use the existing `audio` operation. Older eager catalogues remain supported.

The phone maintains a bounded preparation cache. If an entry was evicted during transfer, the client may prepare it once more and continue only if its hash and size still match. Changed sources or snapshots stop the download for an explicit resync.

When present, `snapshotCapturedAt` and `snapshotCurrent` describe the phone's source snapshot independently of the computer's `syncedAt`. The client performs one final plain `status` check, without a lease or another preparation. It preserves the original capture time and reports `sourceSnapshotCurrent: true` only if the device, snapshot, and scope match and the final flag is the boolean `true`. A newer generation, unavailable status, or missing/invalid flag yields false. This reflects the completion check, not a promise that the phone remains unchanged afterward.

## Scopes and snapshots

`text-only-read-only` exposes transcripts, Highlights, summaries, reflections, and memories. It returns an empty audio catalogue, omits direct audio asset references from the text projection, and rejects both `prepareAudio` and `audio`.

`text-and-audio-read-only` additionally exposes saved audio assets. Neither scope permits writing, deleting, controlling recording, or generating content on the phone. A request cannot increase scope.

The test peer reads an immutable synthetic `library.json` projection. Snapshot identity hashes the projection and scope. A production adapter must produce stable IDs and a consistent saved-data snapshot; do not expose a mutable app database directly. This fixture publisher is test-only; it is not a mobile implementation or a desktop runtime feature.

The client commits complete snapshots transactionally. Incremental-capable phones transfer only bodies that cannot be safely reused; legacy companions reuse an intact unchanged snapshot. An interrupted or inconsistent snapshot leaves the previous cache intact. There is no durable incremental event log. Scope reductions update subsequent syncs but cannot recall exported or offline copies.

Writers sharing a canonical profile directory hold a reentrant thread lock and a
cross-process `operation.lock` file for the entire sync or audio operation. This
prevents an earlier sync from overwriting a later one and prevents a prepared
asset from being written into another snapshot's catalogue. Different profiles
are independent; cached reads do not wait for network operations. The lock file
is retained rather than removed on release. Forked workers must create new
clients and SQLite connections instead of reusing inherited instances.

## Data projection

Records use stable `id` values and one of `transcript`, `highlight`, `summary`, `reflection`, or `memory`. Preserve source IDs, original timestamps/time zones, saved/generated status, and revision information. Candidate memories remain candidates.

An on-demand catalogue entry contains its `id`, `preparation: "on-demand"`, and `contentRevision`, with available source timing metadata. Prepared or eager assets include `mime`, `size`, `sha256`, duration, and timeline spans when available. Catalogue metadata does not mean the file has been prepared or downloaded. The test peer's `path` is local to its export root and never sent to the client. A timeline span maps `fileStart`/`fileEnd` seconds to a timezone-aware `recordedStart`; gaps must not be compressed into invented wall-clock continuity.

Do not include API keys, OS credential-store items, internal configuration, or unrelated files in the projection. “All text” refers to authorized Auday business data, not the entire application container.

## Current limits

- The desktop setup baseline is macOS 13+ (13.3+ for the pinned semantic runtime) and Windows 10/11 x64. Windows ARM64 and Linux are not part of this baseline.
- Physical Apple peer-to-peer Wi-Fi, device energy use and router compatibility require separate testing.
- The connection page must be open for initial authentication. An authenticated transfer can continue while the app is backgrounded if iOS grants runtime. The phone restricts background sockets to previously authenticated peers and still requires TLS for each request. Closing access, cancellation, system expiry or a network change can interrupt the operation. On wake the phone checks the idle deadline before accepting more reads. A network request cannot generally wake a suspended iPhone app.
- The cache is user-private but is not an independently encrypted database. Use OS account and storage protections.
- Shared-secret lifecycle, device management, production signing/notarization, and large-archive scaling need further work before broad distribution.
