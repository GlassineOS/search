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
| `Submit(collection, [(id, text, language, metadata)], options)` | whole batch or nothing; returns when accepted, not read; same id replaces (the old vector, metadata and fingerprint stop answering at once; the document waits until the new text is read); unchanged text is not read again |
| `RemoveDocuments(collection, ids)` | gone from answers at once, from storage at the next maintenance |
| `Query(collection, text, limit, filter)` | `[(id, score, metadata)]` best first (scores equal to 6 decimals order by document id), plus the index state; read now, never queued behind indexing |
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

`org.glassine.Search1.Admin` (same object) is for the system settings app only (FR-011): list
collections with sizes and sharing, quotas, delete, app removal (`AppRemoved(app, keep)`),
models in use. It never queries.

Command line (FR-033, by the same rules as an app, read only): `glassine-search list`,
`glassine-search query NAME "text" [-n 5] [-w day>=2026-03-01]`, `glassine-search state NAME`,
all with `--json`. It sees what its own identity owns or has had shared with it
(`OWNER-APP-ID:NAME`); a process the system cannot place as an app is refused with
`UnknownCaller`.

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

Public data only (XQuAD, CC BY-SA 4.0, pinned commit: the same 240 paragraphs and 1,190
questions in English and German; nothing is committed), host CPU (one desktop core pair, 2
threads), the shipped (int8) form, MRR@10. `tools/measure-embedding-models.py` reproduces it
(`make measure-search-models`).

**The rule, fixed before choosing:** the spec's collections hold both languages (Scenario 2:
the language is a hint, not a filter), so the best score on the *mixed* tasks wins (mean of the
two columns "mixed" and "sentences"); within 0.01 the cheaper model (CPU per document,
runtime needs) decides. The first four columns (a corpus of one language) are reported
because they are what a monolingual collection would see.

| model | size | en→en | de→de | en→de | de→en | mixed | mixed cross | sentences | sent. cross | **mixed score** | para ms | query ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **paraphrase-multilingual-MiniLM-L12-v2**, read as the service reads it (400-character parts) (Apache-2.0) | 127 MB | 0.859 | 0.824 | 0.839 | 0.807 | 0.827 | 0.811 | 0.688 | 0.659 | **0.758** | 56 | 5.7 |
| the same, first 128 tokens only | 127 MB | 0.852 | 0.797 | 0.806 | 0.789 | 0.802 | 0.785 | 0.690 | 0.661 | 0.746 | 33 | 5.3 |
| multilingual-e5-small (MIT) | 135 MB | **0.956** | **0.936** | **0.892** | **0.886** | 0.735 | 0.506 | 0.645 | 0.457 | 0.690 | 32 | 5.1 |
| static-similarity-mrl-multilingual-v1 (Apache-2.0) | 111 MB | 0.892 | 0.845 | 0.828 | 0.775 | 0.793 | 0.696 | 0.678 | 0.597 | 0.736 | 0.5 | 0.1 |
| the same, 512 dimensions | 57 MB | 0.883 | 0.840 | 0.820 | 0.766 | 0.788 | 0.686 | 0.675 | 0.594 | 0.731 | 0.4 | 0.1 |
| potion-multilingual-128M (MIT) | 149 MB | 0.834 | 0.784 | 0.699 | 0.653 | 0.664 | 0.476 | 0.544 | 0.387 | 0.604 | 0.7 | 0.1 |

