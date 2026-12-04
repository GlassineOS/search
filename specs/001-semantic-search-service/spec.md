# Feature Specification: System semantic search service

**Feature Branch**: `spec-001-semantic-search-service`
**Status**: Draft
**Input**: "One system-wide service that lets any app search its own data by meaning, so no
app has to carry its own model. Apps hand it documents into collections they own; it reads
them once, answers questions per collection, keeps each collection private to its owner, works
offline and spares the battery."
**Builds on**: GlassineOS/docs decision 0011 (semantic search for the documentation: the
models, the profiles and why); this spec is the on-device counterpart for the person's own data.

## Context

Decision 0011 chose how the documentation is searched: a small multilingual-capable embedding
model, quantized, with a keyword index fused in, working in the browser and on a terminal.
That search serves published text. The person's own data (notes, journal entries, events,
mail, files) is different: it is private, it changes all the time, and every app that wants to
search it by meaning would otherwise ship its own model and its own index, costing storage,
memory and battery several times over.

This service is the one place on a device where text is turned into vectors and compared.
Apps own their data and decide what to put in; the service owns the model and the
arithmetic. The first user is the planner (GlassineOS/planner spec 003), which uses it to
let a journal page answer with related entries.

Terms used below:

- **Collection**: a named set of documents belonging to one owner, searched together.
- **Owner**: the app (and the person's session) that made a collection.
- **Document**: what an owner submits: an id, text, a language and small metadata.
- **Query**: a text asked of one collection.
- **Result**: a document id with a score and the document's metadata.
- **Model**: the one embedding model of the system (FR-020).
- **Index state**: how much of a collection's submitted documents the service has read.

## User scenarios

### Scenario 1 – An app searches its own data by meaning (Priority: P1)

**Given** an app with a few thousand entries and a service on the device, **When** the app
makes a collection and submits its entries, **Then** a moment later (or at the app's chosen
pace) its queries return the entries closest in meaning, ranked, as ids with scores; the app
shows them from its own data. The app carries no model.

### Scenario 2 – Meaning across languages (Priority: P1)

**Given** a collection with German and English entries, **When** the app asks in English for
something one German entry says, **Then** that entry is among the results; asking in German
finds English entries likewise.

### Scenario 3 – The collection stays private (Priority: P1)

**Given** two apps, each with a collection, **When** one asks to query or read the other's,
**Then** the service refuses and says it doesn't exist for it. **When** the owner shares a
collection with the other app for reading, **Then** that app can query it, never submit to
it or remove it; **When** the owner withdraws the sharing, **Then** it stops at once.

### Scenario 4 – Changes arrive at the app's pace (Priority: P1)

**Given** an app that submits changes once a day on charge, **When** it submits two hundred
changed documents and sets "when idle", **Then** the service reads them when the device is
idle or charging, not before, and the app's queries in between answer from what is read
so far, saying how far that is.

### Scenario 5 – Removing and changing (Priority: P1)

**Given** a submitted document, **When** the owner submits it again with the same id and
other text, **Then** the new text replaces the old in answers; **When** the owner removes it,
or its collection, **Then** it is in no later answer and the service keeps nothing of it.

### Scenario 6 – A better model arrives (Priority: P2)

**Given** a system update that ships a new model, **When** it is installed, **Then**
queries keep working on the old vectors while each owner is asked to hand its documents
again and the service re-reads them in the background; **When** a collection is fully
re-read, **Then** it answers with the new model, and the old model leaves when no
collection needs it.

### Scenario 7 – No service, no model (Priority: P3)

**Given** a device where the service isn't running or its model is missing, **When** an app
asks, **Then** it gets a plain "unavailable" and can carry on without it.

## Requirements

### Collections and documents

- **FR-001**: An app makes a **collection** by name. The collection belongs to its **owner**:
  the app, in the person's session. An app's collections are reachable only by it (FR-010).
  Making a collection that exists is not an error and changes nothing.
- **FR-002**: A **document** is submitted with an id (unique within its collection, chosen by
  the owner), its text, its language (a language tag; "unknown" is allowed) and small
  metadata: a few named fields of numbers, dates or short strings, for narrowing a query.
  Text and metadata have size limits, stated in the interface; too much is refused whole.
- **FR-003**: Submitting an id that exists replaces that document. Removing a document, and
  removing a collection, take effect for later queries at once; the service then keeps
  nothing of what was removed (FR-016).
- **FR-004**: Submissions go in batches and are acknowledged when the service has accepted
  them, not when they are read. The service reads them as FR-021 says. An owner can ask how
  much of a collection is read (the index state: documents read, waiting, and the model
  they were read with).
- **FR-005**: A collection has a quota (documents and total size), stated in the interface
  and reported to the owner when it is reached. A service-wide quota stops one app from
  using the device's storage.

### Queries

- **FR-006**: A **query** names one collection and gives text, how many results (up to a
  limit) and optionally a narrowing by metadata (fields equal to, or within a range). It
  returns results ranked by closeness in meaning: each with the document's id, a score and
  the document's metadata, and with the index state (FR-004), so the caller knows how
  complete the answer is.
- **FR-007**: A query's text is read by the service when it comes, not queued behind
  indexing (FR-021): a query is answered within 3 seconds on the slowest supported device
  with an up-to-date collection of 10,000 documents.
- **FR-008**: A query across a language boundary works (Scenario 2): the model is
  multilingual and the language of a document is a hint, not a filter. English and German
  are required; other languages are as good as the model allows and the service says which
  its model covers.
- **FR-009**: A query never changes a collection, and never reads text from another
  collection. A result gives no text of the document (FR-014).

### Privacy and ownership

- **FR-010**: A collection is private to its owner. Other apps, other sessions of the
  device and processes of the system can't list it, query it, count it or learn that it
  exists, unless the owner shares it (FR-011). A guest's session sees none of the person's
  collections.
- **FR-011**: The owner can share a collection read-only with a named app: the other app
  can query it and read its index state, but not submit, remove or share it. The owner can
  withdraw the sharing at any time. A person can see, in system settings, which apps
  have collections, how large they are and who has read access, and delete a collection.
- **FR-012**: Nothing a collection holds leaves the device by the service. The service has
  no network function for collections; the model is installed with the system's updates,
  not fetched by queries.
- **FR-013**: When an app is removed from the system, its collections are removed with it
  unless the person chooses to keep them (they then wait, unreadable, for the app to come
  back or for the person to delete them).

### What the service keeps

- **FR-014**: **The service keeps vectors, ids and metadata, and a content fingerprint per
  document; it doesn't keep the text.** Reasons: the text already lives in its owner's
  data and a second copy would double the person's most private content on the device
  (and the owner's own deletion, backup and encryption rules would no longer cover it);
  results only need ids, because the owner can show its own data; and vectors of a
  document are cheap to keep. The cost: the service can't re-read documents alone (FR-022).
  The fingerprint lets the owner's resubmission skip documents that haven't changed.
- **FR-015**: Vectors of text can be partly turned back into text, so the service treats
  them as the text's equal in privacy: stored in the owner's session area, readable only by
  the service, covered by whatever protection the person's data has (FR-017), and removed
  with the document.
- **FR-016**: Removing a document or a collection removes its vectors, ids, metadata and
  fingerprint from storage, not only from answers; space freed is reclaimed at the next
  maintenance, which the service finishes within a day.
- **FR-017**: A collection's files are in the person's data area and share its protection
  (encryption at rest, backup and wipe rules of the system). Where the owner wants
  its collection kept elsewhere, the collection lives there: **where a collection's data
  lives is the owner's property**: the owner may name a location for it that it controls
  (inside its own data folder), and the service reads and writes only there for that
  collection, so that the owner's backup, sync or deletion rules apply to it.

### The model

- **FR-020**: There is **one model** for the system: a multilingual embedding model, with
  English and German as the requirement, small enough for the system's slowest supported
  device (the order of 100 MB on disk and a few hundred megabytes of memory while in use,
  to be settled in the plan), under an open licence the project's rules accept, pinned by
  revision and checksum, working with no network. It is loaded only while work needs it,
  and freed after a short idle time.
- **FR-021**: **Indexing is gentle.** The service reads submitted documents in batches when
  the device is idle or charging, or at the owner's chosen schedule if it allows later
  (idle only, charging only, at a time of day, at once), never on the battery during use
  except for what the owner marked urgent, and in any case pausing when the battery is
  low. The owner sets the schedule per collection or per submission and changes it at any
  time. A single document's reading is small; the service never keeps the device awake for
  indexing and yields to the person's interaction.
- **FR-022**: **Model upgrades re-read in the background.** When the system's model changes,
  each collection keeps answering with the vectors it has, while the service asks the
  collection's owner to hand its documents again (a resubmission, FR-004). The owner is
  started when the service needs it (or at its next start) and answers by resubmitting at its
  chosen pace. The old and new vectors of a collection live side by side until it is
  fully re-read; queries use the vectors of the model the collection finished with, and
  the old model stays installed until no collection needs it. A collection whose owner
  doesn't answer keeps working with the old model; the system's settings say so.
- **FR-023**: One query reads with one model: never a mix of vectors from different models
  in one ranking.

### Interface

- **FR-030**: The service is reached by other apps through a stable system interface with
  these functions: make and remove a collection; submit documents; remove documents; query;
  ask the index state; share and unshare; list the caller's own collections. The
  interface is versioned (this spec's contract table) and refuses a caller it doesn't know
  at its version with a plain error.
- **FR-031**: Every function says plainly why it failed: unknown collection, not yours,
  over quota, text too large, model unavailable, service stopped.
- **FR-032**: The service identifies the caller by the system, not by what the caller says
  about itself; an app can't claim another app's name.
- **FR-033**: A command-line tool for people and agents (list the caller's
  collections, query a collection, show an index state) exists for the person's own
  collections, run as the person; it reaches only collections the person's session owns
  by the same rules as an app.

### Resources

- **FR-040**: The service uses no memory while no work is running except what it needs
  to answer queries from its collections' vectors, which are read on demand; with the device
  idle and no collection queried it holds no model and a small footprint (stated in the
  plan).
- **FR-041**: Storage per document is small: a vector and an id and the metadata, of the
  order of a kilobyte or two; a collection of 10,000 documents is a few tens of megabytes.
- **FR-042**: A query over 10,000 documents is fast enough for FR-007 without any index
  structure the service has to build; larger collections may build one, which is the
  service's business.

## Contracts

| Contract | Owned / consumed | Version | Spec location |
|---|---|---|---|
| The service interface: collections, documents, queries, index state, sharing | owned | 1, draft | this spec (FR-001–FR-033); the exact messages in the README |
| The model: which one, its pins and licence | owned | 1 | `glassine_docs/models.json` style pins; decision 0011 |
| Per-app identity and per-session data areas | consumed | — | the system's session and app model (`GlassineOS/docs`) |

## Device scope and risk

Device-neutral: any device with enough memory for the model. Risks: the person's
text goes through it, so privacy FR-010–FR-017 is the main safeguard; memory and battery
(FR-021, FR-040). No hardware risk.

## Acceptance

Host level, with a small model (or a stand-in with known vectors) and a fake clock:

- a collection made by one caller is invisible and unqueryable to another (listing, query,
  count, index state all say it doesn't exist); sharing gives read-only access and
  withdrawing removes it at once;
- a query returns ids ranked by closeness with scores, the metadata, and the index state;
  narrowing by metadata gives the same ranking minus excluded documents;
- English and German documents with the same meaning are each other's nearest results in a
  recorded set, at the quality the plan states;
- replace and remove: a replaced document answers with its new text only; a removed document
  and a removed collection leave no vector, id, metadata or fingerprint in storage after
  maintenance (checked in the files);
- the service stores no document text (the text of a submitted document does not appear
  in any file of the service);
- indexing: documents wait until the device is idle or charging, at the schedule asked,
  pause on low battery, and don't run for the owner's urgent flag more than the owner asked;
- queries are answered while indexing is running and during a model upgrade, with the index
  state saying how complete they are;
- model upgrade: collections answer with their old vectors until re-read; no ranking mixes
  models; the old model is removed when no collection needs it;
- quotas, size limits and error reasons are as FR-005, FR-002 and FR-031 say;
- an app removed from the system takes its collections with it, or leaves them unreadable.

On a device: query time, memory in use and battery cost of indexing a typical collection,
measured by the person with the plan's figures.

## Out of scope

- Keyword search, fusing keyword and meaning lists (the owner has its own keyword search
  over its own text, which the service can't see); the service only returns meaning.
- Searching documents the service doesn't hold, apps' files and the whole device's files
  as a feature: each app decides what it submits.
- Training, fine-tuning or choosing the model per app.
- Searching across collections or across apps.
- Fetching or storing anything over the network.
- The documentation search itself (decision 0011 and the existing tools) and the choice of
  its models, except that the service's model is chosen with the same rules.

## Key entities

- **Collection**: name, owner, documents' vectors and ids and metadata, the model it is read
  with, the sharing list, its schedule and quota.
- **Document**: id, text (not kept), language, metadata, fingerprint, vector.
- **Query** and **Result**: as in the terms above.
- **Model**: id, revision, checksum, licence, the languages it covers.
- **Index state**: counts of read and waiting documents, the model of its vectors, a
  re-read in progress or not.

## Edge cases

- **A document whose text is empty or whitespace**: refused with a reason; nothing is stored.
- **The same text submitted under two ids**: two documents; both come up in a query.
- **A query before anything is read**: an empty result and an index state saying nothing is read.
- **A model upgrade while an owner is removed**: the collection is removed with it (FR-013).
- **The owner's resubmission during a re-read has different ids than before**: documents not
  resubmitted in a full re-read are dropped when the re-read is declared finished by the
  owner; it is finished only by the owner's saying so.
- **The device is switched off during indexing**: nothing is lost; unread documents wait
  and read documents stay read.
- **Storage runs out**: the service refuses new submissions with a reason and keeps what it
  has.
- **Several sessions on one device**: each person's collections are separate with separate
  storage (FR-010).
- **A very long text**: it is read in parts and its vector is the combination of the parts;
  the limit of FR-002 stops absurd sizes.

## Assumptions

- The system can tell the service which app is calling and which session it is in.
- The system tells the service whether the device is idle, charging and low on battery.
- Apps can be started by the system to answer a resubmission request.
- One model is enough for English and German; where not, it is an open question below.
- The person's data area is protected by the system (encryption at rest).

## Open questions

- **Model choice for German.** The two models of decision 0011 (an 8 MB static model and
  a small English transformer) are English-first; the service needs a multilingual model
  that also does German well (and is under an accepted licence, small enough for the
  slowest device). Candidates to be measured on a German-and-English set in the plan; the
  quality of mixed-language entries decides.
- **Interface form.** The system message bus suggests itself (one name, per-caller
  identity from the bus, activation on demand), but it is left to the plan, including the
  command-line tool's route.
- **Text kept or not.** FR-014 keeps no text; the cost is the owner's resubmission on model
  upgrades. Whether this is acceptable for apps that can't be started on demand, or
  whether the service should keep an opt-in encrypted text copy per collection.
- **Quotas.** Actual numbers (documents, megabytes, text length).
- **A person's search across apps** (one box that asks every collection the person
  owns): out of scope here; whether it is wanted.
- **A shared device model between the search for documentation (decision 0011) and
  this service**: whether the documentation search can use the same model later.

## Success criteria

- **SC-001**: An app can search its own data by meaning with no model of its own, measured
  by the planner's journal needing none.
- **SC-002**: No test in which another app, session or process reads, counts or finds a
  collection it doesn't own or isn't shared with.
- **SC-003**: No document text is found in any file of the service after any set of
  operations (host test over its files).
- **SC-004**: German and English queries find each other's documents in the recorded set
  at least as well as the plan sets as the bar.
- **SC-005**: Indexing a collection of 10,000 documents on a device's idle charge costs
  less battery than the plan's figure and does not run on the battery in use.
- **SC-006**: A model upgrade never makes a collection stop answering.
