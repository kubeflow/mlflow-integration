"""Resource-name parsing and lookup helpers for authorization fallback."""

from __future__ import annotations

import importlib
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, TypeVar, cast

from mlflow.exceptions import MlflowException
from mlflow.utils import workspace_context
from mlflow.utils.uri import _decode, is_file_uri

from mlflow_kubernetes_plugins.auth.request_context import AuthorizationRequest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from mlflow_kubernetes_plugins.auth.rules import AuthorizationRule

RESOURCE_NAME_PARSER_EXPERIMENT_NAME = "experiment_name"
RESOURCE_NAME_PARSER_EXPERIMENT_ID_TO_NAME = "experiment_id_to_name"
RESOURCE_NAME_PARSER_EXPERIMENT_IDS_TO_NAMES = "experiment_ids_to_names"
RESOURCE_NAME_PARSER_NEW_EXPERIMENT_NAME = "new_experiment_name"
RESOURCE_NAME_PARSER_RUN_ID_TO_EXPERIMENT_NAME = "run_id_to_experiment_name"
RESOURCE_NAME_PARSER_MODEL_ID_TO_EXPERIMENT_NAME = "model_id_to_experiment_name"
RESOURCE_NAME_PARSER_DATASET_ID_TO_NAME = "dataset_id_to_name"
RESOURCE_NAME_PARSER_REGISTERED_MODEL_NAME = "registered_model_name"
RESOURCE_NAME_PARSER_NEW_REGISTERED_MODEL_NAME = "new_registered_model_name"
RESOURCE_NAME_PARSER_WEBHOOK_ID_TO_REGISTERED_MODEL_NAME = "webhook_id_to_registered_model_name"
RESOURCE_NAME_PARSER_JOB_ID_TO_EXPERIMENT_NAME = "job_id_to_experiment_name"
RESOURCE_NAME_PARSER_ISSUE_ID_TO_EXPERIMENT_NAME = "issue_id_to_experiment_name"
RESOURCE_NAME_PARSER_TRACE_REQUEST_ID_TO_EXPERIMENT_NAME = "trace_request_id_to_experiment_name"
RESOURCE_NAME_PARSER_TRACE_ID_TO_EXPERIMENT_NAME = "trace_id_to_experiment_name"
RESOURCE_NAME_PARSER_OPTIONAL_TRACE_IDS_TO_EXPERIMENT_NAMES = (
    "optional_trace_ids_to_experiment_names"
)
RESOURCE_NAME_PARSER_TRACE_V3_EXPERIMENT_ID_TO_NAME = "trace_v3_experiment_id_to_name"
RESOURCE_NAME_PARSER_ARTIFACT_EXPERIMENT_ID_TO_NAME = "artifact_experiment_id_to_name"
RESOURCE_NAME_PARSER_OTEL_EXPERIMENT_ID_HEADER_TO_NAME = "otel_experiment_id_header_to_name"
RESOURCE_NAME_PARSER_MCP_SERVER_NAME = "mcp_server_name"
RESOURCE_NAME_PARSER_SKILL_NAME = "skill_name"
RESOURCE_NAME_PARSER_SKILL_ARTIFACT_NAME = "skill_artifact_name"
RESOURCE_NAME_PARSER_GATEWAY_SECRET_ID_TO_NAME = "gateway_secret_id_to_name"
RESOURCE_NAME_PARSER_OPTIONAL_GATEWAY_SECRET_ID_TO_NAME = "optional_gateway_secret_id_to_name"
RESOURCE_NAME_PARSER_GATEWAY_ENDPOINT_ID_TO_NAME = "gateway_endpoint_id_to_name"
RESOURCE_NAME_PARSER_GATEWAY_ENDPOINT_SELECTOR_TO_NAME = "gateway_endpoint_selector_to_name"
RESOURCE_NAME_PARSER_GATEWAY_PROXY_ENDPOINT_NAME = "gateway_proxy_endpoint_name"
RESOURCE_NAME_PARSER_OPTIONAL_GATEWAY_ENDPOINT_NAME = "optional_gateway_endpoint_name"
RESOURCE_NAME_PARSER_OPTIONAL_ACTION_ENDPOINT_ID_TO_NAME = "optional_action_endpoint_id_to_name"
RESOURCE_NAME_PARSER_GATEWAY_MODEL_DEFINITION_ID_TO_NAME = "gateway_model_definition_id_to_name"
RESOURCE_NAME_PARSER_GRAPHQL_EXPERIMENT_ID_TO_NAME = "graphql_experiment_id_to_name"
RESOURCE_NAME_PARSER_GRAPHQL_RUN_ID_TO_EXPERIMENT_NAME = "graphql_run_id_to_experiment_name"
RESOURCE_NAME_PARSER_GRAPHQL_RUN_IDS_TO_EXPERIMENT_NAMES = "graphql_run_ids_to_experiment_names"

# Artifact paths are ``<experiment_id>/...`` or, with workspaces enabled,
# ``workspaces/<workspace>/<experiment_id>/...``.
_EXPERIMENT_ID_PATTERN = re.compile(r"^(?:(?i:workspaces)/([^/]+)/)?(\d+)/")
_GATEWAY_PROXY_ENDPOINT_PATTERN = re.compile(r"^gateway/([^/]+)/invocations$")
_EXPERIMENT_NAME_CACHE_TTL_SECONDS = 60.0
_LOOKUP_CACHE_MAX_ENTRIES = 4096


class ResourceNameResolutionError(RuntimeError):
    """Raised when a resource name cannot be resolved safely."""


class ResourceReferenceNotPresentError(ResourceNameResolutionError):
    """Raised when an optional resource reference is absent from the request."""


@dataclass(frozen=True)
class _OptionalRequestParamResult:
    value: str | None
    is_present: bool
    is_explicitly_empty: bool


_LookupKey = TypeVar("_LookupKey")


