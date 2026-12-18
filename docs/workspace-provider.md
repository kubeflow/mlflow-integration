# Workspace Provider

The `kubernetes` workspace provider exposes Kubernetes namespaces as MLflow workspaces. Each MLflow workspace maps 1:1 to a namespace, so workspace lifecycle stays external to MLflow.

If you need the upstream MLflow workspace concepts first, read the official guide: <https://mlflow.org/docs/latest/self-hosting/workspaces/getting-started/>.

## What It Does

- lists Kubernetes namespaces as workspaces
- watches namespaces in the background so listings stay warm
- filters built-in system namespaces such as `kube-*`, `openshift-*`, and `redhat-ods-*`
- optionally filters namespaces with a label selector (`MLFLOW_K8S_WORKSPACE_LABEL_SELECTOR`)
- reads workspace descriptions from the `mlflow.kubeflow.org/workspace-description` annotation
- supports per-namespace artifact root overrides through the optional `MLflowConfig` CRD
- exposes resolved artifact root overrides through workspace metadata when available
- keeps workspace CRUD read-only because namespace management belongs to Kubernetes

### Which namespaces are workspaces

A namespace is an MLflow workspace only when all of the following are true:

1. Its name does not match a built-in exclusion. Those patterns always apply: `dedicated-admin`, `kube-*`, `nvidia-gpu-operator`, `open-cluster-management`, `open-cluster-management-*`, `openshift`, `openshift-*`, and `redhat-ods-*`. Extra patterns in `MLFLOW_K8S_NAMESPACE_EXCLUDE_GLOBS` are added to this list. They do not replace it.
2. If `MLFLOW_K8S_WORKSPACE_LABEL_SELECTOR` or the `label_selector` URI parameter is set, the namespace labels match that selector. If it is unset, every namespace that passes the exclusions can be a workspace.
3. The namespace exists. A name that matches an exclusion is reported missing without a Kubernetes call. Any other cache miss lists that namespace from Kubernetes, filtered by `metadata.name` and the configured label selector, before the provider reports it missing.

`redhat-ods-applications` is not a workspace because its name matches `redhat-ods-*`. On Red Hat OpenShift AI that namespace holds the platform install, including the shared MLflow server, rather than a user project. The name exclusion applies even when the namespace labels match the selector.

This provider does not choose a label selector. If `MLFLOW_K8S_WORKSPACE_LABEL_SELECTOR` and the `label_selector` URI parameter are unset, every namespace that passes the exclusions can be a workspace. On OpenShift AI, data science projects are namespaces labeled `opendatahub.io/dashboard=true`. An administrator selects those projects by setting `MLflow.spec.workspaceLabelSelector` to that label. The MLflow operator copies that field to `MLFLOW_K8S_WORKSPACE_LABEL_SELECTOR`. This provider only reads the resulting environment variable or URI parameter.

#### Workspace not found

A request for a namespace that fails the checks above raises `MlflowException` with the error code `RESOURCE_DOES_NOT_EXIST`. Clients usually see HTTP 404. The message starts with:

`Workspace '<name>' not found in the Kubernetes cluster. Each MLflow workspace maps 1:1 to a namespace.`

When a label selector is configured, the message also names that selector.

That error means the namespace is not a workspace. A missing experiment, run, or model is a later error about that resource, and only after the workspace name has already resolved.

The label `opendatahub.io/global-mlflow-workspace` is not a workspace selector. Its value is the MLflow custom resource name. When namespace RBAC is enabled, the operator uses that value to manage view and edit RoleBindings. An empty value, or a value that does not name an existing MLflow custom resource, removes those bindings. This provider does not read the label. The namespace still has to pass the exclusions and the workspace label selector.

