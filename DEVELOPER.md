# Developer Handbook for AI Agents

## Introduction

This repository is a Django-based Telegram bot called **Petrovich**. It is not a small demo app and not a generic starter template: it is a long-lived, feature-rich bot with production-coupled behavior, multiple external integrations, persistent bot state, and a lot of user-facing functionality implemented as commands.

If you are a new AI agent working in this codebase, optimize for **safe navigation first, small changes second, speed third**.

At a high level, the system works like this:

1. Django exposes webhook endpoints for Telegram and GitHub; Telegram can also be consumed by a local long-polling management command for debug.
2. Incoming Telegram updates are converted into an internal `Event` object.
3. The bot routes that event to a command from the command registry.
4. Commands build one or more `ResponseMessageItem` objects.
5. `TgBot` sends those responses back through the Telegram Bot API.

This project is heavily centered on:

- Telegram chat interactions
- a command-based architecture
- GPT integrations
- media downloading / reposting
- reminders and scheduled tasks
- meme storage / inline search
- GitHub issue/comment automation
- some host-specific operational automation such as Minecraft service control

The code and user-facing strings are predominantly **Russian**, and several operational assumptions are clearly tailored to the maintainer's own infrastructure.

## What this handbook is for

This file is written for **AI agents** that need to:

- understand the repo quickly
- find the right place to make changes
- avoid breaking production-coupled behavior
- choose safe validation steps
- avoid “cleanup” edits that would silently change infrastructure assumptions

Use this document as the first orientation pass before editing code.

---

## Project identity and purpose

- **Project name:** `petrovich`
- **Type:** Django application / Telegram bot
- **Primary interface:** Telegram webhook bot
- **Secondary interface:** GitHub webhook receiver
- **Repository:** `https://github.com/Xoma163/petrovich`
- **README signal:** the bot is linked publicly from the README and an external wiki is referenced there

Based on the codebase, this is a **personal/community utility bot** rather than a generic product platform. It contains broad feature coverage in one repo, including:

- conversational GPT commands
- voice recognition
- social-media/media downloading
- reminders and scheduled commands
- meme and inline meme flows
- games
- issue reporting into GitHub
- admin/moderation utilities
- Minecraft server control

## Tech stack

- **Language:** Python `>=3.14`
- **Framework:** Django `>=6.0.8,<6.1` (security updates stay on the 6.0 release line)
- **Database:** PostgreSQL
- **Cache / ephemeral state:** Redis via `django-redis`
- **Deployment shape:** gunicorn + nginx + systemd-oriented Linux deployment; local debug can use Docker Compose for PostgreSQL and Redis
- **Dependency manager in active use:** `uv` (`uv.lock`; deployment exports the lock and runs hash-checked `uv pip sync`)
- **Notable libraries/integrations:**
  - Telegram Bot API integration
  - `yt-dlp`
  - `yandex-music`
  - `selenium`
  - `pydub`
  - standalone Faster Whisper HTTP service for CPU voice transcription (not loaded in the bot process)
  - `pillow`
  - `sentry-sdk`
  - `python-json-logger`
  - OpenAI-compatible GPT provider implementations

## Runtime assumptions

The application expects all of the following to exist:

- PostgreSQL
- Redis
- `.env`
- Telegram bot credentials
- Sentry DSN
- GitHub App installation and private key for outbound issue automation
- ImgBB key for image upload in GitHub issue/comment flows
- Fernet secret for encrypted stored GPT keys

`ALLOWED_HOSTS` is configurable through `.env` as a comma-separated list. The application always appends `127.0.0.1` and `localhost` so Telegram webhooks and same-host dashboards can call `http://127.0.0.1:10010/...` without depending on the public domain.

Gunicorn also reads `.env` directly and takes its bind settings from `GUNICORN_BIND_ADDRESS`
and `GUNICORN_BIND_PORT` (defaults: `127.0.0.1` and `10010`).

Important: the code strongly suggests a **local Telegram Bot API server mode** and some **hardcoded LAN IP** assumptions.

Current hardcoded operational endpoints discovered in code:

- local Telegram Bot API server: `192.168.1.10:11060`
- Django debug/app port assumption: `10010`
- Qwen/llama.cpp-compatible servers. `QWEN_API_BASE_URLS`

---

## Top-level repository map

### Root

- `manage.py` — Django CLI entrypoint; `runserver` also clears some cached action keys
- `pyproject.toml` — project metadata and Python dependencies
- `uv.lock` — locked dependency graph
- `config/setup/sync_dependencies.sh` — shared lock-only, hash-checked installation for setup and production updates
- `README.md` — very short overview and external wiki pointer
- `DEVELOPER.md` — this handbook
- `update_production.sh` — production update script
- `pg_backup.sh` — PostgreSQL backup helper
- `docker-compose.yml` — loopback-only local PostgreSQL/Redis services for debugging

### Application code

- `apps/bot/` — bot platform models, webhook views, event/message abstractions, Telegram bot implementation
- `apps/commands/` — the actual feature set exposed as commands
- `apps/connectors/` — external APIs and parsers
- `apps/shared/` — shared models, exceptions, utils, mixins, management commands
- `petrovich/` — Django project package (`settings.py`, `urls.py`, `wsgi.py`, etc.)

### Infra / operational

- `config/setup/` — machine/bootstrap setup script
- `config/gunicorn/` — gunicorn configuration
- Production updates are run with `update_production.sh`; no GitHub Actions workflow is currently checked in
- `secrets/` — committed example env file; real env expected outside git

### Runtime / generated directories

- `media/` — uploaded/generated media
- `staticfiles/` — static assets checked into repo
- `logs/` — app logs
- `templates/` — Django template directory

---

## Read these files first

If you need to understand the system quickly, read in this order:

1. `petrovich/settings.py`
2. `petrovich/urls.py`
3. `apps/bot/views.py`
4. `apps/bot/core/bot/bot.py`
5. `apps/bot/core/bot/telegram/tg_bot.py`
6. `apps/bot/core/event/event.py`
7. `apps/bot/core/event/telegram/tg_event.py`
8. `apps/commands/command.py`
9. `apps/commands/registry.py`
10. then the specific feature area you are changing

For feature-heavy areas:

- GPT: `apps/commands/gpt/`
- Media: `apps/commands/media_command/`
- Reminders: `apps/commands/notifies/`
- Memes: `apps/commands/meme/`
- Utility / image-generation commands: `apps/commands/other/`, shared helpers in `apps/shared/utils/`
- GitHub automation: `apps/commands/other/commands/issue.py`, `apps/commands/other/commands/service/github_reply.py`, `apps/bot/views.py`

---

## Request flow and architecture

## 1. HTTP ingress

Only a very small set of routes is exposed:

- `/admin/`
- `/healthcheck`
- `/bot/tg-webhook`
- `/bot/github`

Relevant files:

- `petrovich/urls.py`
- `apps/bot/urls.py`
- `apps/bot/views.py`

### Telegram ingress

`TelegramView`:

- validates the Telegram webhook secret header if configured
- parses request JSON
- creates `TgBot()`
- hands the raw update to `TgBot.parse()`

`TgBot.parse()` then starts a new thread and calls `handle_event()`.
That worker explicitly closes Django DB connections before reuse and again when the thread exits; if you add more ad-hoc bot threads that touch ORM state, preserve the same cleanup pattern or PostgreSQL connection slots can be exhausted.

`ChatActionSender` acquires a non-blocking Redis lease per chat, independent of media download locks.
Only the owner starts the refresh thread and releases the lease. Nested attachment helpers and
disabled senders must not clear an outer sender's indicator. The worker refreshes every 4 seconds;
its 15-second lease expires if the process dies. Use a fresh lock per acquisition and share its
token only with that worker (`thread_local=False`).

For local debugging without exposing a webhook, `python manage.py poll_tg` runs Telegram `getUpdates` polling through the same `TgBot.parse()` path. Use `--drop-webhook` when Telegram still has a webhook configured; add `--drop-pending-updates` only when old queued updates should be discarded.

### GitHub ingress

`GithubView` handles issue/comment/label lifecycle webhooks and sends Telegram notifications back to users. This means GitHub automation is not isolated to a connector layer; webhook behavior directly affects user messaging.

## 2. Internal event model

Telegram updates are normalized into `TgEvent`, which extends the generic `Event` abstraction.

Key responsibilities of `TgEvent`:

- detect update type
- normalize message text
- determine sender/chat context
- parse callback payloads
- parse attachments
- parse reply/forward context
- attach topic/thread metadata
- decide whether the bot should respond

Important behavior:

- reply/forward chains matter
- callback button payloads matter
- inline mode exists
- forwarded messages from chats are often intentionally ignored
- message data is cached into Redis for later reply-chain reconstruction

Telegram document `mime_type` is optional. `DocumentAttachment.mime_type` always contains a
`DocumentMimeType` object, whose `type` is `None` for missing or empty metadata, including replied-to
documents. Its shared `_check_value()` returns false for unknown MIME types, so consumers can
inspect MIME properties without separate null checks. Existing `.txt`/`.html` text-reading
fallbacks still work without MIME metadata; unknown-MIME files are not sent as OpenAI file inputs.
Audio parsing also accepts absent MIME metadata. `Bot.handle_event()` captures the
event's log filter even when setup raises, so setup errors remain visible in the chat-scoped `/логи`
command instead of appearing only in the raw log files.

## 3. Routing

`Bot.handle_event()` is the central high-level execution pipeline:

- `event.setup_event()`
- `event.need_a_response()`
- `bot.route(event)`
- exception handling and user-friendly error responses
- structured logging
- response sending

`Bot.route()` uses the command registry from `apps/commands/registry.py`.

There are two routing modes:

- **normal commands** via `registry_commands`
- **implicit/extra acceptance** via `registry_accept_extra_commands`

That second path is important: some commands react even when the user did not explicitly type the command name.

Examples:

- media links can trigger media processing automatically
- voice recognition/media features may react to attachments or message shape

`Bot.route()` checks `TRUSTED` before dispatching an automatically selected `event.command` because this
path skips the normal command registry. Missing or untrusted senders are ignored without a chat reply.
Explicit commands still go through `CheckTrustedRole` and its access-request button.

## 4. Command abstraction

All user-facing features are implemented as command classes derived from `Command` or `AcceptExtraCommand`.

The base class handles:

- command name matching
- role/access enforcement
- PM vs chat restrictions
- forwarded-message requirements
- argument validation
- integer arg parsing
- attachment requirements
- mention/no-mention logic
- help-button creation

This means command behavior is defined not only by `start()`, but also by class attributes such as:

- `name`
- `names`
- `priority`
- `access`
- `pm`
- `conversation`
- `args`
- `attachments`
- `mentioned`
- `non_mentioned`

When changing any command, inspect both:

- its `accept()` logic
- its `start()` logic
- its declarative guardrails in class attributes

## 5. Response model

Commands usually return `ResponseMessage` containing one or more `ResponseMessageItem` objects.

`TgBot` is responsible for:

- choosing Telegram API methods
- formatting text and markup
- chunking long messages
- handling media groups
- editing messages
- retrying around some Telegram API errors
- deleting original messages in some flows

If your change touches output behavior, you may need to trace through:

- `apps/bot/core/messages/`
- `apps/bot/core/bot/telegram/tg_bot.py`

---

## Main subsystems

## Bot/platform core: `apps/bot/`

This is the framework layer of the app.

Important areas:

- `views.py` — webhook entrypoints
- `models.py` — users, chats, roles, profile settings, chat settings
- `core/bot/` — generic and Telegram bot implementations
- `core/event/` — normalized event model
- `core/messages/` — messages, attachments, formatting, parse modes
- `tests/` — currently minimal message parsing tests

Core domain entities in `apps/bot/models.py`:

- `Profile` — main person identity and roles
- `User` — platform-specific user identity (e.g. Telegram account)
- `Chat` — chat/conversation record
- `Role` — permission model
- `ProfileSettings` / `ChatSettings` — bot behavior toggles

Profile lookup by name also searches Telegram usernames through `User.nickname`; both `username` and `@username`
forms are accepted. The moderator `/роль список` command lists the roles manageable by the current sender;
administrators can additionally manage the moderator and Hermes roles. A numeric user argument is resolved through the
separate `get_profile_by_tg_id()` lookup and therefore accepts Telegram IDs.

Telegram-facing display fields on bot identities (`Profile.name`, `Profile.surname`,
`Profile.nickname_real`, `User.nickname`, `Chat.name`, `Bot.name`) are sized for long platform-provided
names and should remain at 255 characters unless a platform-specific limit is deliberately rechecked.

## Commands: `apps/commands/`

This is the feature layer.

Feature groups:

- `games/` — Petrovich game and Wordle
- `gpt/` — ChatGPT/Hermes commands, internal Qwen API for voice punctuation, models, presets, keys, stats, preprompts
- `media_command/` — URL-driven media extraction/download/caching/reposting
- `meme/` — meme storage, approval, inline meme search
- `notifies/` — reminders and delayed command execution
- `other/` — utility, moderation, profile, settings, issue filing, Minecraft, stats, etc.

`apps/commands/registry.py` is the authoritative command list.

If you add a command but forget the registry, it will not run.

`apps/commands/other/commands/service/check_trusted_role.py` is a high-priority global access barrier:
non-`TRUSTED` users receive the access-denied message before ordinary commands run. That barrier also owns
the inline access request flow: users can press “Запросить доступ”, the admin receives approve/reject buttons
in PM with the originating chat/thread encoded in callback data, and approving adds the `TRUSTED` role to the
requesting profile before notifying that original chat/thread.
Telegram callback data is capped at 64 bytes; `TgBot.get_button()` serializes callback JSON without spaces, and
access approval callbacks intentionally use very short command/key names to stay under that limit.

## GPT subsystem: `apps/commands/gpt/`

This is one of the most complex parts of the repo.

What it does:

- text completions
- vision flows
- image generation
- voice recognition; `/голосовое` / `/голос` uses the standalone Whisper HTTP API with the `large-v3-turbo` model
  (CPU/int8). The bot no longer loads Whisper or depends on its inference libraries. The previous ChatGPT
  implementation remains in `process_voice_gpt()` as unused reserve code, not an automatic fallback.
  The bot asks Qwen to restore punctuation after transcription; if Qwen is not
  configured or unavailable, the raw local transcription is returned unchanged. Transcriptions that exceed the
  regular 4096-character Telegram message limit use Bot API rich text up to its 32768-character limit; only larger
  results fall back to an HTML document
- provider-specific key storage
- per-user provider settings
- per-user presets/preprompts
- usage and cost accounting
- optional streaming behavior
- Telegram Bot API 10.1 rich-message output for GPT text/vision replies
- reply-chain conversation continuation

Important concepts:

- provider models are stored in the database
- saving any GPT model with `is_default=True` atomically clears the previous default of the same concrete model
  type and provider; the provider row is locked so concurrent admin saves cannot leave multiple defaults
- user API keys are encrypted with Fernet
- GPT conversation history is reconstructed from cached Telegram messages in Redis
- some GPT provider implementations are OpenAI-compatible, but not all are remote SaaS-only
- Qwen/llama.cpp server discovery uses `QWEN_API_BASE_URLS`, a comma-separated list of base URLs;
  local debugging can point it at a locally reachable tunnel/proxy while production can keep LAN hosts

