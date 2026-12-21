# CogKuraBench

CogKuraBench is a deterministic benchmark for long-term AI memory systems. It replays a versioned project history against a memory backend, asks queries at simulated times, and scores whether the backend retrieved the right evidence, updated after changes, forgot stale facts, and selected a usable working-memory context.

The current development version is 0.3.12, using the verified Core 0.20.5 wheel. Layer A scoring does not use an LLM, and a deterministic run does not call external APIs.

This repository owns datasets, ground truth, the backend contract, execution, metrics, and reports. It does not own CogKura's algorithms or any other memory implementation.

## What it measures

Each query is tagged with a capability. Results are reported per capability. There is no combined benchmark score.

| Capability | What the score reflects |
| --- | --- |
| Direct, episodic, and associative recall | Whether expected event IDs appear in the ranked retrieval list |
| Temporal recall | Current-state accuracy versus historical-state accuracy |
| Knowledge update | Whether replacement evidence is retrieved and stale IDs stay out |
| Forgetting | Suppression of obsolete or noisy evidence without dropping relevant long-term items |
| Working memory | Whether expected evidence fits the query's token budget |
| Learning | Change in retrieval after explicit feedback |
| Metamemory | Detection of missing knowledge and conflicts |
| Interference | Whether a backend correctly identifies query-relevant competing memories |
| Transient interference | Whether valid proactive/retroactive competition produces bounded current-retrieval suppression without affecting unrelated memories (`cogkura-interference` profile) |
| Persistent inhibition | Whether explicit selective use creates a scoped inhibitory trace that later reduces the unselected competitor's accessibility, then recovers (`cogkura-inhibition` profile) |
| Source authority | Whether one explicitly authorised fact becomes semantic memory while ordinary single observations still require recurrence (`cogkura-authority` profile) |
| Source assessment | Whether evidence coverage, semantic state, source identity and pass-local decisions match declared observable facts (`cogkura-source` profile) |
| Authoritative correction | Whether an authorised correction or withdrawal updates current semantic knowledge while historical state stays available (`cogkura-correction` profile) |

Expected evidence is always a benchmark event ID, never a backend-internal key.

## Requirements

