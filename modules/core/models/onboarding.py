# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.q_expression_utils import eval_q
import importlib


def _eval_context(env):
    """The bare names an onboarding ``check_filter`` may reference — the same set the
    security layer exposes to record-rule Q-strings, so authors reuse one dialect
    (``uid``, ``cid``/``company_id``, ``cids``). ``contact_id`` is carried for parity
    even though core has no per-request contact handle (it stays ``None``)."""
    company_ids = env.active_company_ids or []
    return {
        "Q": Q,
        "uid": env.user_id,
        # The company being acted for — same binding the security layer gives these names,
        # which is the point of reusing the dialect. `cids` stays the whole visible set.
        "cid": env.company_id,
        "company_id": env.company_id,
        "cids": company_ids,
        "contact_id": None,
    }


async def _root_menu_identifier(app_menu, action):
    """Resolve the root app-menu identifier a step's CTA should open under. For a per-app
    step the owning ``app`` menu IS (an ancestor of) the root; for an account-basics step
    (no app) we find a menu that hosts the action. Returns the root menu's identifier, or
    None when the action isn't reachable from any menu."""
    UiMenu = get_model("UiMenu")
    menu = app_menu
    if menu is None and action is not None:
        menu = await UiMenu.filter(action__id__eq=action.id).order_by("sequence ASC").first()
    # Walk parents to the root (root menus have no parent).
    guard = 0
    while menu is not None and guard < 50:
        await menu.fetch_related("parent")
        if menu.parent is None:
            return menu.identifier
        menu = menu.parent
        guard += 1
    return None


async def _step_done(step, eval_context) -> bool:
    """Is this step complete for the current user? Completion is DERIVED, never stored:
    a declarative ``check_filter`` Q against ``check_model`` (done = ≥1 matching record
    under the user's ACL), or the ``check_method`` escape hatch. Runs under the user's
    own env (not elevated), so multi-company isolation + record rules apply for free."""
    if step.check_method:
        # Dynamic dispatch by a data-provided ``pkg.module:function`` path — the
        # sanctioned exception to the no-getattr rule (same shape as the migration
        # data-hook resolver): the callable name lives in a stored record, not code,
        # so it genuinely cannot be an explicit attribute access.
        mod_path, _, fn_name = step.check_method.partition(":")
        module = importlib.import_module(mod_path)
        fn = getattr(module, fn_name)
        try:
            return bool(await fn())
        except AccessError:
            # Same guard as the check_model path below: the method reads a model this user can't
            # (a groups-gating hole — e.g. an accounting-setup step evaluated for a user without
            # accounting access) or an enterprise model whose license has lapsed (AccessError /
            # LicenseError) — treat as not-done rather than 500 the home page.
            return False

    if not step.check_model:
        return False

    Model = get_model(step.check_model)
    check_filter = (step.check_filter or "").strip()
    try:
        qs = Model.filter(eval_q(check_filter, eval_context)) if check_filter else Model.filter()
        return await qs.exists()
    except AccessError:
        # The user can't read the check model — either a groups-gating hole (the ACL's
        # AccessRuleError, not their doing) or an enterprise check_model whose license has
        # lapsed (LicenseError) — both AccessErrors. Treat as not-done so the step stays actionable
        # and the home page's Getting Started widget renders rather than 500-ing.
        return False


