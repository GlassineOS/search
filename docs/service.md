# The system search service

`glassine_search/` is the on-device counterpart of the documentation search: one
session-bus service (`org.glassine.Search1`) that turns apps' documents into vectors and
compares them, so no app carries a model. The contract is
[`specs/001-semantic-search-service/spec.md`](../specs/001-semantic-search-service/spec.md);
this page is how the code meets it, what is assumed, and where it is partial.

The messages are written down in
[`glassine_search/org.glassine.Search1.xml`](../glassine_search/org.glassine.Search1.xml)
(D-Bus introspection XML with the semantics in its comments; a test checks it against what
the service implements). What the *service* calls on an app is in
[`org.glassine.Search1.Client.xml`](../glassine_search/org.glassine.Search1.Client.xml).

## Interface in short

| Call | Does |
|---|---|
| `MakeCollection(name, location)`, `RemoveCollection(name)`, `ListCollections()` | the caller's own collections; making an existing one changes nothing |
| `Submit(collection, [(id, text, language, metadata)], options)` | whole batch or nothing; returns when accepted, not read; same id replaces; unchanged text is not read again |
| `RemoveDocuments(collection, ids)` | gone from answers at once, from storage at the next maintenance |
| `Query(collection, text, limit, filter)` | `[(id, score, metadata)]` best first, plus the index state; read now, never queued behind indexing |
| `IndexState(collection)` | read, waiting, lost, model, re-read progress |
| `Share` / `Unshare` / `Shares` / `ListShared` | read-only sharing with a named app; a shared collection is `owner-app-id:name` |
| `SetSchedule`, option `schedule` | `idle-or-charging` (default), `idle`, `charging`, `at:HH:MM`, `now` (urgent) |
| `FinishReread(collection)` | the owner says its model-upgrade resubmission is complete |
| `GetLimits()`, `GetModel()` | the limits; the model and the languages it covers |

Errors are `org.glassine.Search1.Error.<Name>`: `UnknownCollection`, `NotYours` (shared
read-only), `OverQuota`, `TextTooLarge`, `InvalidArgument`, `ModelUnavailable`,
`ServiceStopped`, `UnknownCaller`, `StorageFull`, `NotAllowed`. Messages never contain text
the caller sent. Another app's unshared collection is always `UnknownCollection`, in the same
words as one that does not exist.

`org.glassine.Search1.Admin` (same object) is for the settings app and the command-line
tool (FR-011, FR-033): list collections with sizes and sharing, index state, quotas,
delete, app removal (`AppRemoved(app, keep)`), models in use.

