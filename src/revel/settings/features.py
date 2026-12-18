from decouple import config

# Feature flags
# Product capability toggles read per deployment. See ADR-0008 for the taxonomy
# (FEATURE_* product capabilities here, vs. operational *_MODE / ENABLE_* toggles in
# their domain settings module, vs. runtime SiteSettings in the DB).

FEATURE_LLM_EVALUATION: bool = config("FEATURE_LLM_EVALUATION", default=True, cast=bool)
FEATURE_MALWARE_SCAN: bool = config("FEATURE_MALWARE_SCAN", default=True, cast=bool)
FEATURE_TELEGRAM: bool = config("FEATURE_TELEGRAM", default=True, cast=bool)
FEATURE_ORGANIZATION_CREATION: bool = config("FEATURE_ORGANIZATION_CREATION", default=True, cast=bool)
# The owner-driven ownership transfer (#1668). Off until the frontend ships it. The Django admin transfer ignores it.
FEATURE_ORGANIZATION_TRANSFER: bool = config("FEATURE_ORGANIZATION_TRANSFER", default=False, cast=bool)
# Subscriptions on a register entry without an account (#1874). Off until a release with the read-side changes has
# run, so an image rollback stays safe; the frontend ships it.
FEATURE_ACCOUNTLESS_SUBSCRIPTIONS: bool = config("FEATURE_ACCOUNTLESS_SUBSCRIPTIONS", default=False, cast=bool)
# On by default since 3.4.1 (#1665): set it to False to opt out. `run_post_deploy` runs no task if False (#1508).
FEATURE_POST_DEPLOY_TASKS: bool = config("FEATURE_POST_DEPLOY_TASKS", default=True, cast=bool)

# Observability is a deployment capability, so it lives here under the FEATURE_ prefix.
# The legacy ``ENABLE_OBSERVABILITY`` env var is still honoured as a deprecated alias for
# one release (existing infra .env files / `make setup`): read FEATURE_OBSERVABILITY first
# and fall back to it. ``ENABLE_OBSERVABILITY`` (the settings attribute) is likewise kept
# as a deprecated alias for any out-of-tree consumers — prefer FEATURE_OBSERVABILITY.
FEATURE_OBSERVABILITY: bool = config(
    "FEATURE_OBSERVABILITY",
    default=config("ENABLE_OBSERVABILITY", default=True, cast=bool),
    cast=bool,
)
ENABLE_OBSERVABILITY: bool = FEATURE_OBSERVABILITY  # Deprecated alias — remove after one release.

# MCP server on POST /mcp (#1750). It also needs the OAuth provider (credential presence, ADR-0008): with the
# provider off, /mcp is a 404 whatever this says. MCP_WRITE_TOOLS is the incident kill switch: False hides and
# refuses every write tool and keeps the read tools.
MCP_ENABLED: bool = config("MCP_ENABLED", default=True, cast=bool)
MCP_WRITE_TOOLS: bool = config("MCP_WRITE_TOOLS", default=True, cast=bool)
