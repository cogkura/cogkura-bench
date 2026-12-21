"""Benchmark execution runner."""

from __future__ import annotations

import platform
import subprocess
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from cogkurabench import __version__
from cogkurabench.backends.base import MemoryBackend, SourceAssessmentBackend
from cogkurabench.clock import BenchmarkClock
from cogkurabench.evaluation.evaluator import (
    aggregate_capability_results,
    apply_learning_deltas,
    evaluate_query,
    finalize_metamemory_metrics,
)
from cogkurabench.evaluation.report import write_result_json, write_summary_markdown
from cogkurabench.evaluation.result import (
    BenchmarkResult,
    CapabilityResult,
    EnvironmentInfo,
    QueryResult,
    UseResult,
)
from cogkurabench.exceptions import ValidationError
from cogkurabench.metrics.authoritative_corrections import (
    finalize_authoritative_correction_metrics,
)
from cogkurabench.metrics.competition import finalize_competition_metrics
from cogkurabench.metrics.persistent_inhibition import (
    compute_inhibition_trace_metrics,
    finalize_inhibition_trace_metrics,
    finalize_persistent_inhibition_metrics,
)
from cogkurabench.metrics.source_assessment import finalize_source_assessment_metrics
from cogkurabench.metrics.source_authority import finalize_source_authority_metrics
from cogkurabench.metrics.transient_interference import finalize_transient_interference_metrics
from cogkurabench.models import (
    AssessmentRequest,
    BenchmarkAction,
    BenchmarkDataset,
    Capability,
    ContextRequest,
    FeedbackAction,
    ProjectEvent,
    QueryAction,
    RetrievalRequest,
    RetrievalResponse,
    UseAction,
    UseRequest,
)
from cogkurabench.source_models import SourceAssessmentRequest