Global prompt namespaces are separate from the workspace list. The dashboard currently reads them from `OdhDashboardConfig.spec.globalMLflowNamespaces`. [RHAI-151859](https://redhat.atlassian.net/browse/RHAI-151859) (OpenShift AI 3.8) makes `opendatahub.io/global-mlflow-workspace` the source for those namespaces after the upgrade copy. That label has no order, so the change still has to record which namespace was first. It does not add other namespaces to the workspace list and does not bypass these checks.

### Namespace Cache Recovery

Each MLflow worker maintains its own namespace cache. A lookup whose name matches an
exclusion returns "workspace not found" without calling Kubernetes. Any other lookup
that misses the cache lists that namespace from Kubernetes before returning "workspace
not found". The list is filtered by `metadata.name` and the configured label selector.
It uses the existing `list` permission and does not
create namespaces or require additional RBAC permissions. Cached lookups remain local.
For a name that is not excluded, repeated misses query Kubernetes again until the watch
catches up, without negative caching.
Lookup permission failures and API connectivity failures are surfaced as errors, rather
than being reported as missing workspaces.

Namespace API requests use a 5-second connection timeout and a 30-second read timeout.
Namespace watches request a 300-second server-side duration and use a 330-second idle
read timeout so a stalled stream can reconnect. After a watch ends or fails, the worker
relists namespaces before starting a new watch, repairing missed additions, changes,
and deletions. Workspace listings and cache hits still use the cache and can lag behind
Kubernetes until the watch processes events or a relist completes.

MLflowConfig and artifact connection Secret watches use the same timeouts and refresh
on reconnect. Cache misses also verify the resource with Kubernetes before treating
an override or Secret as absent. MLflowConfig uses a cluster-scoped list filtered by
`metadata.namespace`; Secrets use a namespaced list filtered by the shared Secret
name. These use the existing list permissions, without additional RBAC requirements.
Live results and misses do not modify the watch snapshot or its resource version, and
misses are not negatively cached. Workspace listings verify missing MLflowConfigs in
one batch and use that request-local snapshot for artifact root resolution, avoiding
one API request per workspace with no override. Individual lookups retain their
targeted verification. Cache hits remain local and can lag behind updates
or deletions until the watch catches up.

An absent MLflowConfig CRD remains optional. Caches already disabled by denied access
retain their existing retry behavior; the unavailable Secret cache does not perform
request-triggered reloads. Permission and connectivity failures during a live lookup
are surfaced as errors. A request-triggered MLflowConfig reload likewise surfaces
transient API failures rather than silently selecting default storage. Initial Secret
cache loading uses the same normalized errors, including when the first override
lookup lazily starts that cache.

## Installation

```bash
pip install mlflow-kubernetes-plugins
```

## Configuration

The provider reads configuration from environment variables, constructor arguments, and `kubernetes://` URI query parameters. URI parameters win over environment variables.

### Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `MLFLOW_K8S_WORKSPACE_LABEL_SELECTOR` | unset | Limits visible namespaces to those matching a Kubernetes label selector. |
| `MLFLOW_K8S_DEFAULT_WORKSPACE` | unset | Workspace to use when a request omits explicit workspace context. |
| `MLFLOW_K8S_NAMESPACE_EXCLUDE_GLOBS` | built-in exclusions | Extra comma-separated glob patterns to hide. |

### Workspace URI Parameters

Pass the same values through the workspace store URI when you want per-deployment overrides:

- `label_selector`
- `default_workspace`
- `namespace_exclude_globs`

Example:

```bash
mlflow server \
  --backend-store-uri postgresql://user:pass@localhost/mlflow \
  --default-artifact-root s3://mlflow-artifacts \
  --enable-workspaces \
  --workspace-store-uri "kubernetes://?label_selector=mlflow-enabled%3Dtrue&default_workspace=team-a"
```

## Running The Server

The provider loads in-cluster Kubernetes credentials first and falls back to the local kubeconfig. That allows the same plugin to work in a cluster or from a development workstation.

```bash
export MLFLOW_K8S_WORKSPACE_LABEL_SELECTOR="mlflow-enabled=true"
export MLFLOW_K8S_DEFAULT_WORKSPACE="team-a"

mlflow server \
  --backend-store-uri postgresql://user:pass@localhost/mlflow \
  --default-artifact-root s3://mlflow-artifacts \
  --enable-workspaces \
  --workspace-store-uri "kubernetes://"
```

## Client Usage

Clients still use standard MLflow workspace APIs and headers:

- call `mlflow.set_workspace("team-a")`
- set `MLFLOW_WORKSPACE=team-a`
- or send `X-MLFLOW-WORKSPACE: team-a`

If `MLFLOW_K8S_DEFAULT_WORKSPACE` is unset and the client does not specify a workspace, the server returns an "Active workspace is required" error.

## Artifact Root Overrides

If the optional `MLflowConfig` CRD is installed, a namespace can override the server's default artifact root for the MLflow workspace. The CRD uses fixed identifiers:

- `metadata.name` must be `mlflow`
- `spec.artifactRootSecret` must be `mlflow-artifact-connection`
- `spec.artifactRootPath` is the user-configurable path suffix under that secret's bucket

The plugin reads:

- `spec.artifactRootSecret` for the secret containing `AWS_S3_BUCKET`
- `spec.artifactRootPath` for an optional path suffix under that bucket

Install the generated CRD from `config/crd/bases/mlflow.kubeflow.org_mlflowconfigs.yaml` before creating namespace-specific overrides.

This lets each namespace point to a different object store location without changing MLflow server startup flags.

When the override resolves cleanly, `get_workspace` and `list_workspaces` expose it through the workspace `default_artifact_root` field.
