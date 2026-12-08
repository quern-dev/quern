# Filtering flows

*`quern://guide/network/filtering` -- part of `quern://guide/network` in the Quern agent guide. Start from `quern://guide`.*

**Flows**: Filter by `host` (single), `hosts` (list), `exclude_hosts` (list), `method`, `path_contains`, `status_min`/`status_max`, `has_error`, and `scheme` (`http` or `https`: on a simulator whose HTTPS is passed through, an empty answer filtered to `http` is not hidden by the passthrough, and carries no `simulator_tls_note`, though one marked `truncated` may still have lost the flow to eviction). Use `detail="summary"` to get compact results (method/url/status/timing only) that stay within token limits. Use `get_flow_summary` first to identify which hosts or patterns to investigate.
