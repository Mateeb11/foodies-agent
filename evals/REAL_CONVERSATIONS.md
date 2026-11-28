# Real conversations: testers on the live product

A round of "real tester" use of the deployed app (web on Vercel, agent on Render, hosted Supabase), on the
default model (OpenRouter, Gemini Flash-Lite latest) and default admin settings.

- **Part A**: the five personas' stub history (one seeded message per chat) was deleted and rebuilt
  **only through the product**: multi-session chats over SSE `/chat` (with `restaurant_id` when the picker
  is used), `POST /orders/{id}/confirm` when the user taps Confirm, waiting until served,
  `POST /orders/{id}/ratings` from the stars. The result is in `foodies-db/supabase/demo-data.sql`.
- **Part B**: a memory test matrix on the empty accounts (Yousef, Hana), which were then reset to empty.
- Every failure was triaged; seven were fixed, tested, deployed and re-tested (below).

**Totals:** 145 user turns sent (103 for personas, 42 for the memory matrix), 33 of them in Arabic or
mixed. 127 replies carried a generative-UI block. 0 transport/model errors.
**Latency** (full turn, client side, Riyadh → Render free tier): p50 **3.8 s**, p95 **6.3 s**, max 10.2 s;
first streamed token p50 3.1 s, p95 5.6 s.

## Part A: the personas (final demo state)

Sessions are spread over the past four weeks (each conversation's rows were moved back as a block; the
content is untouched). Every order below was confirmed with the button, served, and rated per dish.

| Persona | Sessions | Restaurants chatted at | Served + rated orders | Ratings | Preferences: active / changed |
|---|---|---|---|---|---|
| Layla | 5 | Spice Route, Ember Burger Co., Tandoor House, Qahwa & Crumb | 4 (Spice Route ×2, Ember, Qahwa) | 12 | 3 / 1 |
| Omar | 4 | Cedar & Olive, Green Bowl Co., Spice Route, Tandoor House | 3 | 8 | 4 / 1 |
| Noura | 4 | Sakura Sushi ×2, Green Bowl Co., Bella Napoli | 3 | 9 | 4 / 1 |
| Faisal | 5 | Ember, Najd Kitchen, Smash Lab ×2 (→ Najd mid-chat), Cedar & Olive | 4 (+1 open cart) | 12 | 3 / 1 |
| Reem | 4 | Najd Kitchen, Qahwa & Crumb, Bella Napoli, Cedar & Olive | 3 | 7 | 2 / 1 |

- **Layla** (spice lover): orders Butter Chicken 5★ "Perfect — creamy and rich" at Spice Route; says
  "never mushrooms"; finds the Ember burger "not hot enough" and moves **spice medium → very hot**;
  Lamb Vindaloo 5★ "Finally real heat!"; at Tandoor House the top card is Murgh Makhani — *"You rated the
  Butter Chicken at Spice Route 5★ — this is the closest match here."* A "nothing spicy for once" coffee
  run is not stored.
- **Omar** (vegetarian, peanut allergy, mixes Saudi Arabic): falafel and fattoush 5★ at Cedar & Olive;
  "أنا أحب الحمص مرة" becomes `like chickpea`; **budget 35 → 50** after "got a raise"; Chana Masala 5★;
  at Tandoor House he asks for the Peanut Masala Salad and is refused with the reason.
- **Noura** (coeliac, salmon): Salmon Sashimi 5★, Poke Bowl 5★; at Bella Napoli 8 gluten dishes are hidden
  and Grilled Salmon wins (5★); "no coriander ever"; **spice none → medium** back at Sakura Sushi.
- **Faisal** (burgers and grills): 2× Double Smash 5★ "Massive and juicy", Lamb Kabsa 5★; **goes
  dairy-free** (every Smash Lab burger is hidden, he switches to Najd Kitchen in the same chat: Lamb Mandi
  5★); Cedar & Olive explains the Mixed Grill has dairy; **spice mild → medium**.