"mixed" asks one corpus whose documents are half English, half German (a person's journal)
with questions in both languages; "mixed cross" is the part where the question's language
differs from the document's; "sentences" is the same at sentence level (short entries). Query
time against 10,000 stored vectors adds about 2 ms (brute force; 22 to 30 ms end to end in the
service with a metadata filter).

**Choice: paraphrase-multilingual-MiniLM-L12-v2**, int8 ONNX, read in parts. It is best on
every mixed measurement (by 0.022 on the mixed score, past the 0.01 where cost would decide).
This is a judgment call: e5 is far better when a collection is mostly one language
(0.96 against 0.86 on English) and falls to 0.51 cross-language in a mixed one, because it
prefers documents in the question's language. The static models are about 100 times cheaper per
document (battery, SC-005) and need no onnxruntime, but rank across languages in a mixed
collection worse (0.70 against 0.81 on paragraphs, 0.60 against 0.66 on sentences). Costs of
the choice: it needs `onnxruntime` and `tokenizers` (no musl wheel on PyPI for the former;
Alpine edge packages `onnxruntime`, `py3-tokenizers` and `py3-jeepney`), its window is 128 tokens
so longer text is read in parts of about 400 characters and the vector is the mean of the
parts, and 56 ms per 840-character paragraph on a desktop core pair (the device figure is
owed). Because the model is a manifest and the service re-reads on model change, switching
to another candidate later (e5 if the journal turns out monolingual) is the supported path, not
a rewrite. The pins are in `glassine_search/models.json`; `tools/make-search-model.py` builds the
model directory from them (never committed; the weights ship as their own package).

The recorded en/de set of the plan's bar (SC-004) is `tests/fixtures/search_pairs.json`:
24 invented sentence pairs in one collection of 48 documents; with a sentence as the query
(its own document left out) its translation must be the nearest for 90 % and among the first 3 for
95 % of the queries (measured 100 % / 100 %). `make check-search-model` runs it against the real
model.

## Identity (FR-032) and who may do what

The service never takes an identity from an argument. The bus daemon's credentials of the
caller's connection give process and user; a *resolver* (`glassine_search.identity`) turns
that into an app id, from what the session records about an app
([decision 0019](https://docs.glassine.org/decisions/0019-app-identity/)): a Flatpak
sandbox's `.flatpak-info`, else the app's own control group, which is the last name of the
process's cgroup path (`app-<launcher>-<App.Id>-<n>.scope`; a `-` inside the id is written
`\x2d`). On GlassineOS the launch helper `glassine-app-run` starts every app in such a group
and the background manager keeps the name in each of its groups
(`/glassine-bg/frozen/app-glassine-org.example.Notes-812.scope` is still
`org.example.Notes`). systemd's launchers write the same form, so the rule is one. Only a
reverse-DNS id counts. Callers of another user are refused. The group name is a convention,
not a boundary between unsandboxed apps.

| Caller | Main interface | Admin |
|---|---|---|
| an app (or the CLI, as whatever app the system says it is) | its own collections; shared ones read-only | `NotAllowed` |
| the settings app (`org.glassine.Settings`, configurable) | as an app | list, quotas, delete, app removal, models in use; no queries |
| a process the resolver cannot place as an app | `UnknownCaller` | `NotAllowed` |

Nobody lists, counts or queries a collection they do not own or were not given.

## Resources (FR-040–FR-042)

Idle exit after 300 s without calls and nothing waiting (D-Bus starts it again);
`data/glassine-search.service` (a user unit, untested here) adds a low CPU and I/O weight and
memory limits. Brute-force search over the vectors, no index structure: a 10,000-document
query is about 25 ms on the host after the first (about 150 ms cold).

## Where the spec pulls two ways, and what was built

The code does the safer reading and says so.

1. **Waiting text vs. FR-014.** Text of documents not yet read is held in memory only
   (see "What is kept"): a restart loses it, the documents show as `lost`, and the owner is asked to resubmit
   (`ResubmitRequested(restart)`). That is how "nothing is lost" is met without keeping text.
2. **FR-033's CLI has an app identity of its own.** A bare terminal is not an app, so the
   tool is `org.glassine.SearchCli` (`data/org.glassine.SearchCli.desktop`, an entry launchers
   don't show): it starts itself again through `glassine-app-run` under that id, from
   wherever it was started. It reaches what that id owns or was given, not the collections
   of other apps. Where there is no launch helper it is whatever the system says, and a
   process the system can't place is refused.
3. **FR-011 / FR-005 settings** are the Admin interface only; the Settings UI is not here.

## Not done here

On-device figures (query time, memory, battery of indexing) are owed, as is measuring the
cost of the worker's 5 s wake-up and the 15 s logind idle query while documents wait, as is installing the
activation file and unit on an image; the settings UI itself; removal of unused model files
(the service reports, the packaging removes); the client in the planner.
