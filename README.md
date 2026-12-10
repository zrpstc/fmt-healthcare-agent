# FMT Healthcare Agent

FMT Healthcare Agent brings microbiome sample workflows, reports, and literature evidence into one workspace. It combines a Next.js web interface, a FastAPI workspace API, and a Python runtime for workflow orchestration and agent execution. The workspace integrates with LitKG for literature-backed claims and sample-specific evidence graphs.

## Quick start

Prepare a Linux host using the environment guide. The Python runtime requires Python 3.12. The web build uses Node.js and npm. Configure the model provider, workspace paths, and any analysis resources required by the workflows you plan to run. [Environment setup](docs/ENVIRONMENT.md) · [Single-server deployment](docs/SINGLE_SERVER.md)

From the repository root, create a local configuration file if needed.

```bash
test -e .env || cp .env.example .env
```

Review the values in `.env`, then start the stack and check service status.

```bash
bash deploy/start.sh
bash deploy/status.sh
```

Open the workspace at the address configured by `WGS_WEB_HOST` and `WGS_WEB_PORT`. For restart, shutdown, and recovery procedures, see the [deployment guide](deploy/README.md).

## Workspace workflows

| Workflow | Where to start |
| --- | --- |
| Samples | Upload or register samples, inspect their workflow status, and open available plots. [Sample management](docs/SAMPLE_MANAGEMENT.md) |
| Reports | Generate and review reports for a sample. Use the consumer report view and its sharing controls when a shareable report is needed. [Consumer report operations](docs/consumer-web/OPERATIONS.md) |
| Knowledge | Browse papers and remote claims, bind evidence to a sample, and inspect its evidence graph. [Knowledge workspace](docs/KNOWLEDGE_WORKSPACE.md) · [LitKG integration](docs/LITKG_AGENT_KNOWLEDGE.md) |
| Agent chat | Use the chat workspace to interact with configured agents and tools. Review action requests when the workspace presents a confirmation. [Agent runtime](docs/AGENT_RUNTIME.md) |

## Configuration

Start with the tracked example and keep the environment-specific values in your deployment configuration. [Environment template](.env.example)

| Area | Settings |
| --- | --- |
| Workspace and services | `WGS_WORKSPACE`, `WGS_API_PORT`, `WGS_WEB_HOST`, `WGS_WEB_PORT` |
| Model | `WGS_LLM_PROVIDER`, `WGS_LLM_DEFAULT_MODEL` |
| Analysis resources | `WGS_BIOINFORMATICS_ENV_ROOT`, `WGS_BIOINFORMATICS_DATABASE_ROOT`, `WGS_FMT_RESOURCE_ROOT` |
| LitKG integration | `WGS_CLAIM_API_URL`, `WGS_CLAIM_API_KNOWLEDGE_BASE_ID` |

The environment guide covers deployment-specific values and dependencies. The resource guide explains where reference artifacts belong. [Environment setup](docs/ENVIRONMENT.md) · [Runtime resources](runtime/resources/README.md)

## Repository layout

| Path | Responsibility |
| --- | --- |
| [`apps/workspace-web/`](apps/workspace-web/) | Next.js interface for chat, samples, reports, knowledge, and settings. |
| [`apps/workspace-api/`](apps/workspace-api/) | FastAPI workspace and consumer-report endpoints. |
| [`src/`](src/) | Python workflow and agent runtime. |
| [`runtime/`](runtime/) | Runtime resources and workflow support. |
| [`deploy/`](deploy/) | Service lifecycle scripts and deployment guidance. |

The Python package exposes `wgs-fmt`, `wgs-agent`, and `wgs-daemon`. Read the [command reference](docs/CMD_REFERENCE.md) for command details and the [architecture guide](docs/PROJECT_ARCHITECTURE_GUIDE.md) for component boundaries.

## Development checks

Build the web workspace from its lockfile.

```bash
cd apps/workspace-web
npm ci
npm run build
```

For a running deployment, use `bash deploy/status.sh` from the repository root and check `GET /health` on the workspace API. [Workspace API](apps/workspace-api/README.md) · [Deployment guide](deploy/README.md)
