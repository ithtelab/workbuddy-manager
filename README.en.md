<div align="center">

# WorkBuddy Manager

**Management console for Tencent CodeBuddy account pools · OpenAI-compatible gateway**

WorkBuddy Manager provides QR onboarding, scheduled check-ins and keep-alives, per-group keys, IP and model allowlists, request logs and usage statistics. This repository maintains both the web console and its paired `workbuddy2api` server. The [release package](https://github.com/ithtelab/workbuddy-manager/releases/latest) includes the server source under the MIT license. See the [deployment guide](deploy/README.md#〇上游源码从哪来随发布包分发) for installation and migration.

![Next.js](https://img.shields.io/badge/Next.js-15-000000?logo=nextdotjs&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-22c55e)

[![Release](https://img.shields.io/github/v/release/ithtelab/workbuddy-manager?color=22c55e&label=Release)](https://github.com/ithtelab/workbuddy-manager/releases)
[![Changelog](https://img.shields.io/badge/Changelog-CHANGELOG-blue)](CHANGELOG.md)
[![Issues](https://img.shields.io/github/issues/ithtelab/workbuddy-manager?color=f59e0b&label=Issues)](https://github.com/ithtelab/workbuddy-manager/issues)
[![Stars](https://img.shields.io/github/stars/ithtelab/workbuddy-manager?color=f5c542&label=Stars)](https://github.com/ithtelab/workbuddy-manager)

**English** · [简体中文](README.md) ｜ Documented and discussed in the [LINUX DO](https://linux.do) community

<p align="center">
  <strong>⚠️ Intended use:</strong> this project is only for managing accounts that <strong>you or your family members have voluntarily authorized</strong>. Bulk registration, account trading, registration-on-behalf, SMS-code farming, account theft, bypassing platform risk controls, resale, or any for-profit use are prohibited. By using this project you agree to the <a href="#intended-use--disclaimer">full disclaimer</a>.
</p>

<img src="docs/images/sponsor-slot.svg" alt="Sponsor slot available" width="100%" />

**Sponsor slot available**: put your product at the top of this README, in front of WorkBuddy / CodeBuddy users. For rates and placement, email [ithtelab@gmail.com](mailto:ithtelab@gmail.com) with “Sponsor” in the subject.

<img src="docs/images/dashboard.png" alt="WorkBuddy Manager dashboard" width="100%" />

**Interface preview**

</div>

<p align="center">
  Repository: <a href="https://github.com/ithtelab/workbuddy-manager">github.com/ithtelab/workbuddy-manager</a> — we just passed <strong>2k stars</strong>; thank you to everyone who starred, filed an issue or sent a PR.
  If this project is useful to you, a <a href="https://github.com/ithtelab/workbuddy-manager">star</a> is a real show of support.
</p>

---

## What is this

`workbuddy2api` (its original repository has been deleted by its author) wraps a Tencent CodeBuddy
account pool into an OpenAI-compatible API (written in Go). Its capabilities are complete,
but they are command-line only: adding an account means running a script, checking status
means `curl /status`, and handing out API keys has no interface at all.

This project fills that gap — a web console you can safely run on the public internet:

| What you used to do | What you do now |
|---|---|
| Run `login.sh` on the server to scan a QR code | Click "Add account", scan, and it is checked in and managed automatically |
| `curl /status` to see which account is down | Dashboard shows health, cooldown and token expiry in real time |
| Hand-edit `config.json` for check-in / concurrency | Visual settings with toggles and number inputs |
| Every downstream client shares one global key | Issue multiple keys, each with its own quota, IP and model allowlist |
| No idea who consumed how much | Every call is logged: model, tokens, latency, source IP |
| No IP protection at all | Inbound allow/deny lists plus per-key IP limits and allowlists |

> **Not a single line of workbuddy2api is modified.** Account rotation, concurrency and
> circuit breaking stay its job; this project is a separate console and gateway.

**How this relates to workbuddy2api**: this project is the **visual companion** to it —
it makes a capable upstream gateway visible and manageable. The two fit together naturally:

- **The upstream provides the capabilities, the panel presents them**: account scheduling,
  token refresh and circuit breaking are workbuddy2api's job; the panel visualises those
  capabilities and adds the operational side — key distribution, IP control, usage stats
- **We learn from each other and evolve together**: when the upstream gains a capability
  this project follows, and operational needs discovered on the panel side feed back to the
  upstream. The upstream lists this project among its "community front-end panels", and we
  hope to make that ecosystem better together
- **The upstream stays focused on its core**: the panel does not ask the upstream to change
  code for it, so the upstream can stay lean

Contributions are welcome: both panel and upstream-source issues and ideas belong in
[this repository](https://github.com/ithtelab/workbuddy-manager/issues) — the original
upstream repo is gone, and its source is now maintained here.

---

## Highlights

### Accounts

- **QR onboarding** — Authorize with WeChat or QQ. Signing in again keeps the account’s assigned route. Retry a failed local save in the dialog while the authorization remains valid.
- **Session recovery** — The gateway and panel coordinate renewals and share retry delays. Late failures from a previous login do not count against a new one. Revoked sessions still require authorization.
- **Token monitoring** — expiry bars with warnings, one-click renewal, connectivity probe, manual check-in
- **Account groups** — several pools side by side; lists, check-in and keys stay per-group
- **Credits & expiry** — live balance, graded colouring, countdown for soon-to-expire credits
- **Official usage** — Check today, the last seven days or the current month on demand. The panel labels partial results from the first 100 records as a subtotal.
- **Credit reserve** — optionally reserve a balance per account. At or below that amount, only chat models with a verified zero multiplier can run. The final charge may exceed the reserve.
- **Single-account mode** — optionally use one account per region across models and sessions. Groups that share an endpoint but use separate account directories can enable it independently. The console shows the active account, cooldown and sign-in status. [Scope and handoff conditions](docs/features.md#账号管理)
- **Task history** — check-in / travel / activity / keep-alive results and credit flow, paged

### Gateway (`/v1`)

- **Claude Code web search** — supports standalone search requests and streaming results within the key’s assigned account group and region.
- **[Per-model system prompts](docs/model-prompts.md)** — append, replace or pass through the client's system prompt. Changes apply to new requests.

- **OpenAI compatible** — standard SDKs connect directly; streaming and non-streaming
- **Key distribution** — per-key realm, expiry, IP count, IP / model allowlists and quota
- **Client settings** — Administrators can export OpenCode and Claude Code JSON for each edition. Keep the output private because it includes the full key.
- **Model aliases** — map the names your downstream uses onto the real models
- **Model centre** — every usable model on one page: context, max output, thinking tiers
- **Image / video studio** — two studios inside the model centre: pick a model, write a prompt (optionally let a chat model optimise it first), then generate images or submit video tasks and poll their progress; spends real credits, admin only
- **Full audit trail** — key, IP, model, status, TTFB, billing and cache hits per call

### Visual settings

- **Scheduled tasks** — check-in / travel / activity / keep-alive, each with its own switch and time
- **Multiple upstreams** — configure several instances, each with its own address and `api_key`
- **Security** — inbound IP allow / deny lists (CIDR), audit log, separate session and API tokens
- **Updates & backup** — one-click update (checksum-verified), off-site PostgreSQL backup
- **Traces (call capture)** — replay the full context of every call; switch between client
  and gateway perspectives to see what the gateway rewrote, diff a turn against the previous
  one block by block, and export a single-file HTML
- **Five locales** — Simplified / Traditional Chinese, English, Japanese, Korean

The exhaustive list (with detail per item) lives in [the full feature list](docs/features.md).

---

## Screenshots

<img src="docs/images/accounts.png" alt="Accounts" width="100%" />

Accounts: group switcher, availability tiers, credits and expiry

<img src="docs/images/keys.png" alt="API keys" width="100%" />

Keys: realm, quota, IP and model allowlists

<img src="docs/images/stats.png" alt="Usage stats" width="100%" />

Usage: daily / hourly, failures and latency

<img src="docs/images/logs.png" alt="Request logs" width="100%" />

Request logs: model, status, TTFB and billing per call

<img src="docs/images/traces.png" alt="Traces (call capture)" width="100%" />

Traces: every turn of one agent task, with client name and version, context size and tool list

<details>
<summary><b>Client vs gateway perspective, and diff with the previous turn</b> (click to expand)</summary>

<img src="docs/images/traces-headers-client.png" alt="Client perspective: headers and body exactly as the client sent them" width="100%" />

Client perspective: headers and body **exactly as sent** by the client (credentials masked, first 6 characters kept)

<img src="docs/images/traces-headers-gateway.png" alt="Gateway perspective: what the gateway actually sent upstream" width="100%" />

Gateway perspective: what the gateway sent upstream after rewriting, with the rewritten fields listed on top

<img src="docs/images/traces-diff.png" alt="Diff against the previous turn" width="100%" />

Diff against the previous turn: added and changed messages, plus parameter, system-prompt and tool changes

</details>

More screenshots: [full gallery](docs/screenshots.md).

---

## Official download source

**Download from this repository's [Releases](https://github.com/ithtelab/workbuddy-manager/releases).** The current updater checks the file size and SHA-256 when GitHub supplies them. If it cannot compare the digest, check it against the release notes manually. Some releases also include a `.sig` file for older updaters. Keep integrity checks enabled. See [Package verification](docs/release-signing.md).

This project is open source under the MIT licence, and anyone may use, modify and redistribute it within that licence. Builds from other sources existing is expected; treat this repository's release notes and checksums as the reference.

---

## Quick start

You need a server that can run Docker (1 vCPU / 1 GB is enough to run; **source-based one-click updates build upstream locally, so 2 vCPU / 2 GB + SSD is recommended** — on smaller hosts prefer image-mode updates). Pick one:

**① Docker (run the container yourself)**

```bash
docker run -d --name workbuddy-manager -p 127.0.0.1:7864:7864 -v /opt/workbuddy-manager/data:/app/data ghcr.io/ithtelab/workbuddy-manager:latest
```

**② Linux server (systemd + Docker Compose)**

Install Bash, Python 3.11+ with venv and pip, Docker with Compose v2, curl, tar and sha256sum on a systemd host.
Run the entire block in Bash. It downloads the [latest stable release](https://github.com/ithtelab/workbuddy-manager/releases/latest),
checks its SHA-256 against GitHub’s asset digest, then extracts the package and runs its installer.
Downloading `install.sh` alone leaves out `upstream/` and the prebuilt web UI.

```bash
(
  set -euo pipefail
  docker compose version
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  cd "$tmp"
  repo=ithtelab/workbuddy-manager
  curl -qfsSL --proto '=https' "https://api.github.com/repos/$repo/releases/latest" -o release.json
  IFS=$' \r' read -r tag sha < <(python3 -I -c '
import json, re, sys
with open("release.json", encoding="utf-8") as f:
    release = json.load(f)
tag = release["tag_name"]
if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
    sys.exit("Invalid release tag")
assets = [a for a in release["assets"] if a["name"] == f"workbuddy-manager-{tag}.tar.gz"]
if len(assets) != 1:
    sys.exit("Expected one release archive")
digest = assets[0].get("digest") or ""
if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
    sys.exit("Missing or invalid SHA-256")
print(tag, digest[7:])
')
  name="workbuddy-manager-$tag"
  curl -qfsSL --proto '=https' "https://github.com/$repo/releases/download/$tag/$name.tar.gz" -o package.tar.gz
  printf '%s  package.tar.gz\n' "$sha" | sha256sum -c -
  tar -xzf package.tar.gz
  cd "$name"
  if [[ ! -f upstream/docker-compose.yml || ! -f web/out/index.html || ! -f deploy/install.sh ]]; then
    echo "Incomplete release" >&2
    exit 1
  fi
  if (( EUID == 0 )); then bash deploy/install.sh; else sudo bash deploy/install.sh; fi
)
```

The panel listens on `http://127.0.0.1:7864` on the server by default. Use an SSH tunnel or
an HTTPS reverse proxy for remote access. The installer displays the initial admin password.

**Desktop account switching is off by default.** The Accounts page hides the controls
and warnings until you opt in. Existing desktop paths and container mounts still work.
If you relied on automatic detection, run `bash deploy/enable-desktop-switch.sh` from
the project directory on the desktop host. Check the manager's read/write access to
the desktop auth directory, then restart the service or recreate the Compose container.
Add `--disable` to turn switching off. On Windows, use the installer checkbox or set
`WB_DESKTOP_CONFIG_DIR` to the desktop user's profile directory in `.env` for 5.13.1+
or `WB_DESKTOP_AUTH_DIR` to the legacy auth directory. Restart the manager after changes.

> The upstream source ships inside the release package, so a fresh install just works.
> Reverse proxy / HTTPS, port hardening, Windows (no Docker) and local development are
> covered in the [deployment guide](deploy/README.md) and
> [development notes](docs/development.md).

---

## Usage

Three steps in daily use: **onboard accounts → hand out keys → point your downstream at
`/v1`**. How each step works, client snippets (OpenAI SDK, cc-switch, …) and the FAQ live
in [the usage guide](docs/usage.md).

---

## API reference

| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/v1/chat/completions` | gateway key | OpenAI-compatible chat (streaming / non-streaming) |
| `POST` | `/v2/chat/completions` | gateway key | Same as above (v2 path) |
| `POST` | `/v1/responses` `/responses` | gateway key | OpenAI Responses API compatible (streaming / non-streaming) |
| `POST` | `/v1/messages` | gateway key | Anthropic Messages API compatible (Claude Code, etc.) |
| `POST` | `/v1/messages/count_tokens` | gateway key | Rough input-token estimate (by character count) |
| `POST` | `/v1/images/generations` | gateway key | Text-to-image generation |
| `POST` | `/v1/images/edits` | gateway key | Image editing (JSON / multipart) |
| `POST` | `/v1/videos` `/v1/videos/generations` | gateway key | Submit a video generation task |
| `POST` | `/v1/videos/tasks` | gateway key | Query a video task (POST form) |
| `GET` | `/v1/videos/{task_id}` | gateway key | Query a video task |
| `GET` | `/v1/videos/{task_id}/content` | gateway key | Stream the generated video |
| `GET` | `/v1/models` | gateway key | Model list (media models include `image_generation` / `video_generation`) |
| `GET` | `/v1/usage` | gateway key | Self-check for one key: used / remaining quota, expiry, model scope (reads panel records; makes no call) |
| `GET` | `/api/usage/token/` | gateway key | Balance protocol: remaining quota for the current key (new-api balance panels) |
| `GET` | `/api/status` | none | Public balance metadata: declares the unit only, never the amount |
| `GET` | `/api/upstream/status` | session | Upstream runtime status (moved from `/api/status`) |
| `GET` | `/healthz` | none | Liveness probe (includes upstream connectivity) |
| `GET` | `/api/me` | session | Current user |
| `POST` | `/api/login` `/api/logout` | none | Sign in / out |
| `GET` | `/api/accounts` | session | Account list |
| `GET` | `/api/accounts/credits-snapshot` | session / read-only token | Read-only snapshot of recorded credits (dashboards / reconciliation; never queries upstream) |
| `POST` | `/api/auth/start` `/api/auth/poll` | admin | QR authorisation flow |
| `POST` | `/api/accounts/{file}/checkin` `/test` `/refresh` | admin | Check-in / probe / refresh |
| `DELETE` | `/api/accounts/{file}` | admin | Delete an account |
| `GET/POST/PATCH/DELETE` | `/api/keys[/{id}]` | session / admin | Key management (handed to downstream callers) |
| `GET/POST/PATCH/DELETE` | `/api/upstreams[/{id}]` | session (admin) | Multiple upstream endpoints (a key bound to one = account-pool group); `POST /api/upstreams/{id}/probe` checks connectivity |
| `GET/POST/PATCH/DELETE` | `/api/tokens[/{id}]` | session (admin) | Admin API tokens (for scripts / CI, see [docs/api-tokens.md](docs/api-tokens.md)) |
| `GET` | `/api/logs` `/api/stats/*` | session | Logs and usage |
| `GET/POST/DELETE` | `/api/security/*` | session / admin | IP rules and audit |
| `GET/POST` | `/api/settings/*` | session / admin | Upstream config, model mapping |
| `GET/POST` | `/api/settings/pg-sync*` | session (admin) | PostgreSQL off-site backup: config / test / migrate / restore |

Admin API details are available at `/docs` (Swagger UI) when enabled.

---

## Security

- Keys are checked by hash and hidden by default. The panel logs key creation, revealing a key from the list and generating client settings. Account lists omit sign-in credentials.
- Inbound IP allow / deny lists (CIDR) plus per-key IP and model allowlists
- Every sensitive action is audited (who, when, what)
- One-click updates verify the published SHA-256 and file size before installing

Threat model and hardening notes: [security notes](docs/security-notes.md) and the
[security audit report](docs/SECURITY-AUDIT.md).

---

## Known limitations

- **Per-account egress routes**: the panel can bind a named HTTP/HTTPS proxy per account.
  Chat and upstream background tasks also require matching support in workbuddy2api;
  configuration and compatibility are covered in [account proxy routes](docs/account-proxy-routes.md).
- **Media generation cost varies by model and parameters**: image and video requests are
  billed from upstream `usage.credit`; video tasks may take several minutes. Only models
  advertised with `image_generation` / `video_generation` should be used with the media
  endpoints, and `supports_images` still means image input for chat models.
- Request and response **bodies are not stored by default** — only metadata (model, status, tokens,
  latency, source), to protect privacy. When you need to answer "why did
  the model say that", turn on capture under Traces in the dock: content stays on this machine,
  credentials are redacted first, and records expire on the retention window
  (see [request traces](docs/api-traffic-tap.md)).
- Usage is aggregated per day × key × model; hourly granularity would require extending the
  `usage_daily` table.

---

## More docs

- [Usage guide](docs/usage.md) — the three steps and client integrations
- [Full feature list](docs/features.md) — every feature in detail
- [Screenshot gallery](docs/screenshots.md) — all screenshots
- [Development & architecture](docs/development.md) — local dev, architecture, layout
- [Security notes](docs/security-notes.md) — threat model and hardening
- [Deployment guide](deploy/README.md) — reverse proxy, HTTPS, Windows, updates
- [Account proxy routes](docs/account-proxy-routes.md) — per-account egress
- [API tokens](docs/api-tokens.md) — read-only tokens and scopes
- [Request traces](docs/api-traffic-tap.md) — replay the full context of every call
- [Web search passthrough](docs/web-search-passthrough.md) — `/v1/tools/search` usage and upstream patch requirement
- [Image context budget](docs/image-budget.md) — screenshot compression, retention rules and optional dependencies
- [Page watchdog](docs/watchdog.md) — upstream page change detection, LLM triage, email / QQ alerts
- [QQ notifications & open API](docs/qq-bot.md) — AstrBot integration, UMO, bot control boundaries

---

## Changelog & feedback

- **Changelog**: [CHANGELOG.md](CHANGELOG.md) — additions, fixes and changes per version
- **Releases**: [Releases](https://github.com/ithtelab/workbuddy-manager/releases) — each
  version ships a deployable `.tar.gz` / `.zip` (with the built frontend); unpack and run
  `sudo bash deploy/install.sh`
- **Feedback**: [report a bug](https://github.com/ithtelab/workbuddy-manager/issues/new?template=bug_report.yml) ·
  [request a feature](https://github.com/ithtelab/workbuddy-manager/issues/new?template=feature_request.yml)

> Please include the version and error logs, and **remove any keys or tokens first**.
> For issues with the upstream workbuddy2api itself, use
> [this repository](https://github.com/ithtelab/workbuddy-manager/issues) — the upstream
> source ships with our releases.

### Release process

Maintainers only need to push a tag:

```bash
git tag v1.0.1 && git push origin v1.0.1
```

CI builds the frontend, packages the artifacts, extracts the matching CHANGELOG section as
release notes, and creates a Release with the archives attached.

---

## Related projects

- [**sanguine886/workbuddy-sdk**](https://github.com/sanguine886/workbuddy-sdk) (Go, MIT) —
  a community-maintained Go client library covering both of this project's API surfaces:
  the control plane `/api/*` (accounts, keys, stats, logs, security, settings, users,
  updates) and the data plane `/v1/*` (Chat Completions / Responses / Anthropic
  Messages / Models). Handy for Go tooling — `go get` it instead of wiring HTTP and
  session auth by hand.

> A community project with **no code dependency on this repository**; please report
> issues to [its tracker](https://github.com/sanguine886/workbuddy-sdk/issues).

---

## Credits

- [**LINUX DO**](https://linux.do) — the community where this project is published and discussed
- [**linux-do/cdk**](https://github.com/linux-do/cdk) (MIT) — design tokens and floating
  dock component; this project's UI follows its visual language
- **Sliverkiss/workbuddy2api** — the original account pool and OpenAI-compatible proxy.
  Our releases include the paired server source with the original copyright notice and MIT license.
- [**lbjlaq/Antigravity-Manager**](https://github.com/lbjlaq/Antigravity-Manager) — feature
  reference for the console

---

## Intended use & disclaimer

**This project exists to help individuals manage accounts they or their family members have voluntarily authorized. It is not designed for bulk operations or commercial gain.**

Permitted use:

- Managing Tencent CodeBuddy accounts that you own or that your family members have explicitly authorized you to manage;
- Learning, research and personal use on your own devices or private network.

Prohibited use:

- Bulk registration, registration-on-behalf, SMS-code farming, or buying, selling, renting or trading accounts;
- Account theft, credential stuffing, or bypassing identity verification, risk controls, regional restrictions or other platform security mechanisms;
- Charging for, reselling, lead-generating with, or otherwise monetizing this project or any derived service;
- Any use that violates Tencent's terms of service, applicable laws, or the rights of others.

You are responsible for confirming that your account authorization and use are lawful. Any account ban, data loss, service interruption or legal liability caused by abuse, misuse or violation of these boundaries is the user's responsibility; the authors and contributors are not responsible for your actions and provide no warranty of any kind.

This project is not affiliated with or endorsed by Tencent or CodeBuddy. Related trademarks belong to their respective owners. The project is provided "as is" under the [MIT](LICENSE) license.

---

## License

[MIT](LICENSE)