class BenchmarkRunner:
    """Execute a benchmark dataset against a memory backend."""

    async def run(
        self,
        dataset: BenchmarkDataset,
        backend: MemoryBackend,
        *,
        results_dir: Path | None = None,
        write_results: bool = True,
    ) -> BenchmarkResult:
        """Run the benchmark and return scored results."""
        started_at = datetime.now(UTC)
        start_time = time.perf_counter()

        await backend.reset()

        ingested_ids: set[str] = set()
        pending_events: list[ProjectEvent] = list(dataset.events)
        pending_events.sort(key=lambda event: (event.timestamp, event.sequence, event.id))
        events_by_id = dataset.event_by_id()
        queries_by_id = dataset.query_by_id()

        query_results: list[QueryResult] = []
        use_results: list[UseResult] = []
        retrievals_by_query_id: dict[str, RetrievalResponse] = {}
        actions_by_time: dict[datetime, list[BenchmarkAction]] = defaultdict(list)
        for action in dataset.actions:
            actions_by_time[action.timestamp].append(action)

        clock = BenchmarkClock(
            current=dataset.events[0].timestamp if dataset.events else started_at
        )

        for timestamp in sorted(actions_by_time):
            clock.advance_to(timestamp)

            newly_visible = [
                event
                for event in pending_events
                if event.timestamp <= timestamp and event.id not in ingested_ids
            ]
            if newly_visible:
                await backend.ingest(newly_visible)
                ingested_ids.update(event.id for event in newly_visible)

            skip_encoding = any(
                isinstance(action, QueryAction) and action.query.skip_episode_encoding
                for action in actions_by_time[timestamp]
            )
            await backend.prepare(as_of=clock.current, encode_episodes=not skip_encoding)
            if backend.capabilities.maintain:
                await backend.maintain(as_of=clock.current)

            for action in sorted(
                actions_by_time[timestamp],
                key=lambda item: item.sequence,
            ):
                if isinstance(action, QueryAction):
                    query = action.query
                    request = RetrievalRequest(
                        query_id=query.id,
                        query=query.query,
                        as_of=clock.current,
                        limit=query.retrieval_limit,
                        goal=query.goal,
                        valid_at=query.valid_at,
                        entity_ids=query.entity_ids,
                        predicate=query.predicate,
                        object_value=query.object_value,
                        tenant_id=query.tenant_id,
                        subject_id=query.subject_id,
                        repeat_consolidation=query.repeat_consolidation,
                        extra_consolidations=query.extra_consolidations,
                    )
                    response = await backend.retrieve(request)
                    retrievals_by_query_id[query.id] = response

                    context_response = None
                    should_select_context = (
                        backend.capabilities.select_context
                        and query.prompt_budget_tokens is not None
                    )
                    if should_select_context:
                        context_request = ContextRequest(
                            query_id=query.id,
                            query=query.query,
                            as_of=clock.current,
                            goal=query.goal,
                            valid_at=query.valid_at,
                            prompt_budget_tokens=query.prompt_budget_tokens,
                            entity_ids=query.entity_ids,
                            predicate=query.predicate,
                            object_value=query.object_value,
                        )
                        context_response = await backend.select_context(context_request)

                    assessment_response = None
                    if backend.capabilities.assess and (
                        query.should_abstain or query.capability is Capability.METAMEMORY
                    ):
                        assessment_request = AssessmentRequest(
                            query_id=query.id,
                            query=query.query,
                            as_of=clock.current,
                            goal=query.goal,
                            valid_at=query.valid_at,
                            should_abstain=query.should_abstain,
                            entity_ids=query.entity_ids,
                            predicate=query.predicate,
                            object_value=query.object_value,
                        )
                        assessment_response = await backend.assess(assessment_request)

                    source_assessment = None
                    if (
                        backend.capabilities.source_assessment
                        and query.source_inspection is not None
                    ):
                        source_assessment = await cast(
                            SourceAssessmentBackend, backend
                        ).inspect_sources(
                            SourceAssessmentRequest(
                                query=query.query,
                                as_of=clock.current,
                                valid_at=query.valid_at,
                                tenant_id=query.tenant_id,
                                subject_id=query.subject_id,
                                spec=query.source_inspection,
                            )
                        )
                    query_results.append(
                        evaluate_query(
                            query,
                            response.items,
                            latency_ms=response.latency_ms,
                            events_by_id=events_by_id,
                            context_response=context_response,
                            assessment_response=assessment_response,
                            backend_metadata=dict(response.backend_metadata),
                            context_backend_metadata=(
                                dict(context_response.backend_metadata)
                                if context_response is not None
                                else {}
                            ),
                            context_items=(
                                context_response.items if context_response is not None else ()
                            ),
                            competition_observations=response.competition_observations,
                            competition_diagnostics_supported=(
                                backend.capabilities.competition_diagnostics
                            ),
                            transient_interference_observations=(
                                response.transient_interference_observations
                            ),
                            transient_interference_supported=(
                                backend.capabilities.transient_interference
                            ),
                            persistent_inhibition_observations=(
                                response.persistent_inhibition_observations
                            ),
                            persistent_inhibition_supported=(
                                backend.capabilities.persistent_inhibition
                            ),
                            source_authority_observations=response.source_authority_observations,
                            source_authority_supported=backend.capabilities.source_authority,
                            explicit_source_authority=(
                                backend.capabilities.explicit_source_authority
                            ),
                            authoritative_correction_observations=(
                                response.authoritative_correction_observations
                            ),
                            authoritative_correction_supported=(
                                backend.capabilities.authoritative_correction
                            ),
                            corrections_enabled=backend.capabilities.corrections_enabled,
                            source_assessment=source_assessment,
                            source_assessment_supported=backend.capabilities.source_assessment,
                            semantic_decisions_supported=backend.capabilities.semantic_decisions,
                        )
                    )

                elif isinstance(action, UseAction):
                    use = action.use
                    if use.query_id not in retrievals_by_query_id:
                        raise ValidationError(
                            f"use {use.id} has no retrieval for source query {use.query_id}"
                        )
                    if not backend.capabilities.record_use:
                        continue
                    use_response = await backend.record_use(
                        UseRequest(
                            use_id=use.id,
                            source_query_id=use.query_id,
                            selected_event_ids=use.selected_event_ids,
                            as_of=clock.current,
                            request_id=use.request_id,
                        )
                    )
                    if use_response is None or not backend.capabilities.inhibition_traces:
                        continue
                    trace_metrics, trace_diagnostics = compute_inhibition_trace_metrics(
                        use,
                        use_response.inhibition_traces,
                    )
                    use_results.append(
                        UseResult(
                            use_id=use.id,
                            source_query_id=use.query_id,
                            selected_event_ids=use.selected_event_ids,
                            expected_inhibited_event_ids=use.expected_inhibited_event_ids,
                            inhibition_traces=use_response.inhibition_traces,
                            metrics=trace_metrics,
                            diagnostics=trace_diagnostics,
                            backend_metadata=dict(use_response.backend_metadata),
                        )
                    )

                elif isinstance(action, FeedbackAction):
                    if backend.capabilities.learn:
                        await backend.apply_feedback(action.feedback)

        query_results = apply_learning_deltas(query_results, queries_by_id)
        duration_ms = (time.perf_counter() - start_time) * 1000.0
        capability_results = aggregate_capability_results(query_results)
        metamemory_metrics = finalize_metamemory_metrics(query_results)
        if metamemory_metrics and Capability.METAMEMORY.value in capability_results:
            existing = capability_results[Capability.METAMEMORY.value]
            capability_results[Capability.METAMEMORY.value] = type(existing)(
                capability=existing.capability,
                query_count=existing.query_count,
                metrics={**dict(existing.metrics), **metamemory_metrics},
            )
        elif metamemory_metrics:
            capability_results[Capability.METAMEMORY.value] = CapabilityResult(
                capability=Capability.METAMEMORY,
                query_count=0,
                metrics=metamemory_metrics,
            )

        competition_metrics = finalize_competition_metrics(query_results)
        if competition_metrics and Capability.INTERFERENCE.value in capability_results:
            existing = capability_results[Capability.INTERFERENCE.value]
            capability_results[Capability.INTERFERENCE.value] = type(existing)(
                capability=existing.capability,
                query_count=existing.query_count,
                metrics={**dict(existing.metrics), **competition_metrics},
            )
        elif competition_metrics:
            interference_count = sum(
                1 for result in query_results if result.capability is Capability.INTERFERENCE
            )
            capability_results[Capability.INTERFERENCE.value] = CapabilityResult(
                capability=Capability.INTERFERENCE,
                query_count=interference_count,
                metrics=competition_metrics,
            )

        transient_metrics = finalize_transient_interference_metrics(query_results)
        if transient_metrics and Capability.TRANSIENT_INTERFERENCE.value in capability_results:
            existing = capability_results[Capability.TRANSIENT_INTERFERENCE.value]
            capability_results[Capability.TRANSIENT_INTERFERENCE.value] = type(existing)(
                capability=existing.capability,
                query_count=existing.query_count,
                metrics={**dict(existing.metrics), **transient_metrics},
            )
        elif transient_metrics:
            transient_count = sum(
                1
                for result in query_results
                if result.capability is Capability.TRANSIENT_INTERFERENCE
            )
            capability_results[Capability.TRANSIENT_INTERFERENCE.value] = CapabilityResult(
                capability=Capability.TRANSIENT_INTERFERENCE,
                query_count=transient_count,
                metrics=transient_metrics,
            )

        inhibition_metrics = finalize_persistent_inhibition_metrics(query_results, queries_by_id)
        trace_metrics = finalize_inhibition_trace_metrics(use_results)
        combined_inhibition = {**inhibition_metrics, **trace_metrics}
        if combined_inhibition and Capability.PERSISTENT_INHIBITION.value in capability_results:
            existing = capability_results[Capability.PERSISTENT_INHIBITION.value]
            capability_results[Capability.PERSISTENT_INHIBITION.value] = type(existing)(
                capability=existing.capability,
                query_count=existing.query_count,
                metrics={**dict(existing.metrics), **combined_inhibition},
            )
        elif combined_inhibition:
            inhibition_count = sum(
                1
                for result in query_results
                if result.capability is Capability.PERSISTENT_INHIBITION
            )
            capability_results[Capability.PERSISTENT_INHIBITION.value] = CapabilityResult(
                capability=Capability.PERSISTENT_INHIBITION,
                query_count=inhibition_count,
                metrics=combined_inhibition,
            )

        source_metrics = finalize_source_assessment_metrics(
            [dict(q.metrics) for q in query_results]
        )
        if source_metrics and Capability.SOURCE_ASSESSMENT.value in capability_results:
            existing_source = capability_results[Capability.SOURCE_ASSESSMENT.value]
            capability_results[Capability.SOURCE_ASSESSMENT.value] = CapabilityResult(
                capability=existing_source.capability,
                query_count=existing_source.query_count,
                metrics={**dict(existing_source.metrics), **source_metrics},
            )

        correction_metrics = finalize_authoritative_correction_metrics(query_results)
        if correction_metrics:
            correction_existing = capability_results.get(Capability.AUTHORITATIVE_CORRECTION.value)
            correction_count = (
                correction_existing.query_count
                if correction_existing is not None
                else sum(
                    1
                    for result in query_results
                    if result.capability is Capability.AUTHORITATIVE_CORRECTION
                )
            )
            capability_results[Capability.AUTHORITATIVE_CORRECTION.value] = CapabilityResult(
                capability=Capability.AUTHORITATIVE_CORRECTION,
                query_count=correction_count,
                metrics=correction_metrics,
            )

        authority_metrics = finalize_source_authority_metrics(query_results)
        if authority_metrics:
            authority_existing = capability_results.get(Capability.SOURCE_AUTHORITY.value)
            query_count = (
                authority_existing.query_count
                if authority_existing is not None
                else sum(
                    1
                    for result in query_results
                    if result.capability is Capability.SOURCE_AUTHORITY
                )
            )
            capability_results[Capability.SOURCE_AUTHORITY.value] = CapabilityResult(
                capability=Capability.SOURCE_AUTHORITY,
                query_count=query_count,
                metrics=authority_metrics,
            )

        backend_version = backend.version
        environment_metadata: dict[str, object] = {}
        if backend.name.startswith("cogkura") and backend_version is not None:
            environment_metadata["cogkura_version"] = backend_version
            if backend.name == "cogkura-interference":
                environment_metadata["apply_interference"] = True
            if backend.name in ("cogkura-inhibition-recording", "cogkura-inhibition"):
                environment_metadata["inhibition_enabled"] = True
            if backend.name == "cogkura-inhibition":
                environment_metadata["apply_inhibition"] = True
            if backend.name in ("cogkura-correction-control", "cogkura-correction"):
                environment_metadata["minimum_supporting_episodes"] = 2
                environment_metadata["allow_authoritative_single_episode"] = True
                environment_metadata["corrections_enabled"] = backend.name == "cogkura-correction"
                environment_metadata["cogkura_revision"] = "1a8bc04"
            if backend.name in ("cogkura-authority-control", "cogkura-authority"):
                environment_metadata["minimum_supporting_episodes"] = 2
                environment_metadata["allow_authoritative_single_episode"] = (
                    backend.name == "cogkura-authority"
                )

        result = BenchmarkResult(
            benchmark_version=__version__,
            dataset_version=dataset.manifest.name,
            backend_name=backend.name,
            backend_version=backend_version,
            started_at=started_at,
            duration_ms=duration_ms,
            capability_results=capability_results,
            query_results=tuple(query_results),
            environment=EnvironmentInfo(
                python_version=sys.version.split()[0],
                platform=platform.platform(),
                git_commit=_git_commit(),
                git_dirty=_git_dirty(),
                backend_configuration=environment_metadata,
            ),
            use_results=tuple(use_results),
        )

        if write_results:
            output_root = results_dir or Path("results")
            timestamp_label = started_at.strftime("%Y%m%dT%H%M%SZ")
            output_dir = output_root / dataset.manifest.name / backend.name
            write_result_json(result, output_dir / f"{timestamp_label}.json")
            write_summary_markdown(result, output_dir / f"{timestamp_label}.summary.md")

        return result


def _git_commit() -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    commit = completed.stdout.strip()
    return commit or None


def _git_dirty() -> bool:
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except OSError:
        return False
    return bool(completed.stdout.strip())
