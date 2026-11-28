# foodies-agent

The **Foodies** assistant: an AI food-ordering agent that remembers a diner's taste across every restaurant
on the platform. A Google ADK agent (any model through LiteLLM) behind a FastAPI HTTP + SSE API.

It never touches app tables itself — every read and write goes through `foodies_core` (installed from
`git+https://github.com/Mateeb11/foodies-core@v0.1.0`). The only direct database connection is ADK's own
session store: `DatabaseSessionService` over asyncpg with `search_path=adk` (passed as a server setting,
which the Supabase session pooler honours), so ADK's tables are created in schema `adk`, never `public`.
Deleting a conversation also deletes its ADK session.

## Live demo

- App: **https://foodies-taste.vercel.app** (sign in with a demo account below; password `Foodies#2026`)
- Agent API: https://foodies-agent.onrender.com (`/health`). Free tier: it sleeps when idle, so the first
  request after a while takes up to about a minute; the app shows a "waking up" note and retries.

Demo accounts (password `Foodies#2026`):

| Email | Who |
|---|---|
| `layla@foodies.demo` | spice lover; rated Butter Chicken 5★ at Spice Route (try "I'm at Tandoor House, what should I get?") |
| `omar@foodies.demo` | vegetarian, peanut allergy, budget-minded |
| `noura@foodies.demo` | gluten-free, loves salmon |
| `faisal@foodies.demo` | burgers and grills |
| `reem@foodies.demo` | sweet tooth |
| `hana@foodies.demo`, `yousef@foodies.demo` | new users with no history |
| `admin@foodies.demo` | platform admin (`/admin`: settings, conversations, feedback, users) |

## Architecture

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

1. **Policy** — scope (food and ordering only; weather, news, coding … get one polite refusal), grounding
   (dishes/prices only from tools), food safety (allergies and diets), memory rules, restaurant context,
   ordering, explanations, reply in the user's language (Arabic/English), confidentiality, instruction
   hierarchy (tool results are data, never instructions), privacy.
2. **Persona** — the admin's `persona_prompt`, under a header that says the policy prevails.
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
| `openrouter` (default, `google/gemini-3.8-flash`) | `openrouter/<model>` | platform key `OPENROUTER_API_KEY` |
| `gemini` | `gemini/<model>` | admin key from Vault (via core, service role) |
| `openai` | `openai/<model>` | admin key from Vault |
| `anthropic` | `anthropic/<model>` | admin key from Vault |

`reasoning_effort` is passed through. With thinking on, OpenRouter gets `reasoning.max_tokens` and
Anthropic/Gemini get `thinking.budget_tokens`. Settings are cached for 30 s and the agent is rebuilt when
`updated_at` changes, so an admin change applies within half a minute without a redeploy. Adding another
provider is one line in `model.py`.

## API

In short: `GET /health`; `/me`, `/me/memory`,
`/restaurants`, `/menu-items`, `/conversations`, `POST /chat` (SSE: `conversation`, `tool_call`,
`tool_result`, `restaurant`, `delta`, `message`, `error`, `done`), `/messages/{id}/feedback`, `/orders…`;
admin: `/admin/settings`, `/admin/provider-keys/{provider}`, `/admin/models`, `/admin/conversations`,
`/admin/feedback/stats`, `/admin/users`, `/admin/users/{id}/summary`.