- Python 3.11 or later
- [uv](https://docs.astral.sh/uv/)

## Install

For a fresh checkout, copy the verified Core 0.20.5 wheel from the private backup’s `verified-core/` directory to `wheels/cogkura-0.20.5-py3-none-any.whl` before syncing. The lockfile pins its SHA-256.

Install the locked dev environment:

```bash
uv sync --dev --locked
```

That is enough for `oracle`, `token-overlap`, and `full-history`.

To evaluate CogKura as well:

```bash
uv sync --extra cogkura --dev --locked
```

The CogKura and PostgreSQL extras require `cogkura==0.20.5`. Embedded validation requires
a Python build linked to a SQLite version accepted by Core; see the
[SQLite validation guidance](docs/embedded-validation-0.19.6.md). Frozen comparison
exceptions apply only to the exact version, commit, gold and values approved.

For PostgreSQL validation, install all extras and provide a disposable database:

```bash
uv sync --all-extras --dev --locked
export COGKURA_POSTGRES_MEMORY_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/cogkura_bench
```

Tests apply Core migrations. Database benchmarks reset their fixture tenants;
use a disposable database. Missing database configuration leaves parity unexecuted.

The earlier 0.3.12 candidate validated Core 0.18.4. Its approved stale-readmission
correction intentionally changes one previously frozen query. The user approved
that exact version/commit/hash exception; the full gate passes with 392 unchanged
signatures plus that correction. Original gold and raw failed comparison remain
intact. See the [explicit review](docs/review-0.18.4-withdrawn-readmission-deviation.md)
and [validation findings](docs/findings/source-provenance-freeze-0.3.12.md).
The [0.3.11 findings](docs/findings/source-aware-metamemory-0.3.11.md) retain the
earlier passing Core 0.18.3 baseline. Publication remains a separate release step.

The [embedded validation guide](docs/embedded-validation-0.19.5.md) and
[findings](docs/findings/embedded-core-0.19.5.md) describe the previously validated candidate,
the three-backend comparisons, and the preserved Python 3.11 frozen-gold differences.
The [public 0.19.5 findings](docs/findings/embedded-core-0.19.5-public-release.md)
preserve its release-specific results. The [0.19.6 public release findings](docs/findings/embedded-core-0.19.6-public-release.md)
record the benchmark results and separately approved differences for its exact commit.

## First run

Start with the mini golden dataset and the oracle backend. Oracle returns the declared expected evidence, so it checks the harness rather than ranking a memory system.

```bash
uv run cogkura-bench datasets
uv run cogkura-bench validate-dataset mini
uv run cogkura-bench run --dataset mini --backend oracle
```

A successful run prints each capability's primary metric and writes:

- `results/mini/oracle/<timestamp>.json`
- `results/mini/oracle/<timestamp>.summary.md`

Then run a real retrieval baseline on the same dataset:

```bash
uv run cogkura-bench run --dataset mini --backend token-overlap
```

If you installed the CogKura extra:

```bash
uv run cogkura-bench run --dataset mini --backend cogkura
uv run cogkura-bench compare cogkura token-overlap --dataset mini
uv run cogkura-bench inspect direct-001 --backend cogkura --dataset mini
```

`demo` narrates a subset of story queries. It defaults to `software_project_v1` and the `cogkura` backend.

```bash
uv run cogkura-bench demo --backend token-overlap
uv run cogkura-bench demo --dataset helios_v1 --backend cogkura
```

Atlas and Helios commands live in [docs/scenarios.md](docs/scenarios.md).

## How a run works

The runner walks a compiled action stream on a simulated clock. Events later than the current time are not ingested, so a query cannot see the future.

```mermaid
sequenceDiagram
    autonumber
    participant Runner as BenchmarkRunner
    participant Clock as Simulated clock
    participant Backend as MemoryBackend
    participant Eval as Metrics

    Runner->>Backend: reset()
    loop Each timestamp in the action stream
        Runner->>Clock: advance_to(timestamp)
        Runner->>Backend: ingest events with time at or before now
        Runner->>Backend: prepare(as_of=now)
        opt Backend supports maintain
            Runner->>Backend: maintain(as_of=now)
        end
        alt Query
            Runner->>Backend: retrieve
            Backend-->>Runner: RetrievedItem source_event_ids
            opt select_context and a prompt budget
                Runner->>Backend: select_context
            end
            opt assess for metamemory or abstain queries
                Runner->>Backend: assess
            end
            Runner->>Eval: evaluate_query
        else Feedback
            opt Backend supports learn
                Runner->>Backend: apply_feedback
            end
        end
    end
    Eval-->>Runner: BenchmarkResult
```

Scoring compares benchmark event IDs to each query's expected, acceptable, and forbidden lists using ranked `RetrievedItem` groups for primary metrics. Adapter metadata is observational only.

## Architecture

CogKuraBench is a consumer of memory systems. Adapters implement `MemoryBackend` and must map retrieved memories back to benchmark event IDs.

```mermaid
flowchart LR
    DS["Versioned datasets"] --> Runner["BenchmarkRunner"]
    Runner --> Protocol["MemoryBackend"]
    Protocol --> Items["RetrievedItem<br/>benchmark event IDs"]
    Items --> Metrics["Capability metrics"]
    Metrics --> Report["JSON and Markdown reports"]
```

```mermaid
flowchart TB
    Bench["CogKuraBench"]
    Bench --> Domain["Neutral domain models"]
    Bench --> Datasets["datasets/"]
    Bench --> Metrics["metrics/"]
    Bench --> Evaluation["evaluation/"]
    Bench --> Adapters["Backend adapters"]
    Adapters --> Oracle["oracle"]
    Adapters --> Token["token-overlap"]
    Adapters --> Full["full-history"]
    Adapters --> Cogkura["cogkura extra"]
```

Useful starting points in the tree:

- `datasets/` versioned scenario files (`manifest.json`, `events.jsonl`, `queries.jsonl`, `feedback.jsonl`)
- `src/cogkurabench/models.py` frozen domain models
- `src/cogkurabench/runner.py` clock, ingest, query, and feedback
- `src/cogkurabench/backends/` adapters and the `MemoryBackend` protocol
- `src/cogkurabench/metrics/` scoring
- `src/cogkurabench/evaluation/` aggregation and reports

More detail is in [docs/architecture.md](docs/architecture.md).

## Datasets

`--dataset` takes the directory name under `datasets/`. Result folders use the manifest `name`, so Atlas writes to `results/software-project-v1/` and Helios to `results/helios-v1/`.

| CLI name | Events | Queries | Feedback | Role |
| --- | ---: | ---: | ---: | --- |
| `mini` | 15 | 12 | 2 | Golden fixture for harness correctness |
| `software_project_v1` | 61 | 24 | 3 | Project Atlas, about 60 simulated days |
| `helios_v1` | 550 | 49 | 3 | Project Helios, about 180 simulated days, paraphrase and interference |
| `customer_decision_context_v1` | 149 | 1 | 0 | Customer decision context, evidence-group working-memory diagnostics |
| `interference_v1` | 16 | 8 | 0 | Competition diagnostics fixture (scenarios A–H) |
| `transient_interference_v1` | 20 | 10 | 0 | Frozen historical transient-interference fixture from Core 0.17.1 |
| `transient_interference_v2` | 13 | 12 | 0 | Current behavioural transient-interference fixture for the 0.17.6 contract |
| `persistent_inhibition_v1` | 7 | 14 | 0 | Controlled persistent-inhibition fixture (4 uses) |
| `persistent_inhibition_software_v1` | 24 | 23 | 0 | Software persistent-inhibition workload (11 uses) |
| `persistent_inhibition_customer_v1` | 14 | 18 | 0 | Customer persistent-inhibition workload (8 uses) |
| `source_authority_v1` | 27 | 19 | 0 | Controlled source-authority admission fixture |
| `authoritative_corrections_v1` | 35 | 26 | 0 | Controlled correction and withdrawal fixture |
| `source_aware_metamemory_v1` | 23 | 26 | 0 | Released source inspection fixture |
| `source_aware_metamemory_v2` | 23 | 26 | 0 | Source inspection with complete known correction and withdrawal transitions |

Queries tagged `core` appear as a second table in `compare` output and summary Markdown.

`transient_interference_v1` stays frozen for longitudinal comparison. `transient_interference_v2` is the current behavioural fixture for the 0.17.2+ eligibility contract and the Core 0.17.6 reachability correction. Interference findings: [docs/findings/interference-0.3.5.md](docs/findings/interference-0.3.5.md). Transient v2 findings: [docs/findings/transient-interference-0.3.7.md](docs/findings/transient-interference-0.3.7.md). `persistent_inhibition_v1` is the controlled persistent-inhibition fixture. `persistent_inhibition_software_v1` and `persistent_inhibition_customer_v1` are the longer stateful workloads. Persistent inhibition findings: [docs/findings/inhibition-0.3.6.md](docs/findings/inhibition-0.3.6.md) and [docs/findings/persistent-inhibition-workloads-0.3.8.md](docs/findings/persistent-inhibition-workloads-0.3.8.md). `source_authority_v1` is the controlled fixture for explicit source authority. Findings: [docs/findings/source-authority-0.3.9.md](docs/findings/source-authority-0.3.9.md). `authoritative_corrections_v1` validates replacement, withdrawal, and historical retrieval. Findings: [docs/findings/authoritative-corrections-0.3.10.md](docs/findings/authoritative-corrections-0.3.10.md).

Customer decision context findings: [docs/findings/customer-decision-context-0.3.3.md](docs/findings/customer-decision-context-0.3.3.md) (structured relationships; see also [0.3.2 fixture integrity](docs/findings/customer-decision-context-0.3.2.md), [0.3.1 lifecycle](docs/findings/customer-decision-context-0.3.1.md) and [0.3.0 baseline](docs/findings/customer-decision-context-0.3.0.md)).

## Backends

| Backend | Purpose |
| --- | --- |
| `oracle` | Returns declared expected evidence. Validation infrastructure, not a competitor. |
| `token-overlap` | Shallow deterministic lexical baseline |
| `full-history` | All currently visible events, in chronological order |
| `cogkura` | Optional CogKura 0.17.x adapter |
| `cogkura-interference` | CogKura adapter with transient behavioural interference enabled |
| `cogkura-inhibition-recording` | CogKura adapter that records inhibitory traces without applying them |
| `cogkura-inhibition` | CogKura adapter with persistent inhibition applied to recall |
| `cogkura-authority-control` | CogKura adapter with a two-episode recurrence threshold and authority bypass off |
| `cogkura-authority` | CogKura adapter with a two-episode recurrence threshold and authority bypass on |
| `cogkura-correction-control` | Authority enabled, explicit corrections disabled, recurrence threshold 2 |
| `cogkura-correction` | Authority and explicit corrections enabled, recurrence threshold 2 |

Unsupported optional capabilities return `None`. Backends must not fake features they do not provide.

To plug in another memory system, implement `MemoryBackend` in `src/cogkurabench/backends/base.py` and register it in `src/cogkurabench/backends/registry.py`. Adapter notes are in [docs/backends.md](docs/backends.md).

## Commands

| Command | What it does |
| --- | --- |
| `cogkura-bench datasets` | List dataset directory names |
| `cogkura-bench validate-dataset <name>` | Load and check a dataset |
| `cogkura-bench run --dataset <name> --backend <backend>` | Score one backend and write `results/` |
| `cogkura-bench compare <backends...> --dataset <name>` | Run several backends and print capability tables |
| `cogkura-bench inspect <query-id> --backend <backend> --dataset <name>` | Replay the dataset and print one query |
| `cogkura-bench demo --dataset <name> --backend <backend>` | Narrated walkthrough of story queries |

`run` writes results unless you pass `--no-write`. `--quiet` hides the capability summary. `inspect` replays the full dataset so the simulated clock and ingest order stay honest.

## Reading results

`run` prints each capability's primary metric. The Markdown summary also includes a core-query table when tags are present. Temporal recall reports `temporal_historical_accuracy` as a secondary column.

Use `inspect` when a query looks wrong. It shows gold IDs, structured cues, retrieved items, and per-item diagnostics. Primary scoring uses ranked `RetrievedItem` groups.

Abstain queries (`should_abstain`) are excluded from retrieval averages such as Recall@K and MRR, but they still contribute to metamemory counts.

Metamemory scores from CogKuraBench 0.1.0 are not comparable to 0.1.1 without a corrected baseline. Primary retrieval scores from 0.1.x are not directly comparable to 0.2.0 because top-K is item-based in 0.2.0. Metric definitions are in [docs/metrics.md](docs/metrics.md).

## Documentation

- [`docs/architecture.md`](docs/architecture.md)
- [`docs/benchmark.md`](docs/benchmark.md)
- [`docs/metrics.md`](docs/metrics.md)
- [`docs/scenarios.md`](docs/scenarios.md)
- [`docs/backends.md`](docs/backends.md)
- [`docs/roadmap.md`](docs/roadmap.md)
- [`docs/findings/transient-interference-0.3.7.md`](docs/findings/transient-interference-0.3.7.md)
- [`docs/findings/authoritative-corrections-0.3.10.md`](docs/findings/authoritative-corrections-0.3.10.md)
- [`docs/findings/source-authority-0.3.9.md`](docs/findings/source-authority-0.3.9.md)
- [`docs/findings/persistent-inhibition-workloads-0.3.8.md`](docs/findings/persistent-inhibition-workloads-0.3.8.md)
- [`docs/findings/inhibition-0.3.6.md`](docs/findings/inhibition-0.3.6.md)
- [`docs/findings/interference-0.3.5.md`](docs/findings/interference-0.3.5.md)
- [`docs/findings/interference-0.3.4.md`](docs/findings/interference-0.3.4.md)
- [`docs/findings/customer-decision-context-0.3.3.md`](docs/findings/customer-decision-context-0.3.3.md)
- [`docs/findings/customer-decision-context-0.3.1.md`](docs/findings/customer-decision-context-0.3.1.md)

## License

Apache 2.0. See [LICENSE](LICENSE).