class _NameLookupCache(Generic[_LookupKey]):
    def __init__(self, ttl_seconds: float, max_entries: int) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._entries: OrderedDict[_LookupKey, tuple[str, float]] = OrderedDict()
        self._lock = threading.RLock()

    def _reap_expired(self, now: float) -> None:
        expired_keys = [
            cache_key for cache_key, (_, expires_at) in self._entries.items() if expires_at <= now
        ]
        for cache_key in expired_keys:
            self._entries.pop(cache_key, None)

    def get(self, cache_key: _LookupKey) -> str | None:
        with self._lock:
            entry = self._entries.get(cache_key)
            if entry is None:
                return None
            name, expires_at = entry
            now = time.time()
            if expires_at > now:
                self._entries.move_to_end(cache_key)
                return name
            self._entries.pop(cache_key, None)
        return None

    def set(self, cache_key: _LookupKey, name: str) -> None:
        with self._lock:
            now = time.time()
            self._reap_expired(now)
            self._entries.pop(cache_key, None)
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
            self._entries[cache_key] = (name, now + self._ttl_seconds)

    def invalidate(self, cache_key: _LookupKey) -> None:
        with self._lock:
            self._entries.pop(cache_key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass(frozen=True)
class _ExperimentNameLookupKey:
    workspace: str | None
    name: str


class _ExperimentIdLookupCache(_NameLookupCache[_ExperimentNameLookupKey]):
    def __init__(self, ttl_seconds: float, max_entries: int) -> None:
        super().__init__(ttl_seconds, max_entries)
        self._generation = 0

    def resolve(
        self, key: _ExperimentNameLookupKey, lookup: Callable[[], str | None]
    ) -> str | None:
        with self._lock:
            if cached_id := self.get(key):
                return cached_id
            generation = self._generation

        # Do not hold the cache lock while querying storage.
        experiment_id = lookup()
        with self._lock:
            # A concurrent rename/delete must not leave a stale mapping cached.
            if experiment_id is not None and generation == self._generation:
                self.set(key, experiment_id)
        return experiment_id

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            super().clear()


_experiment_name_cache = _NameLookupCache[str](
    _EXPERIMENT_NAME_CACHE_TTL_SECONDS,
    max_entries=_LOOKUP_CACHE_MAX_ENTRIES,
)
_run_experiment_name_cache = _NameLookupCache[str](
    _EXPERIMENT_NAME_CACHE_TTL_SECONDS,
    max_entries=_LOOKUP_CACHE_MAX_ENTRIES,
)
_experiment_id_cache = _ExperimentIdLookupCache(
    _EXPERIMENT_NAME_CACHE_TTL_SECONDS,
    max_entries=_LOOKUP_CACHE_MAX_ENTRIES,
)


def _normalize_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _get_nested_mapping(
    mapping: dict[str, object],
    *candidate_keys: str,
    context: str,
) -> dict[str, object]:
    """Return a nested mapping from any supported field spelling.

    MLflow request and response payloads are not fully consistent across REST and GraphQL surfaces,
    so the auth helpers intentionally accept either snake_case or camelCase field names here.
    """
    for key in candidate_keys:
        value = mapping.get(key)
        if isinstance(value, dict):
            return value
    raise ResourceNameResolutionError(f"{context} is required for authorization.")


def _get_single_value(mapping: dict[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if isinstance(value, list):
        normalized_values = _normalize_values(value)
        if not normalized_values:
            return None
        first_value = normalized_values[0]
        return first_value if all(item == first_value for item in normalized_values[1:]) else None
    return _normalize_string(value)


def _get_request_param(request_context: AuthorizationRequest, param: str) -> str:
    value = _get_optional_request_param(request_context, param)
    if value is None:
        raise ResourceNameResolutionError(
            f"Missing required parameter '{param}' for authorization."
        )
    return value


def _normalize_values(value: object) -> list[str]:
    raw_values = value if isinstance(value, list) else ([] if value is None else [value])
    normalized_values: list[str] = []
    for item in raw_values:
        normalized_item = _normalize_string(item)
        if normalized_item is not None:
            normalized_values.append(normalized_item)
    return normalized_values


def _get_request_param_values(request_context: AuthorizationRequest, param: str) -> list[str]:
    method = (request_context.method or "").upper()
    has_json_body = isinstance(request_context.json_body, dict)
    body = request_context.json_body if has_json_body else {}

    if method == "GET":
        values = _normalize_values(request_context.query_params.get(param))
    elif method in {"POST", "PATCH", "PUT"}:
        values = _normalize_values(body.get(param))
    elif method == "DELETE":
        if has_json_body:
            values = _normalize_values(body.get(param))
        else:
            values = _normalize_values(request_context.query_params.get(param))
    else:
        raise ResourceNameResolutionError(
            f"Unsupported HTTP method '{request_context.method}' for authorization parsing."
        )

    values.extend(_normalize_values(request_context.path_params.get(param)))

    if not values and param == "run_id":
        return _get_request_param_values(request_context, "run_uuid")
    return values


def _is_explicit_empty_request_param_value(raw_value: object) -> bool:
    if isinstance(raw_value, str):
        return raw_value == ""
    return (
        isinstance(raw_value, list)
        and bool(raw_value)
        and all(isinstance(item, str) and item == "" for item in raw_value)
    )


def _get_optional_request_param_result(
    request_context: AuthorizationRequest, param: str
) -> _OptionalRequestParamResult:
    method = (request_context.method or "").upper()
    has_json_body = isinstance(request_context.json_body, dict)
    body = request_context.json_body if has_json_body else {}

    if method == "GET":
        value = _get_single_value(request_context.query_params, param)
    elif method in {"POST", "PATCH", "PUT"}:
        value = _get_single_value(body, param)
    elif method == "DELETE":
        if has_json_body:
            value = _get_single_value(body, param)
        else:
            value = _get_single_value(request_context.query_params, param)
    else:
        raise ResourceNameResolutionError(
            f"Unsupported HTTP method '{request_context.method}' for authorization parsing."
        )

    if value is None:
        value = _get_single_value(request_context.path_params, param)

    if value is None and param == "run_id":
        run_uuid_result = _get_optional_request_param_result(request_context, "run_uuid")
        if run_uuid_result.value is not None:
            return _OptionalRequestParamResult(
                value=run_uuid_result.value,
                is_present=run_uuid_result.is_present,
                is_explicitly_empty=run_uuid_result.is_explicitly_empty,
            )

    is_present = False
    is_explicitly_empty = False
    for mapping in (
        request_context.path_params,
        request_context.query_params,
        body if has_json_body else None,
    ):
        if not isinstance(mapping, dict) or param not in mapping:
            continue
        is_present = True
        is_explicitly_empty = is_explicitly_empty or _is_explicit_empty_request_param_value(
            mapping.get(param)
        )

    return _OptionalRequestParamResult(
        value=value,
        is_present=is_present,
        is_explicitly_empty=is_explicitly_empty,
    )


def _get_optional_request_param(request_context: AuthorizationRequest, param: str) -> str | None:
    return _get_optional_request_param_result(request_context, param).value


def _get_header(request_context: AuthorizationRequest, header_name: str) -> str | None:
    return _normalize_string(request_context.headers.get(header_name.lower()))


def _get_tracking_store():
    from mlflow.server.handlers import _get_tracking_store

    return _get_tracking_store()


def _get_model_registry_store():
    from mlflow.server.handlers import _get_model_registry_store

    return _get_model_registry_store()


def _resolve_experiment_name_from_experiment_id(experiment_id: str) -> str:
    if cached_name := _experiment_name_cache.get(experiment_id):
        return cached_name

    try:
        experiment = _get_tracking_store().get_experiment(experiment_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(
            f"Could not resolve experiment for experiment_id '{experiment_id}'."
        ) from exc
    experiment_name = _normalize_string(getattr(experiment, "name", None))
    if experiment_name is None:
        raise ResourceNameResolutionError(
            f"Could not resolve experiment name for experiment_id '{experiment_id}'."
        )
    _experiment_name_cache.set(experiment_id, experiment_name)
    return experiment_name


def _lookup_experiment_id_by_name(store, name: str) -> str | None:
    try:
        experiment = store.get_experiment_by_name(name)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve experiment named '{name}'.") from exc
    if experiment is None:
        return None
    if getattr(experiment, "name", None) != name:
        raise ResourceNameResolutionError("Experiment name lookup returned a different name.")
    experiment_id = _normalize_string(getattr(experiment, "experiment_id", None))
    if experiment_id is None:
        raise ResourceNameResolutionError("Experiment name lookup returned no ID.")
    return experiment_id


def resolve_experiment_ids_from_names(names: tuple[str, ...]) -> tuple[str, ...]:
    """Resolve already-authorized names with a bounded, workspace-scoped cache."""
    store = _get_tracking_store()
    workspace = workspace_context.get_request_workspace()
    experiment_ids: list[str] = []
    for name in dict.fromkeys(names):
        experiment_id = _experiment_id_cache.resolve(
            _ExperimentNameLookupKey(workspace, name),
            lambda: _lookup_experiment_id_by_name(store, name),
        )
        if experiment_id is not None:
            experiment_ids.append(experiment_id)
    return tuple(dict.fromkeys(experiment_ids))


def _resolve_experiment_name_from_run_id(run_id: str) -> str:
    if cached_experiment_id := _run_experiment_name_cache.get(run_id):
        return _resolve_experiment_name_from_experiment_id(cached_experiment_id)
    try:
        run = _get_tracking_store().get_run(run_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve run_id '{run_id}'.") from exc
    experiment_id = _normalize_string(getattr(getattr(run, "info", None), "experiment_id", None))
    if experiment_id is None:
        raise ResourceNameResolutionError(f"Could not resolve experiment_id for run_id '{run_id}'.")
    _run_experiment_name_cache.set(run_id, experiment_id)
    return _resolve_experiment_name_from_experiment_id(experiment_id)


def _resolve_dataset_name_from_dataset_id(dataset_id: str) -> str:
    try:
        dataset = _get_tracking_store().get_dataset(dataset_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve dataset_id '{dataset_id}'.") from exc
    dataset_name = _normalize_string(getattr(dataset, "name", None))
    if dataset_name is None:
        raise ResourceNameResolutionError(
            f"Could not resolve dataset name for dataset_id '{dataset_id}'."
        )
    return dataset_name


def _resolve_experiment_name_from_model_id(model_id: str) -> str:
    try:
        model = _get_tracking_store().get_logged_model(model_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve model_id '{model_id}'.") from exc
    experiment_id = _normalize_string(getattr(model, "experiment_id", None))
    if experiment_id is None:
        raise ResourceNameResolutionError(
            f"Could not resolve experiment_id for model_id '{model_id}'."
        )
    return _resolve_experiment_name_from_experiment_id(experiment_id)


def _resolve_experiment_name_from_job_id(job_id: str) -> str:
    from mlflow.server.jobs import get_job

    try:
        job = get_job(job_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve job_id '{job_id}'.") from exc
    try:
        params = json.loads(getattr(job, "params", "") or "{}")
    except json.JSONDecodeError as exc:
        raise ResourceNameResolutionError(
            f"Could not decode job params for job_id '{job_id}'."
        ) from exc

    experiment_id = _normalize_string(params.get("experiment_id"))
    if experiment_id is None:
        raise ResourceNameResolutionError(f"Could not resolve experiment_id for job_id '{job_id}'.")
    return _resolve_experiment_name_from_experiment_id(experiment_id)


def _resolve_experiment_name_from_issue_id(issue_id: str) -> str:
    store = _get_tracking_store()
    getter = getattr(store, "get_issue", None)
    if getter is None:
        raise ResourceNameResolutionError("Issue lookup is unavailable in this MLflow version.")
    try:
        issue = getter(issue_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve issue_id '{issue_id}'.") from exc
    experiment_id = _normalize_string(getattr(issue, "experiment_id", None))
    if experiment_id is None:
        raise ResourceNameResolutionError(
            f"Could not resolve experiment_id for issue_id '{issue_id}'."
        )
    return _resolve_experiment_name_from_experiment_id(experiment_id)


def _resolve_experiment_name_from_trace_id(trace_id: str) -> str:
    try:
        trace = _get_tracking_store().get_trace_info(trace_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve trace_id '{trace_id}'.") from exc
    experiment_id = _normalize_string(getattr(trace, "experiment_id", None))
    if experiment_id is None:
        raise ResourceNameResolutionError(
            f"Could not resolve experiment_id for trace_id '{trace_id}'."
        )
    return _resolve_experiment_name_from_experiment_id(experiment_id)


def _resolve_registered_model_name_from_webhook_id(webhook_id: str) -> str:
    store = _get_model_registry_store()
    getter = getattr(store, "get_webhook", None)
    if getter is None:
        raise ResourceNameResolutionError("Webhook lookup is unavailable in this MLflow version.")
    try:
        webhook = getter(webhook_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve webhook_id '{webhook_id}'.") from exc
    registered_model_name = _normalize_string(getattr(webhook, "name", None))
    if registered_model_name is None:
        raise ResourceNameResolutionError(
            f"Could not resolve registered model name for webhook_id '{webhook_id}'."
        )
    return registered_model_name


def _resolve_gateway_secret_name_from_secret_id(secret_id: str) -> str:
    store = _get_tracking_store()
    getter = getattr(store, "get_secret_info", None) or getattr(
        store, "get_gateway_secret_info", None
    )
    if getter is None:
        raise ResourceNameResolutionError(
            "Gateway secret lookup is unavailable in this MLflow version."
        )
    try:
        secret = getter(secret_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(f"Could not resolve secret_id '{secret_id}'.") from exc
    secret_name = _normalize_string(getattr(secret, "secret_name", None))
    if secret_name is None:
        raise ResourceNameResolutionError(
            f"Could not resolve gateway secret name for secret_id '{secret_id}'."
        )
    return secret_name


def _resolve_gateway_endpoint_name_from_endpoint_id(endpoint_id: str) -> str:
    try:
        endpoint = _get_tracking_store().get_gateway_endpoint(endpoint_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(
            f"Could not resolve endpoint_id '{endpoint_id}'."
        ) from exc
    endpoint_name = _normalize_string(getattr(endpoint, "name", None))
    if endpoint_name is None:
        raise ResourceNameResolutionError(
            f"Could not resolve gateway endpoint name for endpoint_id '{endpoint_id}'."
        )
    return endpoint_name


def _resolve_gateway_model_definition_name_from_id(model_definition_id: str) -> str:
    try:
        model_definition = _get_tracking_store().get_gateway_model_definition(model_definition_id)
    except MlflowException as exc:
        raise ResourceNameResolutionError(
            f"Could not resolve model_definition_id '{model_definition_id}'."
        ) from exc
    model_definition_name = _normalize_string(getattr(model_definition, "name", None))
    if model_definition_name is None:
        raise ResourceNameResolutionError(
            "Could not resolve gateway model definition name for "
            f"model_definition_id '{model_definition_id}'."
        )
    return model_definition_name


def _get_experiment_id_from_artifact_request(request_context: AuthorizationRequest) -> str | None:
    artifact_path = _get_single_value(
        request_context.path_params, "artifact_path"
    ) or _get_single_value(request_context.query_params, "path")
    if artifact_path is None:
        return None
    # Normalize like MLflow's handler: decode as validate_path_is_safe does, drop "."
    # segments and strip leading slashes; it also serves an id with nothing after it.
    try:
        artifact_path = _decode(artifact_path)
    except ValueError as exc:
        raise ResourceNameResolutionError("Invalid artifact path.") from exc
    parts = [part for part in artifact_path.split("/") if part != "."]
    if ".." in parts:
        return None
    match = _EXPERIMENT_ID_PATTERN.match("/".join(parts).lstrip("/") + "/")
    if match is None:
        return None
    path_workspace, experiment_id = match.groups()
    # A path for another workspace must not be authorized with this workspace's grant.
    if path_workspace is not None and path_workspace != request_context.workspace:
        raise ResourceNameResolutionError("Artifact path targets a different workspace.")
    return experiment_id


def _parse_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (_get_request_param(request_context, "experiment_name"),)


def _parse_experiment_id_to_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    """Resolve ``experiment_id`` to an experiment name for targeted auth checks.

    This parser distinguishes three cases:

    1. The request does not mention ``experiment_id`` at all.
       Raise ``ResourceReferenceNotPresentError`` so hybrid rules like
       ``ListScorers`` can fall back to their collection-response path.

    2. The request mentions ``experiment_id`` but the value is explicitly empty.
       Treat that the same as "no usable experiment_id reference was provided"
       because MLflow 3.13 handles an empty scorer ``experiment_id`` as the
       cross-experiment listing path.

    3. The request mentions ``experiment_id`` but it is still unusable as a
       single identifier (for example conflicting multi-valued query params, or
       a DELETE request where only the ignored query-string form is present).
       Raise ``ResourceNameResolutionError`` so callers keep the older
       fail-closed behavior for malformed targeted requests.
    """
    experiment_id_result = _get_optional_request_param_result(request_context, "experiment_id")
    experiment_id = experiment_id_result.value
    if experiment_id is None:
        if experiment_id_result.is_explicitly_empty:
            raise ResourceReferenceNotPresentError(
                "Request did not provide a usable experiment_id reference."
            )
        if experiment_id_result.is_present:
            raise ResourceNameResolutionError(
                "Missing required parameter 'experiment_id' for authorization."
            )
        raise ResourceReferenceNotPresentError(
            "Request did not provide a usable experiment_id reference."
        )
    return (_resolve_experiment_name_from_experiment_id(experiment_id),)


def _parse_experiment_ids_to_names(request_context: AuthorizationRequest) -> tuple[str, ...]:
    experiment_ids = _get_request_param_values(request_context, "experiment_ids")
    if not experiment_ids:
        raise ResourceNameResolutionError(
            "Missing required parameter 'experiment_ids' for authorization."
        )
    return tuple(
        _resolve_experiment_name_from_experiment_id(experiment_id)
        for experiment_id in dict.fromkeys(experiment_ids)
    )


def _parse_new_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (_get_request_param(request_context, "new_name"),)


def _parse_run_id_to_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    run_id = _get_optional_request_param(request_context, "run_id")
    if run_id is None and request_context.path == "/ajax-api/2.0/mlflow/upload-artifact":
        run_id = _get_single_value(request_context.query_params, "run_id") or _get_single_value(
            request_context.query_params, "run_uuid"
        )
    if run_id is None:
        raise ResourceNameResolutionError("Missing required parameter 'run_id' for authorization.")
    return (_resolve_experiment_name_from_run_id(run_id),)


def _parse_dataset_id_to_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (
        _resolve_dataset_name_from_dataset_id(_get_request_param(request_context, "dataset_id")),
    )


def _parse_model_id_to_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (
        _resolve_experiment_name_from_model_id(_get_request_param(request_context, "model_id")),
    )


def _parse_registered_model_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (_get_request_param(request_context, "name"),)


def _parse_new_registered_model_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (_get_request_param(request_context, "new_name"),)


def _parse_webhook_id_to_registered_model_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    return (
        _resolve_registered_model_name_from_webhook_id(
            _get_request_param(request_context, "webhook_id")
        ),
    )


def _parse_job_id_to_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (_resolve_experiment_name_from_job_id(_get_request_param(request_context, "job_id")),)


def _parse_issue_id_to_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (
        _resolve_experiment_name_from_issue_id(_get_request_param(request_context, "issue_id")),
    )


def _parse_trace_request_id_to_experiment_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    return (
        _resolve_experiment_name_from_trace_id(_get_request_param(request_context, "request_id")),
    )


def _parse_trace_id_to_experiment_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (
        _resolve_experiment_name_from_trace_id(_get_request_param(request_context, "trace_id")),
    )


def _parse_optional_trace_ids_to_experiment_names(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    trace_ids = _get_request_param_values(request_context, "trace_ids")
    if not trace_ids:
        raise ResourceReferenceNotPresentError(
            "Issue invocation request did not reference any trace IDs."
        )
    return tuple(
        _resolve_experiment_name_from_trace_id(trace_id) for trace_id in dict.fromkeys(trace_ids)
    )


def _parse_trace_v3_experiment_id_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    if not isinstance(request_context.json_body, dict):
        raise ResourceNameResolutionError(
            "StartTraceV3 request body is required for authorization."
        )

    trace = _get_nested_mapping(
        request_context.json_body,
        "trace",
        context="StartTraceV3 trace payload",
    )
    trace_info = _get_nested_mapping(
        trace,
        "trace_info",
        "traceInfo",
        context="StartTraceV3 trace_info payload",
    )
    trace_location = _get_nested_mapping(
        trace_info,
        "trace_location",
        "traceLocation",
        context="StartTraceV3 trace location payload",
    )
    mlflow_experiment = _get_nested_mapping(
        trace_location,
        "mlflow_experiment",
        "mlflowExperiment",
        context="StartTraceV3 MLflow experiment location",
    )
    experiment_id = _normalize_string(
        mlflow_experiment.get("experiment_id") or mlflow_experiment.get("experimentId")
    )
    if experiment_id is None:
        raise ResourceNameResolutionError(
            "StartTraceV3 request did not include an MLflow experiment ID."
        )
    return (_resolve_experiment_name_from_experiment_id(experiment_id),)


def _parse_artifact_experiment_id_to_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    experiment_id = _get_experiment_id_from_artifact_request(request_context)
    if experiment_id is None:
        raise ResourceNameResolutionError(
            "Artifact request did not contain an experiment-id-prefixed artifact path."
        )
    return (_resolve_experiment_name_from_experiment_id(experiment_id),)


def _parse_otel_experiment_id_header_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    experiment_id = _get_header(request_context, "x-mlflow-experiment-id")
    if experiment_id is None:
        raise ResourceNameResolutionError("Missing X-MLflow-Experiment-Id header.")
    return (_resolve_experiment_name_from_experiment_id(experiment_id),)


def _parse_mcp_server_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    path_name = _get_single_value(request_context.path_params, "name")
    if path_name is not None:
        return (path_name,)
    return (_get_request_param(request_context, "name"),)


def _skill_resource_name(name: object, organization: object = "") -> str:
    if not isinstance(name, str) or not name or "/" in name or name.startswith("@"):
        raise ResourceNameResolutionError("Invalid skill name.")
    if not isinstance(organization, str) or "/" in organization or organization.startswith("@"):
        raise ResourceNameResolutionError("Invalid skill organization.")
    return f"@{organization}/{name}" if organization else name


def _parse_skill_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    # Path identity is authoritative, including the absence of an organization.
    return (
        _skill_resource_name(
            _get_single_value(request_context.path_params, "name"),
            request_context.path_params.get("organization", ""),
        ),
    )


def _get_skill_artifact_path(request_context: AuthorizationRequest) -> str | None:
    """Read MLflow's effective artifact path and validate any workspace prefix."""
    if "artifact_path" in request_context.path_params:
        artifact_path = request_context.path_params["artifact_path"]
    elif request_context.method == "GET" and request_context.query_params:
        # MLflow ignores the whole GET body whenever any query parameters exist.
        artifact_path = request_context.query_params.get("path")
    else:
        body = request_context.json_body
        # MLflow also accepts legacy clients that JSON-encode the body twice.
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except json.JSONDecodeError as exc:
                raise ResourceNameResolutionError("Invalid artifact path.") from exc
        artifact_path = (
            cast(dict[str, object], body).get("path") if isinstance(body, dict) else None
        )
    if artifact_path is None:
        return None
    if not isinstance(artifact_path, str):
        raise ResourceNameResolutionError("Invalid artifact path.")
    try:
        artifact_path = _decode(artifact_path)
        file_uri = is_file_uri(artifact_path)
    except ValueError as exc:
        raise ResourceNameResolutionError("Invalid artifact path.") from exc
    # MLflow converts file URIs to local paths, including an empty artifact root.
    if file_uri:
        raise ResourceNameResolutionError("File URIs are not allowed in artifact paths.")
    segments = artifact_path.lstrip("/").split("/", 2)
    if segments[0] == "workspaces" and len(segments) >= 2:
        if not segments[1] or segments[1] != request_context.workspace:
            raise ResourceNameResolutionError("Artifact path targets a different workspace.")
        return segments[2] if len(segments) == 3 else ""
    return artifact_path


def _parse_skill_artifact_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    artifact_path = _get_skill_artifact_path(request_context)
    if artifact_path is None:
        raise ResourceNameResolutionError("Invalid skill artifact path.")
    artifact_paths = importlib.import_module("mlflow.store.tracking.skill_registry.artifact_paths")
    identity = artifact_paths.parse_skill_upload_path(artifact_path)
    if identity is None:
        raise ResourceNameResolutionError("Invalid skill artifact path.")
    return (_skill_resource_name(identity.name, identity.organization),)


def _parse_gateway_secret_id_to_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (
        _resolve_gateway_secret_name_from_secret_id(
            _get_request_param(request_context, "secret_id")
        ),
    )


def _parse_optional_gateway_secret_id_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    secret_id = _get_optional_request_param(request_context, "secret_id")
    if secret_id is None:
        raise ResourceReferenceNotPresentError(
            "Issue invocation request did not reference a gateway secret."
        )
    return (_resolve_gateway_secret_name_from_secret_id(secret_id),)


def _parse_gateway_endpoint_id_to_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    return (
        _resolve_gateway_endpoint_name_from_endpoint_id(
            _get_request_param(request_context, "endpoint_id")
        ),
    )


def _parse_gateway_endpoint_selector_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    endpoint_id = _get_optional_request_param(request_context, "endpoint_id")
    endpoint_name = _get_optional_request_param(request_context, "name")

    if endpoint_id is not None:
        resolved_name = _resolve_gateway_endpoint_name_from_endpoint_id(endpoint_id)
        if endpoint_name is not None and endpoint_name != resolved_name:
            raise ResourceNameResolutionError(
                "Conflicting endpoint selectors in endpoint_id and name."
            )
        return (resolved_name,)

    if endpoint_name is not None:
        return (endpoint_name,)

    raise ResourceNameResolutionError(
        "Missing required parameter 'endpoint_id' or 'name' for authorization."
    )


def _parse_optional_gateway_endpoint_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    endpoint_name = _get_optional_request_param(request_context, "endpoint_name")
    if endpoint_name is None:
        raise ResourceReferenceNotPresentError(
            "Issue invocation request did not reference a gateway endpoint."
        )
    return (endpoint_name,)


def _parse_optional_action_endpoint_id_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    action_endpoint_id = _get_optional_request_param(request_context, "action_endpoint_id")
    if action_endpoint_id is None:
        raise ResourceReferenceNotPresentError("Request did not reference an action endpoint.")
    return (_resolve_gateway_endpoint_name_from_endpoint_id(action_endpoint_id),)


def _parse_gateway_proxy_endpoint_name(request_context: AuthorizationRequest) -> tuple[str, ...]:
    if path_endpoint_name := _normalize_string(request_context.path_params.get("endpoint_name")):
        return (path_endpoint_name,)
    gateway_path = _get_optional_request_param(request_context, "gateway_path")
    model_name = _get_optional_request_param(request_context, "model")
    if gateway_path is not None:
        normalized_gateway_path = gateway_path.strip("/")
        match = _GATEWAY_PROXY_ENDPOINT_PATTERN.fullmatch(normalized_gateway_path)
        if match is not None:
            endpoint_name = match.group(1)
            if model_name is not None and model_name != endpoint_name:
                raise ResourceNameResolutionError(
                    "Conflicting endpoint identifiers in gateway_path and model."
                )
            return (endpoint_name,)
        raise ResourceNameResolutionError(
            f"Could not resolve endpoint name from gateway_path '{normalized_gateway_path}'."
        )
    if model_name is not None:
        return (model_name,)
    raise ResourceNameResolutionError(
        "Missing required parameter 'gateway_path' for authorization."
    )


def _parse_gateway_model_definition_id_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    return (
        _resolve_gateway_model_definition_name_from_id(
            _get_request_param(request_context, "model_definition_id")
        ),
    )


def resolve_gateway_model_definition_names_for_use(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    """Resolve gateway model-definition names referenced by endpoint mutation requests."""
    model_definition_ids: list[str] = _get_request_param_values(
        request_context, "model_definition_id"
    )
    if isinstance(request_context.json_body, dict):
        model_config = request_context.json_body.get("model_config")
        if isinstance(model_config, dict):
            model_definition_ids.extend(_normalize_values(model_config.get("model_definition_id")))
        model_configs = request_context.json_body.get("model_configs")
        if isinstance(model_configs, list):
            for model_config in model_configs:
                if isinstance(model_config, dict):
                    model_definition_ids.extend(
                        _normalize_values(model_config.get("model_definition_id"))
                    )
    return tuple(
        _resolve_gateway_model_definition_name_from_id(mid)
        for mid in dict.fromkeys(model_definition_ids)
    )


def resolve_gateway_secret_names_for_use(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    """Resolve gateway secret names referenced by model-definition mutation requests."""
    secret_ids = _get_request_param_values(request_context, "secret_id")
    return tuple(
        _resolve_gateway_secret_name_from_secret_id(sid) for sid in dict.fromkeys(secret_ids)
    )


def _get_graphql_inputs(
    request_context: AuthorizationRequest, allowed_fields: set[str]
) -> tuple[dict[str, object], ...]:
    payload = request_context.graphql_payload
    if not isinstance(payload, dict):
        raise ResourceNameResolutionError("GraphQL payload is required for authorization.")

    query_string = payload.get("query")
    if not isinstance(query_string, str) or not query_string.strip():
        raise ResourceNameResolutionError("GraphQL query is required for authorization.")

    variables = payload.get("variables")
    from mlflow_kubernetes_plugins.auth.graphql import extract_graphql_query_info

    # This reparses the GraphQL payload on the fallback-only path so the name-scoped
    # parser can inspect the same root-field arguments used to derive authorization rules.
    query_info = extract_graphql_query_info(
        query_string,
        variables if isinstance(variables, dict) else None,
    )
    matching_fields = [
        root_field
        for root_field in query_info.root_field_inputs
        if root_field.field_name in allowed_fields
    ]
    if not matching_fields:
        raise ResourceNameResolutionError(
            "GraphQL authorization requires at least one supported root field."
        )

    input_payloads: list[dict[str, object]] = []
    for root_field in matching_fields:
        input_payload = root_field.args.get("input")
        if not isinstance(input_payload, dict):
            raise ResourceNameResolutionError("GraphQL authorization requires an input object.")
        input_payloads.append(input_payload)
    return tuple(input_payloads)


def _parse_graphql_experiment_id_to_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    names: list[str] = []
    for input_payload in _get_graphql_inputs(request_context, {"mlflowGetExperiment"}):
        experiment_id = _normalize_string(
            input_payload.get("experimentId") or input_payload.get("experiment_id")
        )
        if experiment_id is None:
            raise ResourceNameResolutionError(
                "GraphQL experiment query did not include an experiment ID."
            )
        names.append(_resolve_experiment_name_from_experiment_id(experiment_id))
    return tuple(names)


def _parse_graphql_run_id_to_experiment_name(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    names: list[str] = []
    for input_payload in _get_graphql_inputs(
        request_context, {"mlflowGetRun", "mlflowListArtifacts"}
    ):
        run_id = _normalize_string(input_payload.get("runId") or input_payload.get("run_id"))
        if run_id is None:
            run_id = _normalize_string(
                input_payload.get("runUuid") or input_payload.get("run_uuid")
            )
        if run_id is None:
            raise ResourceNameResolutionError("GraphQL run query did not include a run ID.")
        names.append(_resolve_experiment_name_from_run_id(run_id))
    return tuple(names)


def _parse_graphql_run_ids_to_experiment_names(
    request_context: AuthorizationRequest,
) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for input_payload in _get_graphql_inputs(
        request_context, {"mlflowGetMetricHistoryBulkInterval"}
    ):
        run_ids = input_payload.get("runIds") or input_payload.get("run_ids")
        if not isinstance(run_ids, list):
            raise ResourceNameResolutionError(
                "GraphQL metric history query did not include run IDs."
            )
        for run_id in run_ids:
            normalized_run_id = _normalize_string(run_id)
            if normalized_run_id is None:
                continue
            experiment_name = _resolve_experiment_name_from_run_id(normalized_run_id)
            if experiment_name not in seen:
                names.append(experiment_name)
                seen.add(experiment_name)

    if not names:
        raise ResourceNameResolutionError(
            "GraphQL metric history query did not include any usable run IDs."
        )
    return tuple(names)


RESOURCE_NAME_PARSERS: dict[str, "Callable[[AuthorizationRequest], tuple[str, ...]]"] = {
    RESOURCE_NAME_PARSER_EXPERIMENT_NAME: _parse_experiment_name,
    RESOURCE_NAME_PARSER_EXPERIMENT_ID_TO_NAME: _parse_experiment_id_to_name,
    RESOURCE_NAME_PARSER_EXPERIMENT_IDS_TO_NAMES: _parse_experiment_ids_to_names,
    RESOURCE_NAME_PARSER_NEW_EXPERIMENT_NAME: _parse_new_experiment_name,
    RESOURCE_NAME_PARSER_RUN_ID_TO_EXPERIMENT_NAME: _parse_run_id_to_experiment_name,
    RESOURCE_NAME_PARSER_MODEL_ID_TO_EXPERIMENT_NAME: _parse_model_id_to_experiment_name,
    RESOURCE_NAME_PARSER_DATASET_ID_TO_NAME: _parse_dataset_id_to_name,
    RESOURCE_NAME_PARSER_REGISTERED_MODEL_NAME: _parse_registered_model_name,
    RESOURCE_NAME_PARSER_NEW_REGISTERED_MODEL_NAME: _parse_new_registered_model_name,
    RESOURCE_NAME_PARSER_WEBHOOK_ID_TO_REGISTERED_MODEL_NAME: (
        _parse_webhook_id_to_registered_model_name
    ),
    RESOURCE_NAME_PARSER_JOB_ID_TO_EXPERIMENT_NAME: _parse_job_id_to_experiment_name,
    RESOURCE_NAME_PARSER_ISSUE_ID_TO_EXPERIMENT_NAME: _parse_issue_id_to_experiment_name,
    RESOURCE_NAME_PARSER_TRACE_REQUEST_ID_TO_EXPERIMENT_NAME: (
        _parse_trace_request_id_to_experiment_name
    ),
    RESOURCE_NAME_PARSER_TRACE_ID_TO_EXPERIMENT_NAME: _parse_trace_id_to_experiment_name,
    RESOURCE_NAME_PARSER_OPTIONAL_TRACE_IDS_TO_EXPERIMENT_NAMES: (
        _parse_optional_trace_ids_to_experiment_names
    ),
    RESOURCE_NAME_PARSER_TRACE_V3_EXPERIMENT_ID_TO_NAME: _parse_trace_v3_experiment_id_to_name,
    RESOURCE_NAME_PARSER_ARTIFACT_EXPERIMENT_ID_TO_NAME: _parse_artifact_experiment_id_to_name,
    RESOURCE_NAME_PARSER_OTEL_EXPERIMENT_ID_HEADER_TO_NAME: (
        _parse_otel_experiment_id_header_to_name
    ),
    RESOURCE_NAME_PARSER_MCP_SERVER_NAME: _parse_mcp_server_name,
    RESOURCE_NAME_PARSER_SKILL_NAME: _parse_skill_name,
    RESOURCE_NAME_PARSER_SKILL_ARTIFACT_NAME: _parse_skill_artifact_name,
    RESOURCE_NAME_PARSER_GATEWAY_SECRET_ID_TO_NAME: _parse_gateway_secret_id_to_name,
    RESOURCE_NAME_PARSER_OPTIONAL_GATEWAY_SECRET_ID_TO_NAME: (
        _parse_optional_gateway_secret_id_to_name
    ),
    RESOURCE_NAME_PARSER_GATEWAY_ENDPOINT_ID_TO_NAME: _parse_gateway_endpoint_id_to_name,
    RESOURCE_NAME_PARSER_GATEWAY_ENDPOINT_SELECTOR_TO_NAME: (
        _parse_gateway_endpoint_selector_to_name
    ),
    RESOURCE_NAME_PARSER_GATEWAY_PROXY_ENDPOINT_NAME: _parse_gateway_proxy_endpoint_name,
    RESOURCE_NAME_PARSER_OPTIONAL_GATEWAY_ENDPOINT_NAME: _parse_optional_gateway_endpoint_name,
    RESOURCE_NAME_PARSER_OPTIONAL_ACTION_ENDPOINT_ID_TO_NAME: (
        _parse_optional_action_endpoint_id_to_name
    ),
    RESOURCE_NAME_PARSER_GATEWAY_MODEL_DEFINITION_ID_TO_NAME: (
        _parse_gateway_model_definition_id_to_name
    ),
    RESOURCE_NAME_PARSER_GRAPHQL_EXPERIMENT_ID_TO_NAME: _parse_graphql_experiment_id_to_name,
    RESOURCE_NAME_PARSER_GRAPHQL_RUN_ID_TO_EXPERIMENT_NAME: (
        _parse_graphql_run_id_to_experiment_name
    ),
    RESOURCE_NAME_PARSER_GRAPHQL_RUN_IDS_TO_EXPERIMENT_NAMES: (
        _parse_graphql_run_ids_to_experiment_names
    ),
}


def resolve_resource_names(
    request_context: AuthorizationRequest,
    parser_ids: Iterable[str],
) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for parser_id in parser_ids:
        parser = RESOURCE_NAME_PARSERS.get(parser_id)
        if parser is None:
            raise ResourceNameResolutionError(f"Unknown resource-name parser '{parser_id}'.")
        for name in parser(request_context):
            normalized_name = _normalize_string(name)
            if normalized_name is None or normalized_name in seen:
                continue
            names.append(normalized_name)
            seen.add(normalized_name)
    if not names:
        raise ResourceNameResolutionError("No resource names could be resolved.")
    return tuple(names)


def update_experiment_name_cache(experiment_id: str, experiment_name: str) -> None:
    _experiment_id_cache.clear()
    normalized_id = _normalize_string(experiment_id)
    normalized_name = _normalize_string(experiment_name)
    if normalized_id is None or normalized_name is None:
        return
    _experiment_name_cache.set(normalized_id, normalized_name)


def apply_response_cache_updates(
    request_context: AuthorizationRequest,
    rules: Iterable["AuthorizationRule"],
    *,
    status_code: int,
) -> None:
    """Refresh or invalidate experiment-name cache entries after successful writes."""
    if status_code >= 400:
        return

    if request_context.path in {
        "/api/2.0/mlflow/experiments/delete",
        "/ajax-api/2.0/mlflow/experiments/delete",
    }:
        _experiment_id_cache.clear()
        try:
            _experiment_name_cache.invalidate(_get_request_param(request_context, "experiment_id"))
        except ResourceNameResolutionError:
            pass

    parser_ids = {parser_id for rule in rules for parser_id in rule.resource_name_parsers}
    if {
        RESOURCE_NAME_PARSER_EXPERIMENT_ID_TO_NAME,
        RESOURCE_NAME_PARSER_NEW_EXPERIMENT_NAME,
    }.issubset(parser_ids):
        try:
            update_experiment_name_cache(
                _get_request_param(request_context, "experiment_id"),
                _get_request_param(request_context, "new_name"),
            )
        except ResourceNameResolutionError:
            _experiment_id_cache.clear()
            _experiment_name_cache.clear()
            return


__all__ = [
    "RESOURCE_NAME_PARSER_ARTIFACT_EXPERIMENT_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_DATASET_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_EXPERIMENT_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_EXPERIMENT_IDS_TO_NAMES",
    "RESOURCE_NAME_PARSER_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_GATEWAY_ENDPOINT_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_GATEWAY_ENDPOINT_SELECTOR_TO_NAME",
    "RESOURCE_NAME_PARSER_GATEWAY_MODEL_DEFINITION_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_GATEWAY_PROXY_ENDPOINT_NAME",
    "RESOURCE_NAME_PARSER_GATEWAY_SECRET_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_GRAPHQL_EXPERIMENT_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_GRAPHQL_RUN_IDS_TO_EXPERIMENT_NAMES",
    "RESOURCE_NAME_PARSER_GRAPHQL_RUN_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_ISSUE_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_JOB_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_MCP_SERVER_NAME",
    "RESOURCE_NAME_PARSER_SKILL_NAME",
    "RESOURCE_NAME_PARSER_SKILL_ARTIFACT_NAME",
    "RESOURCE_NAME_PARSER_MODEL_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_NEW_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_NEW_REGISTERED_MODEL_NAME",
    "RESOURCE_NAME_PARSER_OTEL_EXPERIMENT_ID_HEADER_TO_NAME",
    "RESOURCE_NAME_PARSER_OPTIONAL_ACTION_ENDPOINT_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_REGISTERED_MODEL_NAME",
    "RESOURCE_NAME_PARSER_RUN_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_TRACE_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_TRACE_REQUEST_ID_TO_EXPERIMENT_NAME",
    "RESOURCE_NAME_PARSER_TRACE_V3_EXPERIMENT_ID_TO_NAME",
    "RESOURCE_NAME_PARSER_WEBHOOK_ID_TO_REGISTERED_MODEL_NAME",
    "RESOURCE_NAME_PARSERS",
    "ResourceNameResolutionError",
    "apply_response_cache_updates",
    "resolve_gateway_model_definition_names_for_use",
    "resolve_gateway_secret_names_for_use",
    "resolve_resource_names",
    "update_experiment_name_cache",
]