Command line (the person's own collections, read only): `glassine-search list`,
`glassine-search query APP:NAME "text" [-n 5] [-w day>=2026-03-01]`,
`glassine-search state APP:NAME`, all with `--json`.

## What is kept

Per collection one SQLite file (`secure_delete` on, rollback journal in DELETE mode, no
write-ahead log): `docs` (id, language, metadata, fingerprint), `vec` (float16 unit vector per
model) and `pending` (the ids of documents accepted but not yet read). **No text, in any
file**: a test submits unique words, runs every operation and scans every file. The
fingerprint is a per-collection keyed hash (a stored value says nothing about the text to
anyone else).

Documents waiting to be read keep their text **in memory only**, so the service does not
exit while any wait. This is the one place the spec pulls two ways: FR-014 forbids a text copy
"in any form", and the edge case says unread documents wait through a power-off. Here a
restart keeps what was *read*; documents that were still waiting are `lost` in the index
state and the owner gets `ResubmitRequested(collection, "restart")` (same path as the
model upgrade). Their text is not written down to avoid it.

Where: `$XDG_DATA_HOME/glassine/search/` (the person's data area, so its encryption, backup
and wipe rules apply). A collection made with a `location` (a path *relative to the app's own
data folder*) lives there instead (FR-017); `..`, absolute paths and links out of the folder are
refused. A 10,000-document collection is about 11 MB at 384 dimensions (about 1.1 KB per
document), well inside the default quota of 100,000 documents / 200 MB.

## Indexing and the model

`Submit` is acknowledged when accepted. A worker thread reads waiting documents in batches
of up to 8, in the background, with a lower CPU priority, pausing for 2 s after any query, never
holding the device awake, and only when the schedule allows: a low battery that is not
charging pauses everything (urgent too); `now` ignores idleness; everything else needs the
device idle or charging; `at:HH:MM` needs that time of day as well. Idle, charging and low
battery come from a provider: the default reads `/sys/class/power_supply` and logind's
`IdleHint` (`GLASSINE_SEARCH_POWER=idle,charging,low` overrides it); an image with its own
idea replaces it.

The model is looked for in `$GLASSINE_SEARCH_MODELS` (default
`/usr/share/glassine/search/models`), one directory per model with a `model.json`
manifest (see `glassine_search/model.py`). If nothing is installed every call that needs it
answers `ModelUnavailable` naming the path, and listing, removing and settings still work
(Scenario 7). The model is loaded when work needs it and freed after 60 s idle; the vectors
of a queried collection are held in memory and freed likewise.

**Model upgrade (FR-022/FR-023).** The model with the highest `generation` is the current one.
When it differs from a collection's, the service marks a re-read, calls
`org.glassine.Search1.Client.ResubmitRequested(collection, "model")` on the owner's bus name
(started by the bus if the app is activatable; repeated at each service start until done), and
keeps answering from the old vectors. The owner resubmits with option `reread`; new vectors
are written beside the old ones, and ordinary submissions during the re-read are written for
both. `FinishReread` (the owner's word, refused while resubmitted documents still wait)
switches the collection, drops documents that were not resubmitted and deletes the old
vectors. A query uses one model: the one the collection finished with. `Admin.ModelsInUse`
says which models are still needed; removing the others is the packaging's job.

## The model, chosen by measurement (FR-020)

Public data only (XQuAD, CC BY-SA 4.0: the same 240 paragraphs and 1,190 questions in English
and German; nothing is committed), host CPU, 2 threads, the shipped (int8) form, MRR@10.
`tools/measure-embedding-models.py` reproduces it (`make measure-search-models`).

| model | size | en→en | de→de | en→de | de→en | mixed | mixed cross | sentences | sent. cross | para ms | query ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| **paraphrase-multilingual-MiniLM-L12-v2** (Apache-2.0) | 127 MB | 0.852 | 0.797 | 0.806 | 0.789 | **0.802** | **0.785** | **0.690** | **0.661** | 33 | 5.3 |
| multilingual-e5-small (MIT) | 135 MB | **0.956** | **0.936** | **0.892** | **0.886** | 0.735 | 0.506 | 0.645 | 0.457 | 32 | 5.1 |
| static-similarity-mrl-multilingual-v1 (Apache-2.0) | 111 MB | 0.892 | 0.845 | 0.828 | 0.775 | 0.793 | 0.696 | 0.678 | 0.597 | 0.5 | 0.1 |
| potion-multilingual-128M (MIT) | 149 MB | 0.834 | 0.784 | 0.699 | 0.653 | 0.664 | 0.476 | 0.544 | 0.387 | 0.7 | 0.1 |

The first four columns ask a corpus of one language; "mixed" asks one corpus whose
documents are half English, half German (a person's journal) with questions in both languages;
"cross" is the part where the question's language differs from the document's. "sentences"
is the same at sentence level (short entries). Query time against 10,000 stored vectors adds
about 2 ms (brute force; 22–30 ms end to end in the service with a metadata filter).

**Choice: paraphrase-multilingual-MiniLM-L12-v2**, int8 ONNX. FR-008 and Scenario 2 are about
collections that hold both languages and a hint, not a filter: there the e5 model prefers
documents in the question's language (0.51 cross against 0.78), and MiniLM is best on every
mixed measurement; e5 wins only when the corpus is one language. The static models are 60 to
80 times cheaper per document (battery, SC-005) and need no onnxruntime, but rank across languages in a mixed collection worse (0.70 against 0.78 on paragraphs,
0.60 against 0.66 on sentences; the 111 MB table also costs memory) and the others lose more. Costs of the choice: it needs `onnxruntime` and `tokenizers`
(no musl wheel on PyPI for the former; Alpine edge packages `onnxruntime`, `py3-tokenizers` and
`py3-jeepney`), its window is 128 tokens so longer text is read in parts of about 400
characters and the vector is the mean of the parts, and about 33 ms per paragraph on a
desktop core (the device figure is owed). Because the model is a manifest and the service
re-reads on model change, swapping to another candidate later is the supported path, not a
rewrite. The pins are in `glassine_search/models.json`; `tools/make-search-model.py`
builds the model directory from them (never committed; the weights ship as their own package).

The recorded en/de set of the plan's bar (SC-004) is `tests/fixtures/search_pairs.json`:
24 invented sentence pairs in one collection of 48 documents; with a sentence as the query
(its own document left out) its translation must be the nearest for 90 % and among the first 3 for
95 % of the queries (measured 100 % / 100 %). `make check-search-model` runs it against the real
model.

## Identity (FR-032) and who may do what

The service never takes an identity from an argument. The bus daemon's credentials of the
caller's connection give process and user; a *resolver* turns that into an app id. The default
resolver reads what a Linux session records: a Flatpak sandbox's `.flatpak-info`, or the
systemd scope/service the app was started in (`app-<launcher>-<App.Id>-<n>.scope`).
Callers of another user are refused. This is an assumption in place of the system's app model
(spec: "the system can tell the service which app is calling"): an image with its own
model replaces `glassine_search.identity.Resolver`.

| Caller | Main interface | Admin |
|---|---|---|
| an app | its own collections; shared ones read-only | refused (`NotAllowed`) |
| the settings app (`org.glassine.Settings`, configurable) | as an app | list, quotas, delete, app removal, models in use; no queries |
| a process of the same user outside any app (a terminal) | `UnknownCaller` | list, index state, query across apps; read only (`--no-person` turns it off) |

"The person's own process" is the default reading of FR-033 (a shell is not an app and has no
app id); it is as trusted as the person's files already are. Images that want it stricter
use `--no-person`.

## Resources (FR-040–FR-042)

Idle exit after 300 s without calls and nothing waiting (D-Bus starts it again);
`data/glassine-search.service` (a user unit, untested here) adds a low CPU and I/O weight and
memory limits. Brute-force search over the vectors, no index structure: a 10,000-document
query is about 25 ms on the host after the first (about 150 ms cold).

## Not done here

On-device figures (query time, memory, battery of indexing) are owed, as is installing the
activation file and unit on an image; the settings UI itself; removal of unused model files
(the service reports, the packaging removes); the client in the planner.
