"""Generate the API contract without connecting to a database or IdP."""

import json
from pathlib import Path
from repokiln_app.api import create_app
from repokiln_app.settings import Settings

settings = Settings(
    local_admin_enabled=False,
    oidc_enabled=True,
    database_url="postgresql+psycopg://localhost/schema_only",
    public_url="https://repokiln.example.com",
    oidc_issuer="https://idp.example.com/",
    oidc_client_id="schema-only",
    oidc_client_secret="schema-generation-only",
    session_secret="schema-generation-only-never-a-live-secret",
    role_bindings={"schema": {"role": "viewer", "repositories": ["*"]}},
)
Path(__file__).with_name("openapi.json").write_text(
    json.dumps(create_app(settings).openapi(), indent=2) + "\n"
)
