# UI Corrections & Coloured Keyboard — Change Report

Final UI correction round. No redesign: the existing interface, button
positions and navigation are preserved; only the issues listed below were
fixed.

## Framework note (important)

The repository is built on **Telethon**, not Pyrogram (`requirements.txt`:
`telethon>=1.46.0`). The installed Telethon 1.46 ships Telegram's current
MTProto layer, which natively exposes both requested features:

* **Native user-profile button** — raw constructor
  `KeyboardInlineButton(text, InlineButtonTypeUserProfile(user_id), style)`.
* **Button colours** — `KeyboardButtonStyle(bg_primary, bg_danger,
  bg_success)`; Telethon's `Button` helper accepts
  `style='primary' | 'success' | 'danger'`.

So no dependency switch was needed — only the version pin was raised from
`telethon>=1.35.0` to `telethon>=1.46.0` (older layers have neither the
style nor the profile constructors). Sessions, filters, callbacks and all
bot functionality are untouched.

## 1. Duplicate buttons removed

The /start main-menu keyboard no longer carries a second copy of the
contact buttons at the bottom. The customer keyboard now has exactly one
`✉ CONTACT OWNER` and one `♛ OWNER CONSOLE`, placed as the FIRST row (the
top), followed by the four original menu rows (My Routes / Add Route /
Join Channel / Subscription / My Channels / Usage / Help & Setup / Status)
— structurally the original menu. The platform owner's `♛ Owner Console`
(administrative console, `own:menu`) is unchanged.

## 2. Subscription screen label

`◆ SUBSCRIPTION PLANS` → `◆ PLAN` — compact, same two-column row
(`◉ USAGE | ◆ PLAN`), no overflow. Below it the existing `✉ CONTACT OWNER`
and `◄ MAIN MENU` navigation. No other button was added or renamed.

## 3. Native user-profile contact buttons

`tg://user?id=…` URL buttons are gone. `✉ CONTACT OWNER`, `♛ OWNER CONSOLE`
and `✉ CONTACT DEVELOPER` are native Telegram user-profile buttons
(`InlineButtonTypeUserProfile`) built from the configured `OWNER_ID`:

* numeric `OWNER_ID` → used directly;
* `OWNER_ID`/`OWNER_USERNAME` given as a @username → resolved once through
  the shared account (`resolve_owner_profile_id`, cached);
* nothing resolvable → graceful single in-bot relay button (`sa:contact`),
  never a URL button.

No URL buttons, no `callback_data` simulation, no intermediate message.
Implementation: `core/typography.py::Button.user_profile` +
`saas/dashboard_helpers.py`.

## 4. Emoji audit (facts)

A character-by-character diff against the original repository shows the
subscription overhaul introduced **no emojis** — every glyph it added
(✉ ◀ ◇ ◔ ◈ ◷ …) is part of the repository's existing symbol vocabulary.
The audit found exactly one true emoji in bot UI text: a pre-existing 🔥
inside a `/help` example, now replaced with `▲`. What remains by design:

* `❔ Help & Setup` — pre-existing, part of the original design language
  (can be swapped on request);
* `modules/auto_react.py` — the reaction set sent through Telegram's
  reaction API (reactions are emojis by definition; functional, not UI).

## 5. Coloured buttons (corrected allocation)

One central implementation: `core/typography.py`'s `Button` wrapper maps
every button to its purpose colour, inferred from whole-word label
matching (so *Backup* ≠ *back*, *Unblock* ≠ *block*) in strict
**RED > GREEN > BLUE** priority; explicit `style=` overrides win:

* **RED (danger)** — back / cancel / exit actions and destructive or
  rejection operations: every *Back* / *Back to …* button (incl. ◀ Back to
  Plans, Back to Subscription), Cancel (wizards and confirmations), Stop,
  Reset Settings, Delete (Rule / Route / Target / Button), Remove, Clear,
  Deauthorize, Reject Request, Suspend, Block, Cancel sub, "Yes, delete"
  confirmations.
* **GREEN (success)** — special, administrative and important actions:
  Owner Console, Contact Owner, Contact Developer, Approve, Activate,
  Renew, Trial, Resume, Unblock, Add (Route / Rule / Button / Super User /
  Target …), Join Channel / Join Chat, Connect Another, Duplicate, Backup
  to Saved Msgs, Start Copy, Use as Source / Use as Target, the six
  plan-selection buttons (purchase / request plan), Enable.
* **BLUE (primary)** — ordinary navigation and information: Main Menu, My
  Routes, My Channels, Subscription, PLAN, Usage, Status, Help & Setup,
  Refresh, pagination (Previous / Next), Console / Customers / Requests /
  Routes / Logs / Users, view/detail screens, settings toggles and
  set-value wizards.

Notes on deliberate edge classifications (actual purpose, per the priority
rule): the two *Remove all links / Remove original text* text-transform
**toggles** are BLUE (they configure forwarding, they do not delete
anything); *Pause* is BLUE (a reversible state toggle — Stop, which aborts
a running operation, is RED); the destructive confirmation **Yes** buttons
are RED (destructive wins over "confirm" per the priority rule).

The bot uses inline keyboards exclusively (no reply keyboards exist in the
codebase); reply-keyboard styling is available through the same wrapper if
one is ever added. Labels were not changed to accommodate colours.

## Testing

`pytest tests/` — **344 passed, 2 skipped** (previous round: 336), including
new tests for: the compact PLAN label, exactly one contact pair at the top
of the menu, native profile buttons targeting OWNER_ID (numeric and
username-resolved), no URL buttons anywhere, and the colour allocation
(blue/green/red) on the subscription, owner-console and route screens.
`python3 -I verify_screens.py` renders every screen of the workflow with
its colours and verifies all navigation end-to-end.

## Files changed this round

| File | Change |
|------|--------|
| `core/typography.py` | `style` support (primary/success/danger), purpose inference, `Button.user_profile` |
| `assistant/menu.py` | contact pair moved to the top (single copy), async menu builder |
| `saas/dashboard_helpers.py` | native profile buttons, `◆ PLAN` label, relay fallback |
| `assistant/saas_dashboard.py` | pre-resolved contact rows, docstring |
| `assistant/owner_dashboard.py` | green Assign buttons, PLAN wording |
| `assistant/callbacks.py` | async main-menu render |
| `assistant/x10_dashboard.py` | red delete-button, `_b` style param |
| `commands/help.py` | 🔥 example → `▲` |
| `requirements.txt` | `telethon>=1.46.0` |
| `tests/*` | updated + new colour/profile/no-duplicate tests |
| `README.md`, `SUBSCRIPTION_OVERHAUL.md`, `UI_CORRECTIONS.md` | docs |