class OnboardingStep(Model):
    """A single, self-ticking onboarding task ("Create your first product"). Seeded as
    DATA in each module's ``data/`` (loads in production, so overridable per record by
    identifier), never hardcoded — so the account-basics + per-app cards render the union
    of whatever modules are installed, without any aggregate list to maintain."""

    _verbose_name = "Onboarding Step"
    _name_field = "title"
    _order_by = ["sequence ASC", "id ASC"]
    # A step we reword reaches every database where nobody edited it (shipped_revisions.json).
    _shipped_text_fields = ("title", "description")

    title = Char(max_length=255, required=True, description="Title", translate=True)
    description = Text(
        description="Description",
        hint="One line of help shown under the title",
        translate=True,
    )
    icon = Char(max_length=64, description="Icon")

    # NULL app => the global, module-independent "account basics" card. A set app scopes
    # the step to that app's own (lazy, per-app) onboarding, so a many-app tenant never
    # sees an aggregated wall — it onboards the app it's currently in.
    app = ManyToOne(
        "UiMenu",
        related_name="onboarding_steps",
        on_delete="CASCADE",
        description="App",
        hint="Root app menu this step onboards; leave empty for the global account-basics card",
    )
    action = ManyToOne(
        "WindowAction",
        related_name="onboarding_steps",
        on_delete="CASCADE",
        description="Action",
        hint="Window action this step deep-links to",
    )
    sequence = Integer(default=10, description="Sequence")
    groups = ManyToMany(
        "Group",
        related_name="onboarding_steps",
        through="FkOnboardingStepGroup",
        description="Groups",
        hint="Only show this step to members of these groups (empty = everyone)",
    )

    # Completion check — a declarative Q is the norm; check_method is the escape hatch
    # only where a Q can't express "done". check_model is per-record (heterogeneous:
    # Company / Product / User / Invoice…), unlike a view where the model is fixed.
    check_model = Char(
        max_length=255,
        description="Check Model",
        hint="Model the completion check runs against (e.g. Product, Company)",
    )
    check_filter = Text(
        description="Check Filter",
        hint="Q-expression string (same dialect as record rules / view `visible`); done when ≥1 record matches under the user's ACL. Vars: uid, cid, cids.",
    )
    check_method = Char(
        max_length=255,
        description="Check Method",
        hint="Optional `pkg.module:function` returning bool — escape hatch only where a Q can't express completion",
    )

    active = Boolean(default=True, description="Active")

    async def get_cards(cls, app_id: int = None):
        """Onboarding payload for one card: the account-basics card (``app_id`` omitted)
        or a specific app's card. Returns each visible step with its DERIVED completion
        and the user's dismissal state. Called from the home dashboard / app entry via
        the view ``data_method`` path."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        state = user.onboarding_state or {}
        dismissed_steps = set(state.get("dismissed_steps", []))
        card_key = f"app:{app_id}" if app_id else "account_basics"
        if card_key in set(state.get("dismissed_cards", [])):
            return {"card": card_key, "dismissed": True, "steps": []}

        registry_entry = env.user_registry.get(env.user_id) or {}
        user_group_ids = set(registry_entry.get("group_ids", []))

        scope = Q(app__id__eq=app_id) if app_id else Q(app__isnull=True)
        steps = (
            await cls.filter(Q(active=True) & scope)
            .order_by("sequence ASC", "id ASC")
            .prefetch_related("app", "action", "groups")
            .all()
        )

        eval_context = _eval_context(env)
        out = []
        for step in steps:
            step_group_ids = {g.id for g in (step.groups or [])}
            if step_group_ids and not (step_group_ids & user_group_ids):
                continue  # user can't act on it — hide entirely
            out.append(
                {
                    "id": step.id,
                    "title": step.title,
                    "description": step.description,
                    "icon": step.icon,
                    "app_id": step.app.id if step.app else None,
                    "action_id": step.action.id if step.action else None,
                    "action_identifier": step.action.identifier if step.action else None,
                    # Root app-menu the CTA opens under (needed to build the /app/<root>/<action> URL).
                    "root_menu": await _root_menu_identifier(step.app, step.action),
                    "done": await _step_done(step, eval_context),
                    "dismissed": step.id in dismissed_steps,
                }
            )
        return {"card": card_key, "dismissed": False, "steps": out}

    @Model.client_callable
    async def get_progress(cls):
        """All onboarding, grouped for the corner progress widget — the whole checklist in
        ONE aggregate read (vs. one ``get_cards`` call per app the widget would otherwise
        fan out). Reuses the ``get_cards`` internals wholesale (``_eval_context``,
        ``_step_done``, group filtering, ``_root_menu_identifier``); only the *shape*
        differs: sections instead of a single card, plus rolled-up ``done/total`` counts.

        Returns::

            {
              "total": int, "done": int,               # across all VISIBLE (non-hidden,
                                                        # non-dismissed) steps
              "sections": [
                { "key": "account_basics" | "app:<id>",
                  "title": str, "icon": str|None,
                  "total": int, "done": int, "dismissed": bool,
                  "steps": [ { "id", "title", "description", "icon", "action_identifier",
                               "root_menu", "done", "dismissed" } ] } ]
            }

        Ordering: Account Basics first, then apps by menu ``sequence``; steps by their own
        ``sequence``. A section appears only if it has ≥1 group-visible step. Counts exclude
        group-hidden + dismissed steps and dismissed sections — matching exactly what the
        widget renders, so its collapsed pill and per-section counts agree with the backend.
        """
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        state = user.onboarding_state or {}
        dismissed_steps = set(state.get("dismissed_steps", []))
        dismissed_cards = set(state.get("dismissed_cards", []))

        registry_entry = env.user_registry.get(env.user_id) or {}
        user_group_ids = set(registry_entry.get("group_ids", []))

        steps = (
            await cls.filter(active=True)
            .order_by("sequence ASC", "id ASC")
            .prefetch_related("app", "action", "groups")
            .all()
        )

        eval_context = _eval_context(env)

        # Bucket steps into sections keyed by owning app (null app => account_basics),
        # dropping group-hidden steps entirely (the user can't act on them).
        sections = {}  # key -> {title, icon, sequence, steps: [...]}
        for step in steps:
            step_group_ids = {g.id for g in (step.groups or [])}
            if step_group_ids and not (step_group_ids & user_group_ids):
                continue

            if step.app:
                key = f"app:{step.app.id}"
                title = step.app.name
                icon = step.app.icon
                seq = step.app.sequence
            else:
                key = "account_basics"
                title = "Account Basics"
                icon = None
                seq = -1  # Account Basics sorts before every app.

            section = sections.get(key)
            if section is None:
                section = {"key": key, "title": title, "icon": icon, "sequence": seq, "steps": []}
                sections[key] = section

            section["steps"].append(
                {
                    "id": step.id,
                    "title": step.title,
                    "description": step.description,
                    "icon": step.icon,
                    "action_identifier": step.action.identifier if step.action else None,
                    "root_menu": await _root_menu_identifier(step.app, step.action),
                    "done": await _step_done(step, eval_context),
                    "dismissed": step.id in dismissed_steps,
                }
            )

        out_sections = []
        total = done = 0
        for section in sorted(sections.values(), key=lambda s: (s["sequence"], s["title"])):
            section_dismissed = section["key"] in dismissed_cards
            # Section counts ignore dismissed (skipped) steps.
            live = [s for s in section["steps"] if not s["dismissed"]]
            sec_total = len(live)
            sec_done = sum(1 for s in live if s["done"])
            if not section_dismissed:
                total += sec_total
                done += sec_done
            out_sections.append(
                {
                    "key": section["key"],
                    "title": section["title"],
                    "icon": section["icon"],
                    "total": sec_total,
                    "done": sec_done,
                    "dismissed": section_dismissed,
                    "steps": section["steps"],
                }
            )

        return {
            "total": total,
            "done": done,
            "sections": out_sections,
            # The proactive floating launcher is retired once (per user) via "don't show
            # again"; after that onboarding lives only behind the top-bar entry point. The
            # checklist itself is unaffected — this hides the FLOATING surface, not the data.
            "launcher_hidden": bool(state.get("hide_launcher")),
        }

    @Model.client_callable
    async def hide_launcher(cls):
        """Permanently retire the proactive floating onboarding launcher for this user
        ("don't show again"). Onboarding stays reachable from the top-bar help entry; a
        later ``restore_onboarding`` brings the launcher back."""

        def mutate(state):
            state["hide_launcher"] = True

        return await cls._save_state(mutate)

    async def _save_state(cls, mutate):
        """Load the current user's onboarding_state, apply ``mutate(state)`` in place,
        and persist a fresh dict (assign-not-mutate so the write is unambiguously dirty)."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        state = dict(user.onboarding_state or {})
        mutate(state)
        # A legitimate self-write: the endpoint runs as the (non-elevated) user, and
        # core_internal has write_perm: false on User — so without elevate() this AccessErrors
        # and the dismissal never persists (banner/card reappears after reload). Elevate the
        # narrow onboarding_state write only, matching User._generate_reset_token.
        with elevate():
            await user.update(onboarding_state=state)
        return True

    @Model.client_callable
    async def dismiss_action_help(cls, identifier: str):
        """Remember that the current user dismissed an action's help banner — persisted in
        onboarding_state so it follows the user across devices (like card dismissals),
        rather than a per-device localStorage flag."""

        def mutate(state):
            ids = list(state.get("dismissed_action_help", []))
            if identifier not in ids:
                ids.append(identifier)
            state["dismissed_action_help"] = ids

        return await cls._save_state(mutate)

    @Model.client_callable
    async def dismiss_nudge(cls, key: str):
        """Remember that the current user dismissed a next-step nudge (keyed by
        ``<model>:<method>``), so it stops showing once they've learned that action —
        training wheels that come off per-action, like card/banner dismissals. Persisted
        so it follows the user across devices."""

        def mutate(state):
            keys = list(state.get("dismissed_nudges", []))
            if key not in keys:
                keys.append(key)
            state["dismissed_nudges"] = keys

        return await cls._save_state(mutate)

    async def has_hidden_onboarding(cls) -> bool:
        """True if the current user has any dismissed card/skipped step to restore — so the
        Help menu only offers "Show getting started" when there's actually something to
        bring back."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        state = user.onboarding_state or {}
        return bool(state.get("dismissed_cards") or state.get("dismissed_steps"))

    @Model.client_callable
    async def restore_onboarding(cls):
        """Un-hide onboarding for the current user — clears all dismissed cards and skipped
        steps so the getting-started cards come back (steps already done stay ticked, since
        completion is derived, not stored). Reached from the Help menu."""

        def mutate(state):
            state["dismissed_cards"] = []
            state["dismissed_steps"] = []
            state["hide_launcher"] = False

        return await cls._save_state(mutate)

    @Model.client_callable
    async def dismiss_step(cls, step_id: int):
        """Hide one step for the current user (they don't want that nudge)."""

        def mutate(state):
            ids = list(state.get("dismissed_steps", []))
            if step_id not in ids:
                ids.append(step_id)
            state["dismissed_steps"] = ids

        return await cls._save_state(mutate)

    @Model.client_callable
    async def dismiss_card(cls, card_key: str):
        """Dismiss a whole card ("account_basics" or "app:<id>") for the current user."""

        def mutate(state):
            keys = list(state.get("dismissed_cards", []))
            if card_key not in keys:
                keys.append(card_key)
            state["dismissed_cards"] = keys

        return await cls._save_state(mutate)

    async def tour_seen(cls, tour: str) -> bool:
        """Has the current user already seen this coach tour? Drives the once-only run."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        state = user.onboarding_state or {}
        return tour in set(state.get("seen_tours", []))

    @Model.client_callable
    async def tours_seen(cls, tours: list) -> dict:
        """Which of the given coach tours has the current user already seen? Batched so the
        client resolves every context tour's gate (chrome, list, form) in one round-trip
        instead of one call per tour."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        seen = set((user.onboarding_state or {}).get("seen_tours", []))
        return {tour: (tour in seen) for tour in (tours or [])}

    @Model.client_callable
    async def mark_tour_seen(cls, tour: str):
        """Record that the current user has seen a coach tour (e.g. the core chrome tour),
        so it runs once and never nags again."""

        def mutate(state):
            seen = list(state.get("seen_tours", []))
            if tour not in seen:
                seen.append(tour)
            state["seen_tours"] = seen

        return await cls._save_state(mutate)


class FkOnboardingStepGroup(Model):
    step = ManyToOne("OnboardingStep", related_name="step_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_onboarding_steps", on_delete="CASCADE")


class UserOnboarding(Model):
    """Per-user onboarding state — which steps/cards the user dismissed and which coach
    tours they've seen. A small, per-user, self-read blob → a JSON field on User (no
    dedicated model). Completion itself is NOT stored here; it's re-derived live."""

    __inherit__ = "User"

    onboarding_state = JSON(default={}, description="Onboarding State")