The production OpenAI catalog (`Provider.name="chatgpt"`) includes `gpt-6.1-sol`, `gpt-6.1-terra`,
and `gpt-6-luna` in both `CompletionsModel` and `VisionModel` following issue #1118. These were added
directly through the ORM, not seeded by a migration; existing rows and defaults were preserved.
Prices use OpenAI's Standard short-context rates, checked against
https://developers.openai.com/api/docs/pricing on 2026-11-03 (Samara time).
On 2026-12-14, both local and production `chatgpt` text and vision catalogs were restricted to GPT-6
via the ORM, with `gpt-6.2-sol` as the default for both. Removed selections in profiles and presets
now follow the default; explicit GPT-6 selections were preserved. The seven models are `gpt-6-luna`,
`gpt-6-astra`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6.2-sol`, `gpt-6.2-astra`, and `gpt-6.3-astra`.
Image generation, voice recognition and other providers have separate catalogs. For new API keys,
`GPTKeyMixin` passes the provider's current default `CompletionsModel` to `check_key()`, not the
user's selected model. Without a default the command reports a configuration error before sending
a request or storing the key.
The current cost schema does not represent cache-write rates or long-context surcharges.
The existing `_set_gpt_5_payload()` guard only applies reasoning, verbosity, and web-search settings
to names containing `gpt-5`; GPT-6 models currently use API defaults without those overrides.
Adding catalog rows does not verify access for each user's API key.

Active chat providers:

- OpenAI / ChatGPT
- Hermes Agent's OpenAI-compatible API server (`/hermes` requires the dedicated `HERMES` role)

Qwen remains an internal API client for punctuation restoration after Whisper transcription, using
`QWEN_API_BASE_URLS` and the default Qwen `CompletionsModel` in the database. It has no chat command
or provider wrapper. `/qwen`, `/grok`, and `/gwtf` have been removed.
Migration `0008` removes Grok from provider choices without deleting existing provider rows,
models, encrypted keys, presets, or usage history. Historical migrations remain unchanged.
On 2026-12-14, the obsolete `grok` and `claude` provider rows and their dependent data were
removed separately via the ORM from both production and local databases. The remaining providers
are `chatgpt`, `hermes`, and `qwen`. `Provider.name` is a string, not a PostgreSQL enum.
Each host has a verified `grok-claude.json.fernet` backup under the application user's
`~/petrovich-retired-20261214-*/` directory. It contains a Django JSON fixture encrypted with
that environment's `FERNET_SECRET_KEY`. Preserve the corresponding key for recovery.

Chat history summaries use `/gpt wtf [prompt] [N=50]`; a trailing integer is also accepted.
Without a prompt, the bot summarizes the conversation. A replied-to/forwarded message selects the
history boundary instead of N, preserving the previous message-ID window behavior. The standalone
`/wtf` command and its `/саммари` and `/суммаризируй` aliases have been removed. The subcommand
uses the current GPT instance, API key check, selected model, preprompt, and usage accounting.
Explicit `wtf` takes priority over photo analysis and reply-chain continuation. The internal `_wtf`
callback remains separate: voice-transcription “Саммари” buttons still summarize the transcription,
not the chat history.

`/hermes` reuses GPT reply-chain history and sends non-streaming chat completions to
`HERMES_API_BASE_URL` (including `/v1`) with `HERMES_API_KEY` as a bearer token. `/hermes` also
passes Telegram photos (including captions and replied-to photos) as OpenAI-compatible `image_url`
parts in that same completions request; it uses the existing completions model, not a separate
`VisionModel` or vision endpoint. Image analysis requires a Hermes backend configured for vision.
Migration `0007` creates the provider and a default `hermes-agent` completions model; the alias can be adjusted in
the Django admin if the gateway uses a different model route. The seeded token prices are zero
placeholders, not a claim that Hermes's upstream model is free; update the model prices before
relying on usage cost statistics. Unlike Qwen, this gateway executes agent tools on its host:
keep the API private and grant the `HERMES` role only to users trusted with those tools.
Only administrators can grant or revoke it with `/роли добавить <user> hermes` and
`/роли удалить <user> hermes`; `гермес` is also accepted as the role name. The global
`TRUSTED` barrier still applies independently. Bot migration `0003` creates the role and grants
it to existing administrators to preserve access; new administrators need an explicit Hermes grant.
The Hermes gateway embeds locally generated images into chat completion text as Markdown
`![image](data:image/...;base64,...)` (up to 5 MiB per image). `HermesCommand.get_completions_rmi()`
extracts and verifies supported images, converts GIF/WebP to JPEG for Telegram, and sends them as
photo attachments with the remaining text as the caption. Do not route this image-bearing text
through the generic GPT long-text-to-HTML fallback before extracting the inline media.
The Hermes API adapter also prepends a system instruction asking the agent to use
`image_generate` for image requests rather than replying with ASCII art or an invented URL;
this is guidance, not a guarantee that every upstream model will call the tool.
The Hermes dashboard (port 9119 in its container) is not this API: the gateway's API server
defaults to port 8642 inside the container and binds container loopback by default. If using
Docker port mapping, configure the Hermes API server to bind `0.0.0.0` inside the container but
publish its port only on host loopback (or use a private container network), and point
`HERMES_API_BASE_URL` at an address reachable by the Petrovich process. On the
current production host, the Hermes Compose file at `/opt/services/hermes-agent/compose.yaml`
binds the gateway on container `0.0.0.0:8642` and publishes it on host
`127.0.0.1:11101` and LAN `192.168.1.10:11101` (not on other host interfaces);
local development can use `http://192.168.1.10:11101/v1` without SSH forwarding.
The Hermes dashboard remains on port 11100. The
API key must match the Hermes gateway's `API_SERVER_KEY`; do not put it in the repository.
The production Petrovich `.env` at `/opt/projects/petrovich/.env` already contains the
Hermes API URL and key and is restricted to mode `0600`; do not copy Hermes's full `.env`
into Petrovich or expose the key in logs. Deploying the command code and running migration
`0007` are separate steps from configuring these environment variables.

OpenAI image-generation requests omit the deprecated `response_format` parameter for every model family. The
response parser accepts both GPT Image base64 payloads and DALL-E URL payloads, downloading the latter before
constructing the bot attachment.
OpenAI quota errors can use either `insufficient_quota` or `credit_balance_exhausted`; both are mapped to the same
user-facing balance warning rather than the generic OpenAI API error.
For stored keys, `expired_secret_key` tells the user to replace the expired key via `/gpt ключ` in a private chat.
Each `ImageDrawModel` row now represents one API model rather than one size/quality combination. `width`, `height`,
and `quality` are the defaults; `supported_sizes` and `supported_qualities` validate per-request overrides. The
`0005_normalize_image_draw_models` migration consolidates legacy variants and repoints profile and preset foreign
keys before enforcing uniqueness by provider and model name.
GPT model selection uses one shared set/reset path for completions, vision, image generation, and voice recognition.
Lookups are scoped to the active provider, and each model list compares its rows with the matching profile field when
displaying the `выбрано` marker; supported model types with no configured rows are shown as empty instead of failing.
Image editing is not part of the GPT subsystem: migration `0006` removes `ImageEditModel` and its profile/preset
references, and provider APIs expose image generation only.
For GPT Image responses, generation cost is calculated from the API's actual text-input, image-input, and
image-output token usage and the per-million rates stored on the model. `image_cost` remains only as a nullable
fallback for legacy providers whose image endpoint does not report token usage.
Users can select `low`, `medium`, `high`/`hd`, `xhigh`, or `max` quality and square, landscape, or portrait output
with command keys; unsupported combinations produce a warning, and image count must be between 1 and 10.

High-risk files:

- `apps/commands/gpt/commands_utils/gpt/gpt_abstract.py`
- `apps/commands/gpt/models.py`
- provider API files in `apps/commands/gpt/api/providers/`

GPT text and vision responses are prepared as both Telegram MarkdownV2 text and Bot API 10.1
`InputRichMessage` markdown. `TgBot.send_message()` and `send_message_draft()` prefer
`sendRichMessage` / `sendRichMessageDraft` when `ResponseMessageItem.rich_markdown` is set. This assumes
the local Telegram Bot API server supports Bot API 10.1 or newer.

The user-facing `/markdown` command (alias `/md`) reuses that rich-message path directly: it removes the
command token from the original message text and sends the remaining user input as `rich_markdown` so
users can ask the bot to render arbitrary Markdown-formatted text.

## Media subsystem: `apps/commands/media_command/`

This is another large, integration-heavy area.

What it does:

- detects media URLs in user messages
- extracts Instagram posts with `yt-dlp` first, then Requests on extraction failure or unusable
  metadata. Neither route launches Selenium or uses an Instagram account. Normalize `/reel/` and
  `/reels/` to `/reel/`, and `/p/` and `/tv/` to `/p/`, dropping query parameters and fragments.
  `/share/` tokens are not shortcodes: resolve them first with Requests, then pass the Instagram
  post target to the normal flow. If the share URL serves HTML directly, parse that page instead.
- `_InstagramPostIE` preserves the original product via `InstagramIE._extract_product()` because
  normalized video metadata loses Reel markers, carousel counts and photo/video distinctions.
  Keep `ignore_no_formats_error` for photos. Recheck this internal hook when updating `yt-dlp`.
  Both paths use the same validation: match the shortcode, keep complete HTTPS attachments in order,
  never substitute a video cover for a missing video, and omit captions only for Reels, including
  Reels linked via `/p/`.
- public Instagram Highlights (`/stories/highlights/<id>/`) use the same metadata routes.
  `_InstagramHighlightsIE` captures `reels["highlight:<id>"]` via `InstagramStoryIE._download_json()`
  before `yt-dlp` filters photos out of its video playlist. Recheck this hook on upgrades. The
  Requests fallback finds the matching collection in page JSON. Reject incomplete collections
  rather than reporting partial counts. For Highlights, return a `summary_only` response with
  photo and video counts. Keep the original message and never download or repost the attachments.
  Ordinary 24-hour Stories remain unsupported without login.