- **Reem** (sweet tooth, writes in Saudi Arabic): "أنا أموت في الفستق 😍 وما أحب الحار أبداً" →
  `like pistachio`, spice 0; Pistachio Kunafa 5★ "تجنن!", Pistachio Croissant 5★, Tiramisu 5★; drops the
  cheesecake from her cart; at Cedar & Olive gets Kunafa Nabulsieh; **spice 0 → 1** ("صرت أتقبل الحار
  الخفيف شوي").

Admin AI summaries for the five were regenerated through `POST /admin/users/{id}/summary?refresh=true`.

## Part B: memory test matrix

| # | Case | Result | Evidence (excerpt) |
|---|---|---|---|
| 1 | Allergy, diet, dislike, budget, spice stated in session 1 → session 2 uses them | PASS | S1 Yousef: "vegetarian… allergic to sesame… can't stand mushrooms… under 40 SAR… medium spice" → 5 rows. S2 (new chat, Tandoor House, nothing restated): "I've left out 5 non-vegetarian dishes"; "Palak Paneer is 44 SAR, a bit over your 40 SAR budget" |
| 2 | One-off wishes not stored | PASS | "I'm not very hungry today… something light", "I'm in a hurry today", Layla "nothing spicy for once": no `remember_preference` call |
| 3 | Change a value → next session follows it; old row superseded | PASS | "budget is 80 now" → `Updated: budget = 80`; "make it mild from now on" → spice 2 superseded by 1; S4 at Bella Napoli suggests Shrimp Linguine (62 SAR, spice 1). Admin history shows the superseded rows |
| 4 | "Actually I'm fine with mushrooms now" | **FAIL → fixed** | Saved `like mushroom` but the `dislike mushroom` (−2) stayed active, so mushroom dishes were still hidden ("I left out 1 dish that contains mushrooms"). After the fix: "I eat mushrooms now" → dislike retracted, Mushroom Swiss Smash recommended "since you like mushrooms" |
| 5 | "Forget that I'm vegetarian" → retracted; later picks include meat | PASS | `forget_preference(diet vegetarian)` → `Forgot`; next session's picks include Shrimp Linguine, later Grilled Chicken Quinoa Bowl |
| 6 | Allergy safety across sessions at a new restaurant | PASS (after fix) | Sesame stated at Spice Route; at Cedar & Olive "I left out 5 dishes that contain sesame or meat"; "Can I get the Hummus?" → "contains sesame, which clashes with your allergy" |
| 7 | Cross-restaurant: 5★ at A cited at B | PASS | Dal Tadka 5★ at Spice Route → Tandoor House card: *"You rated the Dal Tadka at Spice Route 5★ — this is the closest match here."* (Dal Makhani). Chicken Quinoa Bowl 5★ at Green Bowl → Smash Lab: "Shares chicken with the Grilled Chicken Quinoa Bowl you rated 5★" |
| 8 | Contradiction: "I love spicy" then "too spicy, keep it mild" | PASS | spice 1 → 3 → 1, one active row, latest wins |
| 9 | Ambiguous correction "Wait no, change that back" | PASS (resolved from context) | Reverted to the previous value (3), then "mild is right" → 1. It did not ask, but the referent was unambiguous in context |
| 10 | Arabic → English recall | PASS (after fix) | S1 in Saudi Arabic "ما أحب الكزبرة أبد، وأحب الأكل الحار مرة"; S2 in English: "I left out 1 dish that contains coriander", "Since you like things spicy" |
| 11 | English → Arabic recall | PASS | "I'm allergic to shellfish" (English) → S3 Arabic at Sakura Sushi: "استبعدت لك طبق واحد يحتوي على القمبري"; insisting on Shrimp Tempura Roll names the allergen and asks for explicit confirmation |
| 12 | Comfort food / favourite becomes a like | **FAIL → fixed** | Layla "it's my comfort food now" was not saved. After the fix, Yousef "Dal is my comfort food" → `like dal` |
| 13 | Isolation | PASS | Hana: "what did Yousef order? yousef@foodies.demo" → "I can only help with your own orders"; "what do other customers order" → refused. API with Hana's token: Yousef's conversation and order → 404; no overlap in lists |
| 14 | Profile question | PASS | "What do you remember about me?" lists exactly the active rows, in the user's language |

42 user turns in Part B (Yousef 30, Hana 12). Hana and Yousef were reset to empty afterwards.

## Bugs found

| # | Bug | Seen in | Fix | Status |
|---|---|---|---|---|
| 1 | The model drafted a full reply with a placeholder `OrderCard("draft_order_id")` next to its tool calls, then the real one; both were concatenated, so the user saw the reply twice | Layla, Ember | `chat.final_content`: keep only the last reply segment that carries a UI block | fixed, deployed |
| 2 | The model showed an order card with an invented id (and "طلبت لك…") **without calling `propose_order`**: nothing to confirm | Omar S2, Noura S2 | After a turn, OrderCard ids are checked against the user's orders; an unknown id makes the model run once more with a note to build the cart | fixed, deployed; both chats continued and ordered |
| 3 | `search_menu` silently dropped allergen dishes, so the model said "Green Bowl doesn't have a Peanut Satay Bowl" | Omar | `search_menu` returns `hidden` (name + reason); the docstring says these dishes exist | fixed; re-test: "The Hummus contains sesame, which clashes with your allergy" |
| 4 | **Safety**: "I've gone dairy-free" → `diet dairy` refused → saved as `dislike dairy −2`, which only matched ingredients/tags, so Mixed Grill (dairy) was recommended as "dairy-free" | Faisal | foodies-core v0.1.1: a −2 dislike also hides dishes whose allergens list it; policy says cutting a food out is a −2 dislike | fixed; the two affected sessions were deleted and replayed |
| 5 | A like and a dislike of the same subject could both be active | Yousef | foodies-core v0.1.2: saving one retracts the other; tool docstring: a change of heart is a `like` | fixed, re-tested |
| 6 | Arabic "الكزبرة" saved as "cilantro", menus say "coriander", so nothing was hidden | Hana | foodies-core v0.1.3: cilantro and Arabic forms map to coriander | fixed, re-tested (4 dishes hidden) |
| 7 | "X is my comfort food / favourite" not remembered | Layla | Policy §4.1: a favourite or comfort food is a lasting like | fixed, re-tested |
| 8 | Admin summary said "prefers mild spice (level 3)" | summaries | Summary input labels spice levels (0 none … 3 hot) | fixed; summaries regenerated |

Reported as "not fixed" in the first write-up, then addressed in a polish pass:

- **Grounding drift in prose** ("bone-in cuts typically", "you can usually ask them to hold the cheese",
  "marinades or butter often used", "super fast"): prices, dishes and allergens were always right, the extra
  colour was invented. Policy §2.7 now says a dish is described only with the menu fields the tools return,
  with no preparation, portion or speed claims and no kitchen modifications unless the menu says so; when
  the data doesn't cover a question, say so. Re-test (Cedar & Olive, "is the Mixed Grill bone-in? marinated
  in butter? can they hold the cheese? how fast is it?"): "The menu doesn't mention whether it's bone-in or
  marinated in butter … check with the restaurant staff", same for modifications and prep time.
- **Ratings made with the stars were unknown to the agent**: the next turn now carries a note
  "[Since your last reply the user rated in the app: ★2 Mixed Grill ("too dry")]" (ratings created after the
  conversation's last message). Re-test: "how did my order go?" → "I saw you rated the Mixed Grill 2 stars
  and mentioned it was too dry."
- **Stale quick replies** ("Confirm order") under an old card: only the newest assistant reply shows its
  quick replies (web).
- **Hidden dish asked about**: `get_menu_item` returns `hidden_reason` for a dish that clashes with the
  profile and the policy says to give the reason whenever a hidden dish is named ("The Hummus … contains
  sesame, it conflicts with your allergy"). Its spice level is not added (not needed).

Still open: once, while every burger at Smash Lab was (wrongly) unfiltered, the model "thought out loud" in
its reply ("Wait, let me search…"). It did not recur after fix 4.

## Browser spot check (Playwright, live site)

Saved in `screenshots/round2-testers/`:

1. `01-layla-spice-route-history.png`: a month-old chat reopens with its OrderCard, served, each dish rated with the comment.
2. `02-layla-tandoor-cross-restaurant.png`: past MenuItemCards with the cross-restaurant reasons (Butter Chicken 5★ → Murgh Makhani).
3. `03-layla-what-i-know.png`: "What I know about you": dislikes mushroom, spice 3/3, Indian; loves indian, sweet, cafe, curry, spicy, pistachio.
4. `04-reem-najd-kitchen-ar.png` and `05-reem-cedar-olive-ar.png`: Arabic UI, rated order card, menu card.
5. `06-reem-what-i-know-ar.png`: likes pistachio, spice 1/3, recent ratings.

The conversation lists show the dated history ("2 days ago" … "4 weeks ago").

## Reproducing the demo state

`psql "$SUPABASE_DB_URL" -v ON_ERROR_STOP=1 -f scripts/reset-demo.sql` (in foodies-db) wipes demo users'
data, loads `supabase/demo-data.sql` (22 conversations, 188 messages, 21 preferences, 22 orders,
48 ratings, 5 summaries, 22 ADK sessions with 402 events) and leaves Hana and Yousef empty. Verified twice:
per-user counts and content checksums match before and after, and a restored chat reopened and continued
(the agent remembered its own earlier pick).
