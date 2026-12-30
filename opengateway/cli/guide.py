"""Agent onboarding guide for ``og guide`` (ADR-011 / issue #144)."""

from __future__ import annotations

from typing import Any

GUIDE_STEPS: list[dict[str, Any]] = [
    {
        "id": "discover",
        "title": "Discover the CLI contract",
        "commands": ["og schema", "og guide"],
        "detail": (
            "Use `og schema` for the full command/endpoint/option schema and `og guide` "
            "for this workflow. Every command emits a versioned JSON envelope."
        ),
    },
    {
        "id": "start_gateway",
        "title": "Start the gateway without exposing secrets to the agent",
        "commands": ["og gateway run --env-file /secure/path/gateway.env"],
        "detail": (
            "The user owns the env file containing ROOT_KEY and provider keys. The agent "
            "may start the process (or the user starts it separately) but must not read, "
            "print or pass those values on a command line. The CLI never prints env values."
        ),
    },
    {
        "id": "login",
        "title": "Log the CLI in with browser-approved device login",
        "commands": ["og auth login --url http://127.0.0.1:8080 --profile work"],
        "detail": (
            "The CLI prints a short code and verification URL. The user opens the URL in "
            "a browser and approves using their own root key or dashboard session. The user "
            "— not the CLI or agent — enters the master credential. The CLI stores only the "
            "resulting personal admin token in a 0600 user-only profile."
        ),
    },
    {
        "id": "verify",
        "title": "Verify connectivity and credentials",
        "commands": ["og doctor", "og auth status"],
        "detail": (
            "doctor checks URL policy (HTTPS except loopback), /health, and authenticated "
            "workspace access. It never prints tokens or secrets."
        ),
    },
    {
        "id": "workspace_key",
        "title": "Create a workspace and inference key",
        "commands": [
            "og workspaces create --slug app-prod --name 'App Production' --purpose app",
            "og keys create <workspace_id> --name app-key --models openai/gpt-4o-mini --show-secret",
        ],
        "detail": (
            "Inference key secrets are masked by default. Pass --show-secret only when the "
            "secret must be stored in the application's secret manager; otherwise configure "
            "it out-of-band. No master key or provider key is involved."
        ),
    },
    {
        "id": "governance",
        "title": "Add budgets, policies and alerts",
        "commands": [
            "og budgets create --scope workspace --target <workspace_id> --limit-usd 50 --window month",
            "og workspaces policy get <workspace_id>",
            "og alert-channels list",
        ],
        "detail": (
            "Access-reducing changes return exit code 6 with error.review and error.digest. "
            "Review the payload and re-run the same command with --ack <digest> to apply."
        ),
    },
    {
        "id": "providers",
        "title": "Configure provider credentials safely",
        "commands": [
            "og providers list",
            "og providers credentials create --name OPENAI_API_KEY --provider openai --value-env OPENAI_API_KEY",
        ],
        "detail": (
            "Preferred: the user sets provider keys in the gateway environment/secret store; "
            "the agent never sees them. If credentials must be saved through the CLI, the user "
            "can run the command in their own shell or provide them via --value-env; responses "
            "are secret-free and `og api` output is always masked."
        ),
    },
    {
        "id": "operate",
        "title": "Observe, audit and script safely",
        "commands": [
            "og observability status",
            "og observability traces list --limit 20",
            "og audit events --limit 20",
            "og spend report --limit 100",
            "og api GET /admin/v1/workspaces --query limit=10",
        ],
        "detail": (
            "`og api` calls any management endpoint with fail-closed secret masking. Use "
            "`OG_TOKEN=... og ...` for one-off CI runs instead of writing a profile."
        ),
    },
]

CREDENTIAL_CHOICES: list[dict[str, str]] = [
    {
        "credential": "Personal admin token (profile)",
        "how": "og auth login (browser-approved device flow)",
        "storage": "~/.config/opengateway/credentials.json (directory 0700, file 0600)",
        "use": "Daily CLI/agent work; never printed by status or normal output.",
    },
    {
        "credential": "Environment token",
        "how": "OG_TOKEN=... og <command> (one-off / CI)",
        "storage": "Process environment only; not persisted to profiles.",
        "use": "One-off runs and CI; overrides the profile token for that invocation.",
    },
    {
        "credential": "Inference key",
        "how": "og keys create ... --show-secret, or the gateway secret manager",
        "storage": "Application secret store; only fingerprint/secret-once shown by API.",
        "use": "Model calls and `og limits get` via OG_TOKEN.",
    },
    {
        "credential": "Master/root key",
        "how": "User enters it only in the browser approval page or gateway env file",
        "storage": "Gateway secret store / gateway.env (not the agent)",
        "use": "Bootstrap approval and gateway start; never read by the CLI.",
    },
    {
        "credential": "Provider API keys",
        "how": "User sets env/secret or enters via provider credential command/page",
        "storage": "Gateway env or encrypted credential store",
        "use": "Upstream provider calls; never returned by admin APIs or CLI.",
    },
]


def guide_text() -> str:
    lines = [
        "# OpenGateway agent onboarding guide",
        "",
        "Use the `og` CLI with JSON envelopes and documented exit codes. Never ask the user",
        "to paste master or provider keys into the agent conversation: the user approves",
        "device login in a browser, and provider keys stay in the gateway environment or",
        "are entered by the user out-of-band.",
        "",
    ]
    for index, step in enumerate(GUIDE_STEPS, start=1):
        lines.append(f"## {index}. {step['title']}")
        lines.append(step["detail"])
        for command in step["commands"]:
            lines.append(f"    {command}")
        lines.append("")
    lines.append("## Credential choices")
    for choice in CREDENTIAL_CHOICES:
        lines.append(f"- **{choice['credential']}**: {choice['how']} — {choice['use']}")
    lines.append("")
    lines.append("## Output and exit codes")
    lines.append(
        "Success: {schemaVersion:1, command, ok:true, data, pagination, error:null}. "
        "Failure: ok:false, data:null, error:{code,message,status,...}. "
        "Exit codes: 0 ok, 1 error, 2 usage, 3 auth, 4 forbidden, 5 not_found, "
        "6 conflict/review, 7 invalid, 8 gateway, 9 network."
    )
    return "\n".join(lines)


def guide_payload() -> dict[str, Any]:
    return {
        "markdown": guide_text(),
        "steps": GUIDE_STEPS,
        "credentialChoices": CREDENTIAL_CHOICES,
    }