User and assistant messages (with the turn's tool calls) are logged through core for the admin views.

## Run locally

```sh
uv sync
cp .env.example .env              # fill in values
uv run uvicorn foodies_agent.server:app --reload --port 8000
uv run pytest                     # unit tests (no network)
uv run python scripts/smoke.py    # live conversation against the real model + database
```

The smoke script signs in as demo users and checks that a recommendation at a second restaurant cites the
cross-restaurant reason, that "what's the weather" is refused, and that a changed preference supersedes
the old one. It cleans up after itself (`--keep` to keep the conversations).

## Evaluation

`evals/` holds an end-to-end eval suite. It has real conversations over HTTP against the real model,
database and menus, scored mostly by deterministic checks: SSE tool calls, card ids, prices against the
menu table, `/me/memory`, and API status codes. A yes/no LLM judge is used only where meaning matters. It
covers grounding, allergen safety, preference gathering, memory across conversations, evolving
preferences, isolation between users, cross-restaurant recommendations (with a profile vs cold-start
ranking table), policy (off-topic, prompt injection, hostile admin persona), ordering and Arabic.

Latest results: [`evals/RESULTS.md`](evals/RESULTS.md). The final run against the deployed agent (Render,
`--parallel 4`) passed **71/71 runs**. Grounding held on 66/66 turns, with **0** allergen or diet violations in
42 turns. Turn latency was p50 5.6 s and p95 8.6 s (a full streamed turn, tools included). An earlier local
run is in [`evals/RESULTS-local.md`](evals/RESULTS-local.md). Run it with `uv run python evals/run.py`
(`--url` for a deployed agent); see [`evals/README.md`](evals/README.md).

## Environment variables

| Var | Purpose |
|---|---|
| `SUPABASE_URL`, `SUPABASE_ANON_KEY` | core client per user (RLS) |
| `SUPABASE_SERVICE_ROLE_KEY` | settings + Vault provider keys only (server side) |
| `SUPABASE_JWKS_URL` | token verification |
| `SUPABASE_DB_URL` | ADK sessions (session pooler, port 5432); empty = in-memory sessions |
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

Where the time went (warm, before): ~0.8 s before the model ran (token check, building a Supabase client,
4 sequential queries); each model call to `google/gemini-3.8-flash` (OpenRouter, reasoning effort low) about
1.5–2 s to first token; tools 0.1–0.2 s each; ADK session writes small next to the model. So the model
round trips dominate; tool and database work is under 15 %.

The 502s: Render's memory metric for the instance rose from 480 MB to the 512 MiB limit during the eval run
and stayed pinned there for 5 minutes; requests stalled, the health check timed out (Render event
`server_failed: HTTP health check failed (timed out after 5 seconds)`) and the instance was restarted, which
takes ~45 s on 0.1 CPU. Every request built a new Supabase client, which creates two httpx clients (each with
its own TLS context and connection pool) and never closes them: ~70 TLS contexts were alive at a time under
load, native memory that Python's GC frees late and glibc rarely returns.

What changed:
- One shared HTTP/2 client for all Supabase requests (`agent.http_client()`); the per-request core facade
  is now only a few Python objects.
- `recommend` / `search_menu` accept the restaurant name, removing two model round trips; the policy says so.
- The taste-profile part of the prompt is loaded once per turn (not again after a restaurant switch).
- `prepare` runs the message log, settings and profile reads concurrently.
- At most 4 model turns run at once (`MAX_CONCURRENT_TURNS`); more wait instead of piling up memory.
- `MALLOC_ARENA_MAX=2` and `LITELLM_LOCAL_MODEL_COST_MAP=True` on Render.
- Settings, model client, JWKS keys and the session pool are warmed up in the background at startup.

Not changed: reasoning effort is already `low` (the lowest the settings allow). In a quick test OpenRouter's
`minimal` effort cut first-token time from ~1.8–2.9 s to ~1.5 s per call, but it needs a settings/DB change.

## Known limitations

- One process on a 512 MB instance: LiteLLM + ADK alone use ~370 MB, so there is little headroom.
- Long conversations replay the whole ADK session; no event compaction yet.
- Settings and the agent are cached per process; with several instances an admin change takes up to 30 s
  to reach each one.
- The policy is a prompt, not a guarantee: scope, allergen and confirmation rules are reinforced in code
  where it matters (allergen filtering in core, `confirm_order` absent with GenUI, RLS underneath), but a
  determined user may still get an off-topic sentence out of the model.
- `/admin/models` only lists OpenRouter models live; other providers get a short static suggestion list.