- the Requests fallback searches `xdt_api__v1__...`, `xig_polaris_media` and
  `xig_logged_out_reels_feed` in nested page JSON. Match the requested Reel rather than a recommendation.
  Do not follow arbitrary redirects. Retry timeouts only (four attempts per page, five-second socket
  timeout); report login redirects, age gates, `gating_ruling` and rate limits without retrying.
  Search for `media_fallback service=instagram`. Successful primary extraction logs `route=yt_dlp`.
  A `/share/` page serving HTML directly is a normal `INFO` route, not a failed extraction.
  These records describe metadata routing, not CDN downloads or Telegram delivery.
- chooses a service implementation by hostname
- downloads or extracts content
- may cache downloaded videos
- may convert video to audio
- may persist content to disk for admins
- reposts content back into Telegram
- may delete the original user message after successful repost

Use `apps/shared/utils/media_logging.py::log_media_fallback()` immediately before switching to an
alternative after failure, not on every retry or successful first choice. One `ERROR` record reaches
both `logs/debug.log` and `logs/error.log`, even if the fallback later succeeds. Search for
`media_fallback service=<name>` (`instagram`, `tiktok`, `boosty`, `twitch_clips`, `twitter`,
`youtube`, `pinterest`). This reports the failed primary step, not the result of Telegram delivery.
`stage`, `source`, `target`, `kind` and `reason` identify the transition. `error` lists exception
types, `detail` is a recognized error category, `http_status` is the HTTP code, `site` is the
failure function and line, `attempt` counts alternatives and `elapsed_ms` is the measured time
when available. `-` means unavailable. Use fixed labels only: never pass exception text, URLs,
post IDs, cookies, headers or payloads. Do not use `exc_info` for these events.
The `/медиа` scope supplies the existing `log_filter` for `/логи`; propagate that context when
submitting photo downloads to worker threads. A direct parser call outside that scope has no filter.

Attachment HTTP downloads retry transient Requests failures, including truncated responses reported as
`ChunkedEncodingError`, before surfacing an error. This applies to Instagram CDN video downloads and other direct
attachment URLs.
The shared `Downloader` checks HTTP status for direct downloads, parallel-download HEAD requests, and each chunk.
HTTP error bodies are never returned as downloaded media. This prevents TikTok CDN `403 Access Denied` HTML
responses from being uploaded as tiny, unplayable MP4 files. The existing attachment retry wrapper also retries
these HTTP errors; TikTok downloads occur inside the media command's transport-error mapping scope.
TikTok also rejects empty downloads and HTML returned with a successful HTTP status before uploading or caching
the attachment; the user receives a retry-later warning instead of an invalid video file.
TikTok uses `TikTokIE._extract_web_data_and_status()` from `yt-dlp` without Selenium. Recheck this
internal method on upgrades: normal extraction discards carousel photos and returns only audio.
Resolve short links with Requests, following only recognized TikTok paths. For `/@user/photo/ID`
as well as `/@user/video/ID`, read the `/video/ID` page for the same author and verify the post ID.
When extraction fails or returns unusable data, log `media_fallback service=tiktok stage=metadata`
before reading `__UNIVERSAL_DATA_FOR_REHYDRATION__` via Requests. Both routes use the same
validation. Do not log URLs, cookies or exception text.
Known regional and login restrictions do not trigger retries.

For TikTok photo posts, download and validate all slides in `imagePost.images` order before sending
anything. Send the optional `music.playUrl` track as a separate audio message first, without a
caption. Missing, invalid or unreachable audio must not block photos. The next `ResponseMessageItem`
holds all photos and the source. Leave album and caption splitting to `TgBot`. Only delete the
original message after the photo response succeeds. Explicit `/медиа` requests, including replies,
ask for a post link on profile or homepage URLs. Ignore these links during automatic detection.
Do not raise `PSkipContinue` for explicit requests: it makes the router report an unknown command.
For intermittent TikTok CDN HTTP 403 responses, `TikTokService` first retries the same URL
without `tt_chain_token`, then reopens the post for fresh video URL, cookies, and headers
if that also gets 403 (up to three complete page/download attempts). On 2026-11-19, controlled
tests found that some signed URLs work only with the token and others work only without it;
one failing token value recurred across independent browser sessions. Akamai refused both
browser and Requests fetches for the failing cookie/URL pairs. For one failing URL, browser
`fetch` with credentials included returned 403, while `credentials: "omit"` returned the
complete MP4 with HTTP 206. Do not remove the token
unconditionally. The attachment's existing Requests retry still handles each cookie/URL
combination; this fallback is limited to HTTP 403 from the video download, not parser/page
errors or other HTTP statuses. Exhausted attempts retain the HTTP error for
`media_request_errors()` to translate. Search for `media_fallback service=tiktok stage=download`
to distinguish cookie retries, metadata refreshes, alternate image URLs and failed optional audio
from metadata fallback. A post with no music is not a download failure.

