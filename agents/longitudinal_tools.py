"""Read-only deterministic ADK tool wrappers bound to an authenticated user_id."""

import datetime
from collections.abc import Callable
from typing import Any

from database.repository import ReportRepository
from memory.query_service import LongitudinalQueryService
from services.test_catalog import normalize_test_name


def _parse_optional_date(raw: str | None, field_name: str) -> datetime.date | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        return datetime.date.fromisoformat(str(raw).strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid {field_name} '{raw}'. Expected ISO format YYYY-MM-DD."
        ) from exc


def build_longitudinal_tools(
    repository: ReportRepository,
    query_service: LongitudinalQueryService,
    user_id: str,
    tool_trace: list[dict[str, Any]] | None = None,
) -> list[Callable[..., dict[str, Any]]]:
    """Create read-only ADK function tools strictly bound to `user_id`.

    None of the returned tools accept `user_id` as an argument; tenant isolation
    is enforced by closure binding from the authenticated request context.
    """

    def _record(tool_name: str, args: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        if tool_trace is not None:
            tool_trace.append(
                {
                    "tool_name": tool_name,
                    "arguments": args,
                    "output": result,
                }
            )
        return result

    def search_parameters(query: str) -> dict[str, Any]:
        """Search the SQLite parameter registry by name, ID, category, or alias.

        Returns all matching canonical parameter candidates (including inactive
        historical parameters, clearly marked) and flags ambiguity when more
        than one candidate matches. Never guesses or auto-selects.
        """
        try:
            entries = repository.search_parameters(
                query=query, active_only=False, limit=25
            )
            active_meta = {
                p.parameter_id: p.is_active
                for p in repository.list_parameters(active_only=False)
            }
            candidates = [
                {
                    "parameter_id": e.parameter_id,
                    "canonical_name": e.canonical_name,
                    "category": e.category,
                    "canonical_unit": e.canonical_unit,
                    "is_active": active_meta.get(e.parameter_id, True),
                    "aliases": e.aliases,
                    "supported_units": [u.text for u in e.unit_aliases],
                }
                for e in entries
            ]
            norm_query = normalize_test_name(query)
            exact_canonical = [
                c
                for c in candidates
                if norm_query and normalize_test_name(c["canonical_name"]) == norm_query
            ]
            exact_match_id = (
                exact_canonical[0]["parameter_id"] if len(exact_canonical) == 1 else None
            )
            is_ambiguous = len(candidates) > 1 and exact_match_id is None
            payload = {
                "query": query,
                "candidate_count": len(candidates),
                "ambiguous": is_ambiguous,
                "exact_match_parameter_id": exact_match_id,
                "candidates": candidates,
                "limitations": (
                    ["No matching parameter found in parameter_registry."]
                    if not candidates
                    else (
                        ["Multiple matching parameters found; clarify with the user if intent is ambiguous."]
                        if is_ambiguous
                        else []
                    )
                ),
            }
            return _record("search_parameters", {"query": query}, payload)
        except Exception:
            return _record(
                "search_parameters",
                {"query": query},
                {"query": query, "candidate_count": 0, "candidates": [], "limitations": ["Parameter search failed."]},
            )

    def get_parameter_history(
        parameter_id: str,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Retrieve chronological verified observations for one canonical parameter_id."""
        args = {
            "parameter_id": parameter_id,
            "start_date": start_date,
            "end_date": end_date,
            "limit": limit,
        }
        try:
            s_date = _parse_optional_date(start_date, "start_date")
            e_date = _parse_optional_date(end_date, "end_date")
            res = query_service.get_parameter_history(
                user_id=user_id,
                parameter_id=parameter_id,
                start_date=s_date,
                end_date=e_date,
                include_excluded=False,
                verified_only=True,
                limit=limit,
            )
            return _record("get_parameter_history", args, res.model_dump(mode="json"))
        except ValueError as exc:
            return _record(
                "get_parameter_history",
                args,
                {"parameter_id": parameter_id, "history_available": False, "observations": [], "limitations": [str(exc)]},
            )
        except Exception:
            return _record(
                "get_parameter_history",
                args,
                {"parameter_id": parameter_id, "history_available": False, "observations": [], "limitations": ["Unable to retrieve parameter history."]},
            )

    def get_latest_observations(
        parameter_ids: list[str],
        as_of_date: str | None = None,
    ) -> dict[str, Any]:
        """Return the latest verified observation at or before as_of_date for each parameter_id."""
        args = {"parameter_ids": parameter_ids, "as_of_date": as_of_date}
        try:
            cutoff = _parse_optional_date(as_of_date, "as_of_date")
            res = query_service.get_latest_observations(
                user_id=user_id,
                parameter_ids=parameter_ids,
                as_of_date=cutoff,
            )
            return _record("get_latest_observations", args, res.model_dump(mode="json"))
        except ValueError as exc:
            return _record(
                "get_latest_observations",
                args,
                {"items": [], "limitations": [str(exc)]},
            )
        except Exception:
            return _record(
                "get_latest_observations",
                args,
                {"items": [], "limitations": ["Unable to retrieve latest observations."]},
            )

    def compare_parameter_observations(
        parameter_id: str,
        current_report_id: int | None = None,
        previous_report_id: int | None = None,
    ) -> dict[str, Any]:
        """Compare two verified observations of one parameter (defaults to the two latest)."""
        args = {
            "parameter_id": parameter_id,
            "current_report_id": current_report_id,
            "previous_report_id": previous_report_id,
        }
        try:
            res = query_service.compare_parameter_observations(
                user_id=user_id,
                parameter_id=parameter_id,
                current_report_id=current_report_id,
                previous_report_id=previous_report_id,
            )
            return _record("compare_parameter_observations", args, res.model_dump(mode="json"))
        except ValueError as exc:
            return _record(
                "compare_parameter_observations",
                args,
                {"parameter_id": parameter_id, "comparison_available": False, "limitations": [str(exc)]},
            )
        except Exception:
            return _record(
                "compare_parameter_observations",
                args,
                {"parameter_id": parameter_id, "comparison_available": False, "limitations": ["Unable to compare observations."]},
            )

    def get_user_snapshot(
        parameter_ids: list[str] | None = None,
        as_of_date: str | None = None,
    ) -> dict[str, Any]:
        """Return latest observations and prior numerical differences across tracked parameters."""
        args = {"parameter_ids": parameter_ids, "as_of_date": as_of_date}
        try:
            cutoff = _parse_optional_date(as_of_date, "as_of_date")
            res = query_service.get_user_snapshot(
                user_id=user_id,
                parameter_ids=parameter_ids,
                as_of_date=cutoff,
            )
            return _record("get_user_snapshot", args, res.model_dump(mode="json"))
        except ValueError as exc:
            return _record("get_user_snapshot", args, {"items": [], "limitations": [str(exc)]})
        except Exception:
            return _record("get_user_snapshot", args, {"items": [], "limitations": ["Unable to retrieve user snapshot."]})

    def get_parameter_profile(parameter_id: str) -> dict[str, Any]:
        """Return stored longitudinal summary statistics (times_seen, streak, baseline, watch_state)."""
        args = {"parameter_id": parameter_id}
        try:
            res = query_service.get_parameter_profile(
                user_id=user_id, parameter_id=parameter_id
            )
            return _record("get_parameter_profile", args, res.model_dump(mode="json"))
        except Exception:
            return _record(
                "get_parameter_profile",
                args,
                {"parameter_id": parameter_id, "profile_available": False, "limitations": ["Unable to retrieve parameter profile."]},
            )

    def get_parameter_transitions(
        parameter_id: str,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Return chronological status transitions from change_log for one parameter_id."""
        args = {
            "parameter_id": parameter_id,
            "start_date": start_date,
            "end_date": end_date,
            "limit": limit,
        }
        try:
            s_date = _parse_optional_date(start_date, "start_date")
            e_date = _parse_optional_date(end_date, "end_date")
            res = query_service.get_parameter_transitions(
                user_id=user_id,
                parameter_id=parameter_id,
                start_date=s_date,
                end_date=e_date,
                limit=limit,
            )
            return _record("get_parameter_transitions", args, res.model_dump(mode="json"))
        except ValueError as exc:
            return _record(
                "get_parameter_transitions",
                args,
                {"parameter_id": parameter_id, "transitions_available": False, "transitions": [], "limitations": [str(exc)]},
            )
        except Exception:
            return _record(
                "get_parameter_transitions",
                args,
                {"parameter_id": parameter_id, "transitions_available": False, "transitions": [], "limitations": ["Unable to retrieve parameter transitions."]},
            )

    def get_latest_abnormal_parameters(as_of_date: str | None = None) -> dict[str, Any]:
        """Return all parameters whose latest verified observation is HIGH or LOW."""
        args = {"as_of_date": as_of_date}
        try:
            cutoff = _parse_optional_date(as_of_date, "as_of_date")
            res = query_service.get_latest_abnormal_parameters(
                user_id=user_id, as_of_date=cutoff
            )
            return _record("get_latest_abnormal_parameters", args, res.model_dump(mode="json"))
        except ValueError as exc:
            return _record(
                "get_latest_abnormal_parameters",
                args,
                {"abnormal_count": 0, "items": [], "limitations": [str(exc)]},
            )
        except Exception:
            return _record(
                "get_latest_abnormal_parameters",
                args,
                {"abnormal_count": 0, "items": [], "limitations": ["Unable to retrieve abnormal parameters."]},
            )

    return [
        search_parameters,
        get_parameter_history,
        get_latest_observations,
        compare_parameter_observations,
        get_user_snapshot,
        get_parameter_profile,
        get_parameter_transitions,
        get_latest_abnormal_parameters,
    ]
