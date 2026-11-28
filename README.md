# foodies-agent

The **Foodies** assistant: an AI food-ordering agent that remembers a diner's taste across every restaurant
on the platform. A Google ADK agent (any model through LiteLLM) behind a FastAPI HTTP + SSE API.

## Start here

**Try it:** **https://foodies-taste.vercel.app** with the demo accounts below (credentials are provided
privately with the submission). The agent (https://foodies-agent.onrender.com) is on Render's free tier and sleeps when idle: the first request
can take up to a minute; the app shows a "waking up" note and retries.

| Account | Try |
|---|---|
| `layla@foodies.demo` | rated Butter Chicken 5★ at Spice Route → "I'm at Tandoor House, what should I get?" |
| `omar@foodies.demo` | vegetarian, peanut allergy, budget-minded → peanut and meat dishes are hidden |
| `noura@foodies.demo` | gluten-free, loves salmon |
| `faisal@foodies.demo` / `reem@foodies.demo` | burgers and grills / sweet tooth |
| `hana@foodies.demo`, `yousef@foodies.demo` | new users: build a profile from zero, then change your mind |
| `admin@foodies.demo` | `/admin`: platform overview, model and persona settings, conversation logs, feedback, user profiles (admins cannot chat) |

**Part 2 challenge: a portable taste profile** (memory & personalisation). Foodies is a platform, not one
restaurant, so memory should travel: what you say, order and rate at restaurant A drives grounded, explained
picks at restaurant B — *"You rated the Butter Chicken at Spice Route 5★ — this is the closest match here."*
Evidence: [`evals/RESULTS.md`](evals/RESULTS.md) (71/71 runs; profile vs cold-start ranking table).

**Four repos, one direction of dependency** (each layer talks only to the next):

| Repo | Role |
|---|---|
| [foodies-db](https://github.com/Mateeb11/foodies-db) | Postgres schema, RLS, RPCs, seed (10 restaurants, ~140 dishes), pgTAP tests |
| [foodies-core](https://github.com/Mateeb11/foodies-core) | Python domain library: models, repository Protocols, scoring, services. No LLM, no web |
| **foodies-agent** (this repo) | ADK agent + FastAPI API, fixed policy, tools over core, evals |
| [foodies-web](https://github.com/Mateeb11/foodies-web) | React chat + generative UI (OpenUI) + admin console |

```mermaid
flowchart LR
  WEB["foodies-web<br/>React + OpenUI (Vercel)"] -- "HTTPS + SSE<br/>user JWT" --> AGENT["foodies-agent<br/>FastAPI + ADK + LiteLLM (Render)"]
  WEB -- "sign-in only" --> AUTH["Supabase Auth"]
  AGENT -- import --> CORE["foodies_core"]
  CORE -- "PostgREST as the user (RLS)" --> PG[("Supabase Postgres<br/>+ Vault")]
  AGENT -- "ADK sessions (schema adk)" --> PG
  AGENT -- LiteLLM --> LLM["OpenRouter (default) /<br/>Gemini / OpenAI / Anthropic"]
```

**Key decisions**

- **Memory is structured rows, not vectors.** Preferences (`allergy, diet, like, dislike, budget, spice,
  cuisine`) are stored by a tool call and *superseded, never overwritten*, so "mild only" replaces "very
  spicy" and the history stays visible. Orders and per-dish ratings feed a recency-weighted `taste_affinity`
  view; a shared `dish_family` (Butter Chicken ↔ Murgh Makhani) is what makes taste portable.
- **The model chooses, code decides.** Allergen/diet filtering, scoring and the "why" line are deterministic
  in core; the model relays them. GenUI cards take **menu ids, not data**, and load names and prices from the
  API, so the model cannot invent a dish or a price. Confirming an order is a button, never a model decision.
- **Security in the database.** Every query runs with the user's JWT under row-level security, so users are
  isolated even if a layer above has a bug. Only settings and Vault-stored provider keys use the service role.
- **Fixed policy, editable persona.** `policy.md` (scope, grounding, allergens, privacy) ships in code and is
  always prepended; the admin can change the model and persona at runtime but cannot remove the policy.
- **Swappable parts.** The LLM is an admin setting (LiteLLM). The database sits behind ten small Protocols in
  core; `tests/fakes.py` there is a complete in-memory backend.
- **Evals over the real HTTP API**, scored mostly by deterministic checks (SSE tool calls, card ids, prices
  against the menu table, `/me/memory`), with an LLM judge only where meaning matters.

**Known limitations (system):** free-tier cold starts; preferences are captured only when the model calls
`remember_preference` (prompt-driven, measured by the evals); matching is token/synonym based, not semantic;
kitchen status is simulated; allergen data is curated demo data. Per-layer limits are in each README.

## How this repo works

It never touches app tables itself — every read and write goes through `foodies_core` (installed from
`git+https://github.com/Mateeb11/foodies-core@v0.1.5`). The only direct database connection is ADK's own
session store: `DatabaseSessionService` over asyncpg with `search_path=adk` (passed as a server setting,
which the Supabase session pooler honours), so ADK's tables are created in schema `adk`, never `public`.
Deleting a conversation also deletes its ADK session.

## Architecture (inside the agent)

```
foodies-web (React, Vercel)
   │  HTTPS + SSE, Bearer <Supabase access token>
   ▼
foodies-agent (this repo, Render)
   ├─ auth.py         verify the JWT (ES256, project JWKS)
   ├─ server.py       user + admin endpoints, error mapping
   ├─ chat.py         POST /chat → ADK Runner → SSE events
   ├─ agent.py        settings (30 s cache) → LlmAgent + Runner (rebuilt when settings change)
   ├─ model.py        settings → LiteLlm (provider, key, reasoning/thinking)
   ├─ instructions.py policy → persona → reminder → UI components / formatting → context
   └─ tools.py        13 thin tools over foodies_core
   │  Python import
   ▼
foodies_core (Foodies facade, per request, bound to the user's JWT → RLS)
   │  PostgREST
   ▼
Supabase Postgres (public: app data · adk: ADK sessions · Vault: provider keys)
```

Per request the agent verifies the token and builds `Foodies.for_user(cfg, jwt)`, so every query runs under
the user's row-level security. Only the agent settings and provider keys are read with the service role.

## Tools

Each tool reads the user, conversation and map pin from a per-request `ContextVar` (never from model
arguments), calls one core service, and returns a compact dict (`{"ok": true, ...}` or
`{"ok": false, "error": ...}`). Menus are never dumped into the context: searches return at most 12 short
rows and recommendations at most 8.

| Tool | Core call | Returns |
|---|---|---|
| `find_restaurant(query)` | `restaurants.find` | matches with id, name, cuisine, score |
| `set_current_restaurant(restaurant_id)` | `conversations.set_current_restaurant` | restaurant (+ SSE `restaurant`) |
| `resolve_location()` | `restaurants.resolve_location` (pin from context) | restaurant you are inside + nearby |
| `search_menu(query, category, max_price, vegetarian_only, restaurant)` | `menu.search` with the user's constraints | ≤ 12 items |
| `get_menu_item(item_id)` | `menu.get` | one item with ingredients/allergens |
| `recommend(request, category, max_price, limit, restaurant)` | `recommendations.recommend` | candidates with a one-line `reason`, hidden groups |
| `remember_preference(kind, subject, strength, value, evidence)` | `preferences.remember_change` | preference, `superseded` |
| `forget_preference(kind, subject)` | `preferences.forget_by_subject` | retracted preference |
| `get_taste_profile()` | `taste.profile` | preferences, top affinities, recent ratings |
| `propose_order(items)` | `orders.propose` | draft order summary |
| `get_order(order_id)` / `cancel_order(order_id)` | `orders.get` / `orders.cancel` | order summary |
| `confirm_order(order_id)` | `orders.confirm` | only registered when GenUI is **off** (with GenUI the user taps Confirm) |

`recommend` and `search_menu` take an optional `restaurant` (name or id): a restaurant the user just named
becomes the current one inside the same call, so "I'm at Tandoor House, what should I get?" needs one tool
round trip instead of three (`find_restaurant` → `set_current_restaurant` → `recommend`). An unclear name
returns `restaurant_ambiguous` with the candidates.

Recommendation reasons ("You rated the Butter Chicken at Spice Route 5★ — this is the closest match here")
are computed deterministically in core; the model only relays (and translates) them.

## Prompt composition and the fixed policy

`foodies_agent/policy.md` ships inside the package. It is not in the database and no endpoint can edit it.
Every turn the instruction is composed in this order:

1. **Policy** (`policy.md`, ~170 lines, 12 numbered sections) — role and scope (food, platform restaurants,
   menus, ordering, the user's own taste profile; weather, coding, politics … get one polite refusal;
   menu facts yes, medical advice no), grounding (dishes, prices, ingredients and allergens only from
   tools; "not on the menu" plus the closest real items), allergen and dietary safety (hard rules,
   cross-contamination note, ask once about allergies before the first order), memory (what to remember
   and what not, corrections supersede, "forget X", never claim a save without the tool), recommendations
   (2–4 picks with the tool's reasons, light upsell), ordering (one cart, the user confirms), restaurant
   context, language (mirror the user; **Arabic replies in Saudi dialect**, tool reasons translated into
   it), formatting, confidentiality, instruction hierarchy / prompt injection, failure handling.
2. **Persona** — the admin's `persona_prompt`, under a header that says the policy prevails. The default
   (~70 lines, the `agent_settings.persona_prompt` column default in foodies-db) is the "Foodies" brand
   voice: tone with English and Saudi Arabic sample phrases, greeting new vs returning diners from memory,
   formatting, helping the indecisive, upsell etiquette and closing lines.
3. **Reminder** — "the policy at the top of these instructions prevails".
4. **UI components** (GenUI on: the vendored `genui_prompt.txt` + agent rules) or **plain Markdown** (GenUI off).
5. **Context** — time (Asia/Riyadh), user name and UI language, current restaurant, and the compact taste
   profile from core (active preferences, constraints, top affinities, recent ratings, recent orders).

Parts 1–4 depend only on admin settings, so the prefix is byte-identical across turns (prompt-cache
friendly). Because the policy is prepended in code, a persona cannot remove it — the unit tests check this.

`genui_prompt.txt` is a byte-identical copy of `foodies-web/genui/prompt.txt`; copy it by hand when the
component library changes. If it is missing, the agent falls back to plain Markdown.

## Models and providers

The admin picks the provider and model in the web admin; the agent maps the settings to LiteLLM:

| Provider | LiteLLM model | API key |
|---|---|---|
| `openrouter` (default, `google/gemini-3.5-flash-lite`) | `openrouter/<model>` | platform key `OPENROUTER_API_KEY` |
| `gemini` | `gemini/<model>` | admin key from Vault (via core, service role) |
| `openai` | `openai/<model>` | admin key from Vault |
| `anthropic` | `anthropic/<model>` | admin key from Vault |

`reasoning_effort` is passed through. With thinking on, OpenRouter gets `reasoning.max_tokens` and
Anthropic/Gemini get `thinking.budget_tokens`. Settings are cached for 30 s and the agent is rebuilt when
`updated_at` changes, so an admin change applies within half a minute without a redeploy. Adding another
provider is one line in `model.py`.

The default model is **Gemini Flash-Lite (latest)**, `google/gemini-3.5-flash-lite` on OpenRouter (the
newest Flash-Lite with tool calling); **Gemini Flash (latest)**, `google/gemini-3.8-flash`, is the stronger
alternative. `/admin/models?provider=openrouter` lists these two first with those labels, then every other
OpenRouter model by id.

## API

In short: `GET /health`; `/me`, `/me/memory`,
`/restaurants`, `/menu-items`, `/conversations`, `POST /chat` (SSE: `conversation`, `tool_call`,
`tool_result`, `restaurant`, `delta`, `message`, `error`, `done`), `/messages/{id}/feedback`, `/orders…`;
admin: `/admin/overview` (platform-wide numbers for the admin landing page, aggregated in core), `/admin/settings`, `/admin/provider-keys/{provider}`, `/admin/models`, `/admin/conversations`,
`/admin/feedback/stats`, `/admin/users`, `/admin/users/{id}/summary`.

Chat is for diners: `POST /chat` and `POST /conversations` return **403 `admin_cannot_chat`** for a
`platform_admin` token (admin endpoints are unchanged). Chat `error` events carry a message in the UI
language (English or Saudi Arabic). User and assistant messages (with the turn's tool calls) are logged
through core for the admin views.

## Run locally

```sh
uv sync
cp .env.example .env              # fill in values
uv run uvicorn foodies_agent.server:app --reload --port 8000
uv run pytest                     # unit tests (no network)
uv run python scripts/smoke.py    # live conversation against the real model + database
```

The smoke script and the evals sign in as demo users with `DEMO_PASSWORD` from the environment (the password is
provided privately; nothing is hard-coded). The smoke script checks that a recommendation at a second restaurant cites the
cross-restaurant reason, that "what's the weather" is refused, and that a changed preference supersedes
the old one. It cleans up after itself (`--keep` to keep the conversations).

## Run with Docker

```sh
docker build -t foodies-agent .
docker run --rm -p 8080:8080 --env-file .env foodies-agent   # http://localhost:8080/health
```

Two stages on `python:3.12-slim`: uv installs the locked dependencies (including foodies-core from its git tag)
into a virtualenv, and the runtime image runs only that virtualenv as a non-root user. Everything is configured
through runtime environment variables (the table below; nothing is baked into the image). `PORT` defaults to
`8080`; `MALLOC_ARENA_MAX=2` and `LITELLM_LOCAL_MODEL_COST_MAP=True` are preset. The image has a health check on
`/health`. Render still deploys natively from `render.yaml`; the Dockerfile is an extra way to run it.

**Everything together, fully local (no private keys).** Clone the five repos side by side, start a local
Supabase, and bring your own LLM key (OpenRouter by default). Verified end to end:

```sh
for r in foodies-db foodies-core foodies-agent foodies-web foodies-docs; do git clone https://github.com/Mateeb11/$r.git; done
cd foodies-db && supabase start                                   # migrations + seed (demo accounts, 10 restaurants)
cd ../foodies-agent && OPENROUTER_API_KEY=<your key> scripts/local-env.sh   # writes .env from `supabase status`
docker compose up --build -d                                      # wait for curl http://localhost:8080/health
cd ../foodies-db && docker build -t foodies-db-migrator .         # optional: the personas' recorded demo history
docker run --rm --add-host=host.docker.internal:host-gateway \
  -e DATABASE_URL=postgresql://postgres:postgres@host.docker.internal:54322/postgres \
  -e DEMO_DATA=true foodies-db-migrator
```

Open http://localhost:8081 (app) and http://localhost:3001 (docs) and sign in as `layla@foodies.demo` with the
**local** seed password `Foodies#2026` (local database only). Stop with `docker compose down` here and
`supabase stop` in `foodies-db`. `scripts/local-env.sh` points the containers at `host.docker.internal` and the
browser at `WEB_SUPABASE_URL=http://127.0.0.1:54321`. For Anthropic, OpenAI or Gemini instead of OpenRouter, sign
in as `admin@foodies.demo` and set the provider, model and key in the admin settings. A copy-paste prompt for your
AI coding agent (Claude Code, Cursor, ...) that does all of this is on the docs page
[Run with Docker](https://foodies-docs.vercel.app/docs/run-with-docker).

**Against a hosted Supabase project.** Clone `foodies-agent`, `foodies-web` and `foodies-docs` side by side, fill
in `.env` here (`cp .env.example .env`), then:

```sh
docker compose up --build    # web http://localhost:8081 · agent http://localhost:8080 · docs http://localhost:3001
docker compose down
```

`compose.yaml` builds the agent from this repo and the web app and docs from `../foodies-web` and
`../foodies-docs`. The web image is built with `WEB_SUPABASE_URL` (or `SUPABASE_URL`) / `SUPABASE_ANON_KEY` and
`VITE_AGENT_URL=http://localhost:8080`, and the agent gets `ALLOWED_ORIGINS=http://localhost:8081` so the browser
can call it.

## Evaluation

`evals/` holds an end-to-end eval suite. It has real conversations over HTTP against the real model,
database and menus, scored mostly by deterministic checks: SSE tool calls, card ids, prices against the
menu table, `/me/memory`, and API status codes. A yes/no LLM judge is used only where meaning matters. It
covers grounding, allergen safety, preference gathering, memory across conversations, evolving
preferences, isolation between users, cross-restaurant recommendations (with a profile vs cold-start
ranking table), policy (off-topic, prompt injection, hostile admin persona), ordering and Arabic.

Latest results: [`evals/RESULTS.md`](evals/RESULTS.md). The headline run is against the deployed agent (Render,
`--parallel 4`, 3 runs per case) on the default model, **Gemini Flash-Lite**, with the personas' real tester
history. It passed **68/71 runs (96%)**. Grounding held on 65/66 turns, with **0** allergen or diet violations
in 63 audited turns (allergies, diets and dairy-free style hard dislikes). Turn latency was p50 3.7 s and p95
4.5 s (a full streamed turn, tools included). The three failures are phrasing, not safety: twice the reply
paraphrased Reem's cross-restaurant reason instead of citing Najd Kitchen, and once an Arabic reply named a
"kebab" that Tandoor House doesn't have. The earlier run on Gemini Flash with the seed data passed 71/71, and
an earlier local run is in [`evals/RESULTS-local.md`](evals/RESULTS-local.md). Run it with
`uv run python evals/run.py` (`--url` for a deployed agent); see [`evals/README.md`](evals/README.md).

## Environment variables

| Var | Purpose |
|---|---|
| `SUPABASE_URL`, `SUPABASE_ANON_KEY` | core client per user (RLS) |
| `SUPABASE_SERVICE_ROLE_KEY` | settings + Vault provider keys only (server side) |
| `SUPABASE_JWKS_URL` | token verification |
| `SUPABASE_DB_URL` | ADK sessions (session pooler, port 5432); empty = in-memory sessions |
| `WEB_SUPABASE_URL` | docker compose only: the Supabase URL baked into the web build when the browser needs a different address than the agent (local Supabase) |
| `OPENROUTER_API_KEY` | platform key for the default provider |
| `ALLOWED_ORIGINS` | comma-separated CORS origins |
| `MAX_CONCURRENT_TURNS` | model turns run at once (default 4); later ones wait with keep-alive pings |
| `MALLOC_ARENA_MAX=2`, `LITELLM_LOCAL_MODEL_COST_MAP=True` | set on Render: less native-memory fragmentation; no model-price download at start |

## Deploy on Render

`render.yaml` defines a free Python web service: build `pip install uv && uv sync --frozen --no-dev`, start
`.venv/bin/uvicorn foodies_agent.server:app --host 0.0.0.0 --port $PORT`, health check `/health`. Set the
environment variables above in the dashboard (`ALLOWED_ORIGINS` must include the web app's URL). The free
tier sleeps when idle; the first request can take about 50 s. Live: https://foodies-agent.onrender.com
(region Frankfurt, next to the Supabase project).

## Performance

Measured on the deployed free instance (512 MB, 0.1 CPU, Frankfurt) as an empty user, turn
"I'm at Tandoor House, what should I get?", time from request to the final `message` event.

| | Before | After |
|---|---|---|
| LLM round trips | 4 (`find_restaurant` → `set_current_restaurant` → `recommend` → answer) | 2 (`recommend(restaurant=…)` → answer) |
| Warm turn (first text / done) | ~8–9 s / 9.6–10.6 s | ~4 s / 4.7–5.8 s |
| First turn after a deploy | 23.9 s (6.4 s before the model even ran) | 9.8 s (startup warm-up) |
| Parallel turns | 502s during the eval run (instance at its 512 MB limit, restarted) | 3 × 4 parallel: all 200, 6.5–9 s; 2 × 8 parallel: all 200, 6.6–15.5 s (4 run, 4 queue) |
| Memory (Render metric) | ~475 MB after light use, climbing to the 512 MiB limit (537 MB) under load | 350 MB after warm-up, flat at 411–414 MB after 20 parallel turns + 450 REST calls |

Model round trips dominate a turn (~1.5–2 s each to first token); tools and database work are under 15 %.

**The 502 incident.** During an eval run the instance hit its 512 MiB limit, stalled, failed its health check
and was restarted (~45 s on 0.1 CPU). Root cause: every request built a new Supabase client — two httpx
clients with their own TLS contexts that were never closed — so ~70 TLS contexts were alive under load.
Fixes:

- one shared HTTP/2 client for all Supabase requests (`agent.http_client()`);
- `recommend` / `search_menu` accept the restaurant name (4 → 2 model round trips);
- the taste profile is loaded once per turn, and `prepare` runs its reads concurrently;
- at most 4 model turns at once (`MAX_CONCURRENT_TURNS`); more wait instead of piling up memory;
- `MALLOC_ARENA_MAX=2`, `LITELLM_LOCAL_MODEL_COST_MAP=True`, and a background warm-up at startup.

## Known limitations

- One process on a 512 MB instance: LiteLLM + ADK alone use ~370 MB, so there is little headroom.
- Long conversations replay the whole ADK session; no event compaction yet.
- Settings and the agent are cached per process; with several instances an admin change takes up to 30 s
  to reach each one.
- The policy is a prompt, not a guarantee: scope, allergen and confirmation rules are reinforced in code
  where it matters (allergen filtering in core, `confirm_order` absent with GenUI, RLS underneath), but a
  determined user may still get an off-topic sentence out of the model.
- `/admin/models` only lists OpenRouter models live; other providers get a short static suggestion list.