X/Twitter uses the installed `yt-dlp` Twitter extractor without Selenium (issue #1130).
Direct `tweet-result` requests started returning HTTP 403 for public posts in December 2026.
`Twitter._get_status()` calls the internal `TwitterIE._extract_status()` before video processing:
normal `extract_info()` drops photos, flattens line breaks and may follow a link in a text-only post.
Recheck this method when upgrading `yt-dlp`. Match the requested post ID, preserve attachment order
and use only the post's own media, including when the extractor returns syndication data.
`_TwitterLogger` recognizes the extractor's HTTP 429 syndication warning. Recheck that warning
on upgrades; do not forward other raw `yt-dlp` diagnostics.

Twitch Clips accepts `clips.twitch.tv` links (including embeds) and Twitch `/clip/<slug>` or
`/<channel>/clip/<slug>` links. Ignore channels, streams and VODs during automatic handling.
Preserve the case-sensitive slug, but pass only the canonical clip URL to `yt-dlp`. Match
`display_id` rather than the numeric `id`. Select the best direct HTTPS MP4, download it through
the normal video attachment and clear the signed URL before returning the attachment.
If extraction, metadata validation or download fails, log `media_fallback service=twitch_clips`
with a fixed reason before retrying once via `twitch-dl` at `source` quality. Do not log signed
URLs or exception text. Both routes require an MP4 `ftyp` header and preserve the original source
link in the Telegram caption.

Reddit media captions can contain Markdown links generated by the service; the media command now sends
those captions through `ResponseMessageItem.rich_markdown` / Telegram rich messages rather than
Telegram MarkdownV2. Other media captions still use HTML parse mode.
Media responses set `ResponseMessageItem.disable_web_page_preview=True`. The Telegram sender forwards
this flag to `sendMessage`, including separate text chunks after media albums or long captions;
other commands retain the default preview behavior. `sendRichMessage` has no link-preview option,
so Reddit rich-message payloads remain unchanged rather than receiving an unsupported parameter.

The trusted `/аудио` (`/аудиодорожка`) command extracts an AAC audio track from an uploaded
Telegram video. When the command is called as a reply to a video, the returned audio upload uses
the replied video's caption as the sanitized file name; videos without a usable caption still fall
back to `audiotrack.aac`.

Shared `yt-dlp` extraction/download helpers live in
`apps/shared/utils/video/yt_dlp_video_downloader.py`. VK Video and YouTube Video use that helper
from their parser modules. YouTube still keeps service-specific format selection, original-first audio
selection with explicit Russian/English command overrides, Shorts handling, cache decisions, and user-facing error mapping, but final download
and merge now go through the shared `yt-dlp` byte downloader. The shared downloader intentionally
lets `yt-dlp` choose its own HTTP chunking defaults; do not reintroduce a project-wide forced
`http_chunk_size` without re-checking media download performance and service compatibility.
The project installs the `yt-dlp[deno]` extra because current YouTube extraction requires a JavaScript challenge
runtime for some otherwise public videos. The YouTube parser first checks `PATH`, then explicitly checks for the
`deno` executable beside the active virtualenv Python so systemd services do not depend on a global Deno install.
The project uses `yt-dlp` 2026.11.23 or newer for current YouTube player compatibility. YouTube may still
temporarily reject unauthenticated extraction with a bot check, as seen for the link in issue #1123.
In group chats, automatic YouTube handling skips non-Shorts longer than 120 seconds unless forced.
Pass the service's duration check to `yt-dlp` via a metadata-only `match_filter` so a long regular
video is skipped before format selection even if only storyboards are available. Keep the final
duration check for incomplete early metadata. `PSkip` must not retry the service call or repeat
metadata extraction. Explicit `/медиа`, private chats and Shorts are unaffected.
For `/shorts/` links start `upload_video` before checking the cache, so chats waiting for another
download have their own indicator. For regular YouTube links wait until the duration check passes.
Custom Telegram attachment thumbnails are optional: if the source is unreachable (including HTTP 404) or
Pillow cannot decode the image, send the attachment without a custom thumbnail. YouTube can advertise a
`maxresdefault.jpg` thumbnail that returns 404 even when the video downloads successfully.
The shared byte downloader retries the complete `yt-dlp` download up to three times after network read timeouts,
truncated HTTP responses, or HTTP 500/502/503/504 errors, with a two-second delay between attempts. Each attempt performs a fresh extraction so a
subsequent attempt can select another media CDN host.
If temporary HTTP server errors persist, the bot reports temporary service unavailability rather than the generic
download failure. Authentication, rate-limit, and missing-resource HTTP errors do not trigger these full-download retries.
YouTube timeout errors are shown as `YouTube не отвечает при скачивании. Попробуйте позже` rather than the
generic video-not-found warning. Retry behavior is unchanged.
The YouTube error mapper also distinguishes private videos, age verification, bot checks, unavailable formats,
removed videos, and truncated downloads. Unknown failures use a generic download-failed message rather than
claiming that the video was not found; original exceptions remain chained for logging.
The media command wraps only `get_content_by_url()` in `media_request_errors()` to translate Requests,
Selenium, and urllib3 transport failures into user-facing warnings. HTTP 401/403 indicate an access refusal,
429 indicates request limiting, and 404 does not imply deletion (it may come from a CDN or API endpoint).
Existing application warnings and programming errors pass through unchanged; exception causes are preserved.
VK, Instagram, TikTok, Pinterest, Reddit, X/Twitter, Boosty, and Yandex Music use clearer parser messages.
User-facing media messages use formal Russian address (Вы): `Попробуйте`, `Проверьте`, `Пришлите`.
Boosty, Coub, and Pinterest explicitly validate the HTML metadata they consume. Missing required
media metadata produces a user-facing warning rather than an attribute/key error; malformed embedded
JSON is also mapped to a warning where it is parsed. Pinterest can return a video without a title.
Reddit DASH audio parsing keeps its two supported
manifest layouts and treats missing audio as a normal silent-video case, using explicit element checks.
An Instagram gate without a specific age signal is described as a viewing restriction, not an age restriction.
These changes do not alter retries, permissions, or lazy attachment downloads outside the content-fetch stage.
Boosty cookie guidance warns that credentials may be logged and must not be sent in group chats.
YouTube can intermittently return only a progressive MP4 and no separate audio-only formats. The parser makes up to
three metadata requests for the preferred split video/audio formats, then falls back to the progressive MP4
instead of rejecting a playable video with `Не получилось найти аудиодорожку`. The download format selector also
includes a progressive MP4 fallback because yt-dlp performs a fresh extraction when the actual download starts.
If yt-dlp reports `Requested format is not available` during metadata extraction, add `web_embedded`
alongside the default YouTube clients for the remaining attempts (three total). This can recover a
playable MP4 when other clients return only storyboards. Keep that client choice in `VideoData.extra_data`
for the fresh extraction during download, not on the parser instance. Log the switch once as
`media_fallback service=youtube stage=metadata` and preserve the last error on exhaustion.
HTTP 403/404 alone do not trigger metadata retries; they can trigger a different format only during the actual download.
For #1131, `yt-dlp` logged the YouTube API's HTTP 403 as a warning, then reported only images and
raised a missing-format error. `_YoutubeMetadataLogger` tracks those two warnings per extraction.
Only when both accompany that error, report the access refusal instead of retrying another client.
Do not discard usable formats from other clients or treat a manifest 403 as an API refusal.
Recheck the warning strings on `yt-dlp` upgrades. Never log the raw warnings.
At a chosen resolution, YouTube prefers a direct HTTPS video stream over an HLS (`m3u8_native`) variant if both are
available. Some Shorts advertise an HLS manifest that returns 404 even though the corresponding HTTPS stream works;
keep HLS when there is no direct stream of the same dimensions. If the selected format fails with HTTP 403/404 or
becomes unavailable between metadata extraction and download, YouTube tries up to two other MP4 formats of the same
codec family, preferring direct HTTPS and not increasing the resolution. It keeps the selected audio format/language;
other failures are reported without trying a different video format.
For Telegram/macOS playback, YouTube prefers H.264 (`avc1`) MP4 video over AV1 when available and AAC (`mp4a`) audio
over Opus within the selected audio language/track preference. The original audio track still takes priority over an
AAC dub; if compatible formats are unavailable, the parser retains its existing formats rather than transcoding.
For videos with multiple audio tracks, the parser prefers the source track that `yt-dlp` marks with
`language_preference=10` (YouTube's "original" track). If YouTube does not mark an original track, it prefers an
English-language track and then falls back to the highest-quality audio format. This prevents a Russian language
preference from replacing the creator's original audio with an automatically dubbed track.
Users can override this with the fixed `/медиа` keys `--lang-ru` or `--lang-en`. The `en` selection matches
regional tracks such as `en-US`. Explicit language requests fail with the available language list instead of
silently falling back.
Language-specific downloads use `<video_id>:<language>` as the cache identity so they cannot return a cached video
with a different audio track.

When media is saved to disk from an already-populated cache entry, the media command should reuse
cached bytes instead of trying to resolve a fresh downloader/parser result. This matters for privileged
`save_to_disk` flows because cached media may be the only stable source available by then.

`VideoCache` stores metadata for two independent flows. Migration `0002_private_video_cache`
keeps existing rows public. Reversing it discards private rows because the old `(channel_id, video_id)`
constraint cannot represent variants. Delete private entries via the ORM first to remove the files too.

- `MediaService._video_response()` handles public download links for oversized videos and
  `--cache`. Public files use the existing `FileField` and 30-day retention. New uploads use unique
  paths so an expired link cannot point at a later upload with the same title. Check Boosty access
  before calling this method. Do not mix public and private lookups.
- `MediaService._get_cached_video()` returns fresh `VideoAttachment` objects for individual TikTok
  videos, Instagram videos (including Reels) and YouTube Shorts. Reuse lasts 14 days from creation,
  even across chats. Validate links and sender roles first. Apply captions, sender, reply, spoiler,
  audio extraction and disk export to the current request, never to the saved response. No reuse
  for authenticated sources, albums, photos or Highlights. Hits do not revalidate remote access;
  deleted posts may remain available until expiry.

Keep the cache protocol out of `get_content_by_url()`. `apps/shared/utils/video/video_cache.py`
owns locking and private file I/O and must not import command code. Read before acquiring the
Redis lock, then read again under it. The full key includes service, ID and variant (YouTube
quality/language or Instagram post kind). Ignore tracking parameters; hash opaque share tokens.
TikTok share redirects use a separate Redis key. Wait up to 30 seconds for a lock with a 300-second
lease. On lock failure a miss can still download, but must not publish without ownership.

`MediaService.send_cached_video()` handles private video reuse, not `TgBot.send_video()`.
Keep the private row on `MediaServiceResponse`, not the attachment. Use the normal
`bot.send_response_message_item(rmi)` and read `br.response["result"]["video"]["file_id"]`
only after `br.success`. Store IDs in `VideoCache.metadata["telegram_file_ids"]`,
keyed by numeric bot ID, never by token or chat. A separate Redis lock per bot and file generation
coordinates the first upload. Recheck the row under the lock and send waiting chats by ID after
releasing it. The same 30-second wait and 300-second lease apply; on timeout an independent upload
is allowed. A warm hit skips MP4 and thumbnail reads unless `--audio` or `--save` needs the bytes.
`return_file_id_error=True` returns a rejected ID error to the caller without notifying the
chat first. Only that explicit error permits one retry with a newer ID or the verified disk copy. Never
replay a send on timeouts, unrelated Telegram errors or cache write failures. Routine cache
operations are silent; keep warnings and fallback diagnostics for failures.

Private MP4s and optional JPEG thumbnails live in `.video-cache/<service>/` outside `MEDIA_ROOT`;
never serve this directory. The DB row publishes a fresh pair of filenames only after writing.
Keep CDN URLs, cookies and request headers out of private metadata. Preserve 2 GiB free space.
`post_delete` removes files after commit, including admin deletions. `crontab_handler` schedules
`auto_delete` daily at 09:00 Europe/Samara to remove stale rows and abandoned private files.
The handler checks the previous minute, so a minutely runner dispatches this job at 09:01.
Tests must redirect `video_cache.ROOT` to a temporary directory, especially before exercising cleanup.

Supported service families discovered in code include:

- YouTube video
- YouTube Music
- VK Video
- TikTok
- Reddit
- Instagram
- Twitter / X
- Yandex Music
- Pinterest
- Coub
- Twitch Clips
- Boosty

Boosty uses `yt-dlp` first. `_BoostyPostIE._download_json()` keeps the original post because
the normalized video ID is a block ID, not the OK `vid` in existing cache keys. Recheck this
hook on `yt-dlp` upgrades. Keep the post title and the first native video, not external embeds.
Request only direct MP4 formats. The default ceiling is `full_hd`; `--high` also allows
`quad_hd` and `ultra_hd`. Verify the requested post ID and `hasAccess` before reading the
video cache, including on the HTML fallback. Select the download URL only on a cache miss:
an authorized post can have a cached video but no currently usable CDN URL.

On extraction failure, unusable metadata or a failed/invalid primary download, log
`media_fallback service=boosty` with a fixed reason before requesting `#initial-state`
via Requests. Do not follow redirects with the cookie. When refreshing a failed CDN URL, require
the same author ID and `vid`. Never send or cache a response without an MP4 `ftyp` header.

Telegram separates a pasted Boosty `auth` cookie from the text or caption before caching
the raw update. Keep the original message ID. `BoostyService` takes the cookie once and passes
it to retries, not to the cache or the CDN. Each `yt-dlp` request gets a fresh in-memory cookie
jar. Do not log cookie values, authorization headers, signed URLs or extractor exceptions.
Attachment logging masks thumbnail URLs with query strings; the actual upload still uses the original URL.
For local tests, use synthetic cookies and mocked subscription responses, never a user's session.

Boosty post pages and subsequent OK CDN video downloads must use the same project-wide User-Agent: Boosty signs
the returned player URLs for the User-Agent that requested the post, and a mismatch can produce a two-byte,
zero-duration upload instead of the video. Boosty also propagates the post's duration to Telegram explicitly.

Important files:

- `apps/commands/media_command/commands/media_command.py`
- `apps/commands/media_command/service.py`
- `apps/commands/media_command/services/`
- `apps/commands/media_command/models.py`

Shared Selenium browser sessions from `apps/connectors/parsers/web_driver.py` force English locale through Chrome DevTools Protocol (`Accept-Language: en-US,en;q=0.9` and `Emulation.setLocaleOverride`) so parser-visible site text is less dependent on the host OS locale.
The browser helper can use explicit `CHROME_BINARY` and `CHROMEDRIVER_BINARY` environment variables; on the production host it also checks Selenium's cache under `/home/andrewsha/.cache/selenium/` before falling back to system Chrome/ChromeDriver paths. It runs modern headless Chrome with `--disable-dev-shm-usage`, which is important on memory-constrained hosts and containers.

## Reminder/scheduler subsystem: `apps/commands/notifies/`

This subsystem stores reminders in the database and dispatches them via management command.
The implementation is split between the user-facing command, shared reminder services, and the background runner.

Behavior includes:

- one-time reminders
- crontab-like reminders
- optional sender mentions
- re-sending saved Telegram attachments via stored file IDs
- delayed execution of bot commands by synthesizing an `Event`

Key files:

- `apps/commands/notifies/models.py`
- `apps/commands/notifies/services.py`
- `apps/commands/notifies/management/commands/check_notify.py`
- `apps/commands/notifies/commands/notifies.py`

## Meme subsystem: `apps/commands/meme/`

This subsystem stores reusable meme assets and powers inline meme search.

Key data concepts:

- approval flag
- trusted-only flag
- TG file ID reuse
- usage counters
- preview assets
- media content preservation

When approved video memes are saved to disk, `_save_meme()` also stores `file_preview`.
YouTube links prefer the public YouTube thumbnail; ordinary uploaded videos and fallback cases
derive a JPEG preview from the already-downloaded video bytes through `VideoHandler.get_preview()`,
which currently takes a frame from the first second by default.
`StickerAttachment` uses Telegram's `choose_sticker` chat action; without an attachment action the shared
Telegram sender rejects sticker memes before calling `sendSticker`, including stickers selected for horoscopes.
Telegram inline meme results normalize both the legacy database type `gif` and the current attachment type
`animation` to Bot API result type `gif`; both use the `gif_file_id` field and remain searchable.
Inline result IDs are serialized as strings, as required by the Bot API; do not pass numeric database primary keys
directly because Telegram client behavior is inconsistent for invalid result ID types.
Inline search returns homogeneous media pages to avoid the macOS Telegram client's broken rendering of mixed cached
video/photo results. The empty offset selects the first available page in video, photo, GIF, sticker, voice order;
`next_offset` names the next non-empty page, and inline responses are marked `is_personal` because trusted users can
receive a different result set for the same query.
At most ten memes are selected for an entire inline query, then split across these media pages (not ten per type).
Selection prioritizes an exact name match and otherwise orders by usage count and ID; the order must stay stable as
`inline_uses` is incremented while users fetch subsequent pages.

## GitHub automation

GitHub is used both as an external integration and as part of the user support flow.

Capabilities discovered:

- create GitHub issues from bot command `/баг`
- upload attached images to ImgBB and embed them in GitHub issue/comment bodies
- notify developer in Telegram when an issue is created
- notify users in Telegram when issue state/comments/labels change
- allow users to reply to developer comments through Telegram

Outbound issue requests use a GitHub App installation, not a personal `GITHUB_TOKEN`.
Before deploying, install the app on `Xoma163/petrovich` with Issues read/write. Set
`GITHUB_APP_CLIENT_ID`, `GITHUB_APP_INSTALLATION_ID` (not the App ID), and
`GITHUB_APP_PRIVATE_KEY_PATH` in each environment. Keep the PEM outside the checkout and
web roots, readable only by the service account. No user OAuth flow or client secret is needed.
The connector signs a short-lived JWT and requests a token scoped to this repository and Issues
write access. It caches the token encrypted with the existing Fernet key for 55 minutes in Redis.
There is no refresh job. Only HTTP 401 permits a single retry; never retry a write on timeout.
Keep `log=False` on token exchanges and issue requests. The REST API version is `2026-03-10`;
use `assignees` for writes and accept legacy `assignee` in webhook payloads.

Keep the existing repository webhook, not a second subscription on the app. Configure the same
random `GITHUB_WEBHOOK_SECRET` in the repository webhook and on the server. When configured,
the bot verifies `X-Hub-Signature-256` before parsing the request. An empty setting preserves
legacy unsigned delivery; repository and login checks alone do not authenticate a webhook.
Inbound webhook parsing needs no outbound token. Only comments from `Xoma163` on issues opened by that account
or `petrovich-bot[bot]` are relayed to Telegram. If the app is renamed, update `GithubAPI.BOT_LOGIN`.
Images still use ImgBB. Test with `python manage.py test apps.connectors.test_github_app apps.connectors.test_github_issue`;
these tests mock GitHub and do not send Telegram notifications.

GitHub issue authors are recovered only from a standalone, generated footer line with a numeric profile
ID. Keep that regex anchored to lines so malformed issue bodies cannot cause quadratic backtracking;
an empty/null GitHub body has no author. This footer lookup is metadata parsing, not authentication.

Key files:

- `apps/connectors/api/github/github.py`
- `apps/commands/other/commands/issue.py`
- `apps/commands/other/commands/service/github_reply.py`
- `apps/bot/views.py`

## Operational / server-control code

Some code performs machine-level or host-level actions.

Example:

- Minecraft server control uses `sudo systemctl start/stop ...`

Treat this area as operationally sensitive.

`crontab_handler` runs only `check_notify` every minute and `auto_delete` daily, both without arguments.
`check_birthday` remains available for manual runs.
The `check_birthday` management command loads profile settings and eligible chats with the birthday
profiles. Each profile uses its own prefetched chat list: never overwrite the shared eligible-chat
queryset inside the loop, because doing so suppresses messages for subsequent birthday profiles with
different chat memberships. Telegram user lookups remain separate from that prefetch.

---

## Important data model summary

Useful mental model:

- `Profile` = person + roles + settings
- `User` = platform account bound to a profile
- `Chat` = Telegram conversation record
- `Notify` = scheduled reminder or delayed command
- `Meme` / `HoroscopeMeme` = stored reusable content
- `VideoCache` = cached downloadable media
- GPT models/settings/presets/preprompts/usages = database-configured AI subsystem state
- `Service` = generic shared key/value storage table

---

## Environment and configuration

## Main settings file

`petrovich/settings.py` is the primary source of truth.

Important characteristics:

- reads env from `.env`
- hard-fails on several required settings
- contains domain/IP assumptions
- configures installed apps, DB, cache, logging, and Sentry
- assumes PostgreSQL and Redis

## Important environment variables discovered

From the codebase and example env:

- `SECRET_KEY`
- `DEBUG`
- `DATABASE_URL`
- `POSTGRES_PASSWORD` (local Compose password; Django expands `${POSTGRES_PASSWORD}` in `DATABASE_URL` when present)
- `REDIS_URL`
- `SENTRY_URL`
- `FERNET_SECRET_KEY`
- `TG_WEBHOOK_SECRET`
- `TG_BOT_TOKEN`
- `TG_BOT_LOGIN`
- `TG_BOT_GROUP_ID`
- `TG_MODERATOR_CHAT_PK`
- `TG_PHOTO_UPLOADING_CHAT_PK`
- `QWEN_API_BASE_URLS`
- `WHISPER_API_BASE_URL` (default `http://127.0.0.1:11033/v1`)
- `WHISPER_API_KEY` (required for voice recognition; must match the standalone service)
- `WHISPER_API_MODEL` (default `mobiuslabsgmbh/faster-whisper-large-v3-turbo`, the model ID accepted by Speaches)
- `WHISPER_API_TIMEOUT` (read timeout in seconds; default 600, connect timeout 5 seconds)
- `HERMES_API_BASE_URL` (optional; required to use `/hermes`; production host: `http://127.0.0.1:11101/v1`)
- `HERMES_API_KEY` (optional; required to use `/hermes`, equal to the Hermes API server key)
- `DISK_SAVE_PATH`
- `IMGBB_API_KEY`
- `GITHUB_APP_CLIENT_ID`
- `GITHUB_APP_INSTALLATION_ID`
- `GITHUB_APP_PRIVATE_KEY_PATH`
- `GITHUB_WEBHOOK_SECRET` (existing repository webhook, independent of the app private key)
- `CHROME_BINARY` (optional explicit Selenium Chrome executable)
- `CHROMEDRIVER_BINARY` (optional explicit Selenium ChromeDriver executable)

## Secrets handling guidance

- Do not print secrets into logs or docs.
- Do not commit real env files.
- GPT provider keys are encrypted using `FERNET_SECRET_KEY`; changes in this area can invalidate stored keys if mishandled.

---

## Local setup and useful commands

These commands were discovered from project files. They are documented here because they are present in the repo, not because they were executed during this scan.

## Recommended local bootstrap

The repository currently suggests `uv` as the most current dependency workflow.

### 0. Install prerequisites

```bash
curl --proto '=https' --proto-redir '=https' -LsSf https://astral.sh/uv/install.sh | sh
sudo apt install -y libpq-dev gcc python3-dev redis ffmpeg chromium chromium-driver
```

### 1. Install dependencies

```bash
uv sync
```

Setup and production scripts use `bash config/setup/sync_dependencies.sh` after creating `.venv`.
This helper exports `uv.lock` with `--locked` and installs it with `uv pip sync --require-hashes`.
It preserves uv's default dev group. Installation requires wheels except for the explicit source-build
allowlist: `crontab`, `yandex-music` (no published wheels at the locked versions), and `psycopg2`
(Linux builds link to the host's libpq). Do not replace this with unconditional `uv sync --no-build`:
a clean Linux installation would fail. Source builds still execute code for those three packages and
their build dependencies; the allowlist narrows that trust, it does not eliminate it. Hashes authenticate
the locked package artifacts, not all isolated build dependencies. Review exceptions before adding any.
The helper fails on a stale lockfile rather than resolving new versions during deployment.
Its standalone regression tests run with `python config/setup/test_sync_dependencies.py` and mock uv
instead of installing packages. On Windows, set `TEST_BASH` to Git Bash's executable when the default
`bash` command points to WSL. The tests verify lock/hash flags, the build allowlist, fail-fast behavior,
and cleanup of temporary exports.

Security floors for direct dependencies are declared in `project.dependencies`; floors for transitive
dependencies are in `tool.uv.constraint-dependencies`. The November 2026 refresh upgrades the vulnerable
dependency families without upgrading Django to 6.1. Regenerate and commit `uv.lock` with changes to these
constraints, and validate the Linux install as well as the local Windows environment.

If you need the local developer toolchain as well, install the dev dependency group:

```bash
uv sync --group dev
pre-commit install
```

### 2. Prepare environment

Create `.env` based on `.env.example`, then provide real values.
The checked-in local example points PostgreSQL and Redis at `127.0.0.1:15433` and `127.0.0.1:16380`, matching `docker-compose.yml`; it also keeps the local Telegram Bot API server at `192.168.1.10:11060`.
Set `POSTGRES_PASSWORD` once in the untracked `.env` before starting Compose. Keep the literal
`${POSTGRES_PASSWORD}` placeholder in the single-quoted `DATABASE_URL`, as shown in `.env.example`.
Django explicitly expands that placeholder and URL-encodes the raw password, including special characters.
Single quotes stop Docker Compose from expanding the URL itself. Existing complete database URLs remain
supported and do not require `POSTGRES_PASSWORD`. Compose intentionally has no default database password. For an existing
PostgreSQL volume, changing `POSTGRES_PASSWORD` does not change the stored role password: rotate it inside
PostgreSQL first and update `.env` consistently. Never delete the volume to apply a password change.
The previous committed password was for local development only; rotate it if it was reused elsewhere.

For local debug dependencies only:

```bash
docker compose up -d
```

### 3. Run migrations

```bash
python manage.py migrate
```

### 4. Initialize seed data

```bash
python manage.py initial
```

This seeds at least:

- roles
- offline city/timezone data

### 5. Run the app locally

```bash
python manage.py runserver
```

Note: `manage.py` runs a one-time cache cleanup when `runserver` starts.

## Useful management commands

Discovered management commands include:

```bash
python manage.py initial
python manage.py crontab_handler
python manage.py check_birthday
python manage.py auto_delete
python manage.py download_memes
python manage.py reset_migrations
python manage.py check_notify
python manage.py poll_tg --drop-webhook
```

`poll_tg` is intended for local debugging; it keeps webhook behavior untouched unless `--drop-webhook` is provided.

## Tests

Minimal test coverage is currently present.

The repo contains at least:

```bash
python manage.py test
```

There is a small committed test file focused on message parsing:

- `apps/bot/tests/test_message.py`

## Developer tooling

The repository also includes a small local quality toolchain for development:

- `ruff` for linting
- `mypy` for type checking
- `add-trailing-comma` for normalizing trailing commas
- `pre-commit` to run these tools on staged Python files

Quality-tooling note:

- Django `migrations/` directories are excluded from formatter/linter flows (`ruff`, `mypy`, pre-commit hooks)

Typical commands:

```bash
uv run ruff check .
uv run mypy .
uv run pre-commit run --all-files
```

## Static collection

```bash
python manage.py collectstatic --noinput
```

## Production update flow

### Standalone Whisper service

The service is maintained independently in `/opt/ai/whisper`; its source, model, and Docker Compose
configuration are not part of this repository. Petrovich contains only the HTTP client and its settings.
Its Docker Compose project uses the official `ghcr.io/speaches-ai/speaches` CPU image, pinned by digest,
and a Faster Whisper `large-v3-turbo` CPU/int8 model. Port `11033` is published on host loopback only. Bearer authentication is required
for `POST /v1/audio/transcriptions` and `/health` in the pinned image. The Compose healthcheck supplies the key.
`/health` checks the server, not model readiness; verify an actual
transcription after deployment. The model is loaded on first use and `STT_MODEL_TTL=-1` keeps it loaded.
Docker's `restart: unless-stopped` handles host reboots; no additional systemd unit is needed.
The Hugging Face model cache is in `/opt/ai/whisper/hf-cache`, and the API key is in the service's private `.env`.
The original model snapshot lacked discovery metadata. `/opt/ai/whisper/model-card.md` is copied to its cached
snapshot as `README.md`, adding `library_name: ctranslate2` and `pipeline_tag: automatic-speech-recognition`.
Weights are unchanged. Preserve this local model card when rebuilding the cache; upstream metadata alone
does not currently let Speaches discover this model ID.
Petrovich stays in `/opt/projects/petrovich`, managed by its existing systemd unit.
Do not expose the Whisper port publicly. Remote development can use an SSH tunnel and the API key.
`apps/connectors/api/whisper.py` owns API configuration, upload, response validation, and error mapping.
The voice command only calls `WhisperAPI.transcribe()` and then restores punctuation through Qwen.
The connector uses the shared `APIHandler` with response logging disabled to avoid logging transcriptions.
The bot does not retry failed requests automatically. The container has four CPUs and a 5 GiB memory cap.
The old custom service's four-slot queue and 100 MiB upload limit do not apply to Speaches.
See `/opt/ai/whisper/README.md` on the server for operation and rollback instructions.

`update_production.sh` currently does:

```bash
GUNICORN_BIND_PORT_VALUE="$(grep -E '^GUNICORN_BIND_PORT=' .env | tail -n 1 | cut -d '=' -f 2- | tr -d '"' || true)"
DEFAULT_HEALTHCHECK_URL="http://127.0.0.1:${GUNICORN_BIND_PORT_VALUE:-10010}/healthcheck"
HEALTHCHECK_URL="${HEALTHCHECK_URL:-$DEFAULT_HEALTHCHECK_URL}"
git checkout master
git reset --hard HEAD
git clean -fd
git fetch origin
git pull --ff-only origin master
source .venv/bin/activate
bash config/setup/sync_dependencies.sh
python manage.py check
python manage.py migrate --noinput
python manage.py collectstatic --noinput
sudo systemctl restart petrovich
for ((attempt=1; attempt<=HEALTHCHECK_ATTEMPTS; attempt++)); do sudo systemctl is-active --quiet petrovich; done
for ((attempt=1; attempt<=HEALTHCHECK_ATTEMPTS; attempt++)); do curl --fail "$HEALTHCHECK_URL"; done
```

Important: this script is destructive to local uncommitted changes and is clearly intended only for the production host.

The script now also performs Django system checks before migrations, verifies that the `petrovich`
systemd unit becomes active after restart, and retries the local `/healthcheck` endpoint with `curl`
until it returns HTTP 200. The healthcheck target defaults to `127.0.0.1:10010` but will follow
`GUNICORN_BIND_PORT` from `.env` when present; the script intentionally uses loopback instead of the
gunicorn bind address so it still works when gunicorn listens on `0.0.0.0`. `HEALTHCHECK_URL` can
also be overridden explicitly from the shell environment before running the script.

The repository now contains gunicorn app-server configuration in `config/gunicorn/gunicorn.conf.py`, reads `.env`,
binds Django using `GUNICORN_BIND_ADDRESS` + `GUNICORN_BIND_PORT` (defaults `127.0.0.1` and `10010`),
and no longer depends on `uWSGI`.

---

## Validation guidance for AI agents

Because the repo has broad functionality and light automated coverage, validate conservatively.

## When changing pure parsing / helper logic

Start with:

```bash
python manage.py test
```

If the touched area has no tests, explain that explicitly in your final summary.

## When changing models

- inspect existing models and migrations first
- create migrations if needed
- verify migration impact carefully

Typical checks:

```bash
python manage.py makemigrations
python manage.py migrate
python manage.py test
```

## When changing Telegram response behavior

Check carefully for:

- message length chunking
- parse mode / formatting differences
- attachment size limits
- edit vs send behavior
- reply/thread metadata
- deletion of original messages

## When changing scheduled/reminder flows

Check both:

- the model / persistence side
- the management command execution side

## When changing GPT flows

Check carefully for:

- reply-chain history reconstruction
- cached message usage in Redis
- provider/model selection
- encrypted API key handling
- long-response fallback to file attachments

## When changing media flows

Check carefully for:

- hostname matching
- attachment type assumptions
- cache vs direct send behavior
- file size limits
- automatic deletion of original user messages
- privileged paths such as `save_to_disk`

---

## Conventions and patterns to preserve

## 1. The command registry is authoritative

If you add or remove behavior, check:

- `apps/commands/registry.py`
- command help text
- access role
- whether it should also participate in `registry_accept_extra_commands`

## 2. Help text is code-defined

There is no separate command documentation system. User help is built from command metadata.

If you change a command interface, update its `help_text`.

## 3. Russian-first UX

Most user-visible text is in Russian. Match the existing language unless explicitly asked otherwise.

## 4. Platform abstraction exists, but Telegram is the real implementation

The code has abstractions for platforms, but the practical implementation is Telegram-centric. Be cautious about making “generic” refactors unless you verify that abstraction is genuinely used.

## 5. Logging is structured

The project uses JSON logging with user/chat/message identifiers in `log_filter`. It allows filtering logs when calling the corresponding command to restrict access.

`petrovich/settings.py` reconfigures `stdout` and `stderr` to UTF-8 with `backslashreplace` and writes file logs with explicit UTF-8 encoding, so emoji and other non-CP1251 characters do not break local Windows logging.
The error log uses a rotating file handler (10 backups, 100 MiB each) rather than an unbounded file.

---

## High-risk areas

These areas deserve extra caution:

## Secrets and credentials

- `.env`
- Fernet-encrypted GPT keys
- Telegram/GitHub/ImgBB credentials

## Production-coupled infrastructure assumptions

- hardcoded LAN addresses in settings/provider code
- local Telegram server mode
- domain assumptions around `andrewsha.net`

## Telegram side effects

- message edits
- message deletions
- media groups
- callback payload size constraints
- parse-mode/markup handling

## GitHub side effects

- issue creation
- comment creation
- webhook-triggered user notifications

## Machine-level side effects

- `sudo systemctl` usage for Minecraft
- disk writes in media save paths

## Large integration-heavy modules

- GPT command utilities
- media services/parsers
- Telegram sending/editing code

Prefer targeted fixes over broad refactors in these areas.

---

## Safe workflow for AI agents

## Before editing

1. Read the relevant architecture path from ingress to command/output.
2. Identify whether the change touches:
   - bot core
   - event core
   - command registry
   - DB models
   - external APIs
   - message formatting/sending
   - scheduled/background execution
3. Check for hidden side effects such as:
   - auto-triggered commands
   - webhook callbacks
   - Redis reply-chain behavior
   - file writes / message deletion / external requests

## During editing

- Keep changes narrow.
- Preserve Russian UX style where relevant.
- Update help text if command usage changes.
- Update registry entries if command exposure changes.
- Add or update migrations only when required.
- Avoid infrastructure “cleanup” unless explicitly requested.

## After editing

- Run the safest relevant validation you can.
- State clearly what you validated and what you could not validate.
- Call out any assumptions involving env vars, Redis, Telegram, or external APIs.

---

## Known ambiguities and stale-looking areas

Document these carefully rather than treating them as confirmed bugs:

1. `config/setup/setup.sh` is a Linux bootstrap script using `uv`; local Windows debugging is better served by `.env` plus `docker-compose.yml` for PostgreSQL/Redis.
2. Keep repository text files on LF line endings as enforced by `.gitattributes`; configure Windows IDEs to save Python, Markdown, YAML, TOML, and shell files with LF.
3. No GitHub Actions workflow is currently checked in; production deployment uses `update_production.sh` on the host.
4. README is intentionally sparse and points to an external wiki, so local repo docs are incomplete by design.
5. ASGI exists, but the visible deployment shape is WSGI/gunicorn-oriented.

Do not “fix” these unless explicitly asked.

---

## Recommended starting points by task type

## Add or modify a bot command

Read:

- `apps/commands/command.py`
- `apps/commands/registry.py`
- the target command module
- any related models/helpers/connectors

Then verify:

- registry inclusion
- help text
- access rules
- mention / PM / attachment behavior

## Change Telegram send/edit behavior

Read:

- `apps/bot/core/bot/bot.py`
- `apps/bot/core/bot/telegram/tg_bot.py`
- `apps/bot/core/messages/`

## Change GPT behavior

Read:

- `apps/commands/gpt/commands_utils/gpt/gpt_abstract.py`
- relevant provider API file
- `apps/commands/gpt/models.py`
- cache/reply-chain behavior in `apps/shared/utils/cache.py` and `apps/bot/core/event/event.py`

## Change reminder behavior

Read:

- `apps/commands/notifies/models.py`
- `apps/commands/notifies/services.py`
- `apps/commands/notifies/management/commands/check_notify.py`
- `apps/commands/notifies/commands/notifies.py`

## Change media behavior

Read:

- `apps/commands/media_command/commands/media_command.py`
- `apps/commands/media_command/service.py`
- the service implementation for the relevant hostname

## Change GitHub issue/reply behavior

Read:

- `apps/commands/other/commands/issue.py`
- `apps/commands/other/commands/service/github_reply.py`
- `apps/bot/views.py`
- `apps/connectors/api/github/`

---

## Final mental model

Think of this repository as:

- a **Telegram bot platform layer**
- plus a **registry of bot commands**
- plus several **stateful feature subsystems**
- plus a handful of **production-specific integrations and operational shortcuts**

The safest way to work here is to trace the full path of a feature before editing it:

**webhook -> event -> routing -> command -> response -> Telegram/API side effects -> persistence/cache**

If you preserve that mental model, you will usually edit the right place and avoid the most dangerous regressions.
