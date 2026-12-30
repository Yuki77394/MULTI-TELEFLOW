"""
saas/plan_catalog.py
────────────────────
Central configuration of the paid subscription plans.

Every purchasable plan is defined ONCE here — display name, duration in
months, display-only price and the route limit it grants. The catalog is
seeded into the ``saas_plans`` table on every startup
(:func:`ensure_catalog_plans`, idempotent), so the customer
◆ Subscription Plans screen, the purchase flow and the Owner Console always
show exactly these plans. Change a value here and restart the bot — plan ids
and every existing subscription row are never touched.

Pricing reference: the Livegram Pro price sheet reduced by exactly 50%.

Payment processing is deliberately NOT implemented. Selecting a plan only
records a *pending* request and points the customer to the developer
(✉ Contact Developer → direct private chat with OWNER_ID); the owner then
activates the subscription manually from the Owner Console.
"""

DAYS_PER_MONTH = 30

# name       — plan identity (DB row, button label, owner assignment)
# months     — duration the owner's Approve / Assign buttons activate
# price      — display only (what the customer is asked to pay the developer)
# max_routes — plan limit enforced by saas.authz.check_route_limit
PLANS = [
    {"name": "1 Month",  "months": 1,  "price": "$4.29",  "max_routes": 10},
    {"name": "2 Months", "months": 2,  "price": "$8.58",  "max_routes": 15},
    {"name": "3 Months", "months": 3,  "price": "$10.73", "max_routes": 20},
    {"name": "6 Months", "months": 6,  "price": "$19.32", "max_routes": 30},
    {"name": "9 Months", "months": 9,  "price": "$38.61", "max_routes": 40},
    {"name": "12 Months", "months": 12, "price": "$34.34", "max_routes": 60},
]


def plan_by_name(name):
    """The catalog entry for a plan name (None when not a catalog plan)."""
    for entry in PLANS:
        if entry["name"] == name:
            return entry
    return None


def duration_days(plan) -> int:
    """How many days the plan's own duration is (catalog months × 30).
    Plans outside the catalog default to one month."""
    entry = plan_by_name((plan or {}).get("name")) if isinstance(plan, dict) else None
    return int(entry["months"]) * DAYS_PER_MONTH if entry else DAYS_PER_MONTH


def ensure_catalog_plans():
    """Create the catalog plans in ``saas_plans`` or refresh their price and
    route limit to match this file. Idempotent and additive: the Internal and
    default plans, owner-created plans and every existing subscription row
    are left untouched (plan ids never change). Returns the catalog rows."""
    from saas import store
    rows = []
    for entry in PLANS:
        row = store.get_plan_by_name(entry["name"])
        if row is None:
            store.create_plan(entry["name"], max_routes=entry["max_routes"],
                              trial_days=0, price_note=entry["price"], active=True)
        elif (row.get("price_note") != entry["price"]
              or int(row.get("max_routes") or 0) != int(entry["max_routes"])):
            store.update_plan(row["id"], max_routes=entry["max_routes"],
                              price_note=entry["price"])
        rows.append(store.get_plan_by_name(entry["name"]))
    return rows


def purchasable_plans():
    """Active, priced plans the customer can select in ◆ Subscription Plans:
    the six catalog plans in catalog order, then any other priced plan the
    owner added. The Internal plan and unpriced (internal-assignment) plans
    are never offered for purchase."""
    from saas import store
    priced = {p["name"]: p for p in store.list_plans(active_only=True)
              if p.get("name") != "Internal" and p.get("price_note")}
    out = [priced.pop(entry["name"]) for entry in PLANS if entry["name"] in priced]
    out += sorted(priced.values(), key=lambda p: p.get("id") or 0)
    return out
