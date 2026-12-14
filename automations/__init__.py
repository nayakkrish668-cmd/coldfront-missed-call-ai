"""ColdFront automations. app.py calls init() once at import, then
register_routes(app); run_periodic_jobs() calls run_jobs(now).

Each feature lives in its own module and anything that reaches the outside
world is behind a flag in base.FLAGS (all default OFF)."""

import importlib

from flask import request

from . import base

MODULE_NAMES = ["onboarding", "registration", "va", "replies", "outreach", "upkeep", "lead_score"]


def _modules():
    return [importlib.import_module(f"{__name__}.{m}") for m in MODULE_NAMES]


def init(core_module):
    base.core = core_module
    for m in _modules():
        if hasattr(m, "init_db"):
            m.init_db()


def register_routes(app):
    from . import registration

    admin = base.core.require_admin_auth
    app.add_url_rule("/admin/automations", "admin_automations", admin(admin_automations))

    def register_form(token):
        body, status = registration.handle_form(token, request.method, request.form)
        return body, status, {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

    app.add_url_rule("/register/<token>", "client_register_form", register_form, methods=["GET", "POST"])
    for m in _modules():
        if hasattr(m, "register_routes"):
            m.register_routes(app)


def run_jobs(now):
    for m in _modules():
        if hasattr(m, "run_jobs"):
            try:
                m.run_jobs(now)
            except Exception as exc:  # noqa: BLE001 - one feature failing must not stop the rest
                base.core.log_event("automation_job_failed", module=m.__name__, error=str(exc)[:300])


# ---------------------------------------------------------------- hooks app.py calls

def on_client_provisioned(owner_phone, client_number, business_phone, business):
    from . import onboarding
    try:
        onboarding.on_client_provisioned(owner_phone, client_number, business_phone, business)
    except Exception as exc:  # noqa: BLE001 - never break onboarding over an add-on
        base.core.log_event("automation_provision_hook_failed", error=str(exc)[:300])


def forwarding_prompt_line(display_number):
    from . import onboarding
    return onboarding.forwarding_prompt_line(display_number)


def handle_onboarding_text(phone, body):
    from . import onboarding
    try:
        return onboarding.handle_onboarding_text(phone, body)
    except Exception as exc:  # noqa: BLE001 - fall back to the onboarding AI
        base.core.log_event("automation_onboarding_text_failed", error=str(exc)[:300])
        return None


def handle_forwarding_test_call(caller, to_number):
    from . import onboarding
    try:
        return onboarding.handle_forwarding_test_call(caller, to_number)
    except Exception as exc:  # noqa: BLE001 - treat as a normal call
        base.core.log_event("automation_test_call_check_failed", error=str(exc)[:300])
        return False


def on_checkout_completed(session: dict, business: str, customer_phone: str, email: str):
    for m in _modules():
        if hasattr(m, "on_checkout_completed"):
            try:
                m.on_checkout_completed(session, business, customer_phone, email)
            except Exception as exc:  # noqa: BLE001
                base.core.log_event("automation_checkout_hook_failed", module=m.__name__, error=str(exc)[:300])


# ---------------------------------------------------------------- status page

def admin_automations():
    from . import onboarding, registration

    flags = base.table(["Switch (Render env var)", "State", "What it does when on"],
                       [[f"<code>{base.esc(k)}</code>", "<b>ON</b>" if base.flag(k) else "off", base.esc(v)]
                        for k, v in base.FLAGS.items()])
    onb = base.table(["Client number", "Business", "Carrier", "Status", "Tests", "Live since"],
                     [[base.esc(r["client_number"]), base.esc(r["business_name"]), base.esc(r.get("carrier") or ""),
                       base.esc(r["status"]), str(r.get("tests_run") or 0), base.esc((r.get("live_at") or "")[:16])]
                      for r in onboarding.list_rows()])
    reg = base.table(["Client number", "Legal name", "Status", "Error"],
                     [[base.esc(r["client_number"]), base.esc(r.get("legal_name") or ""), base.esc(r["status"]),
                       base.esc(r.get("error") or "")] for r in registration.list_rows()])
    pages = ("<p><a href='/admin/va-calls'>VA call log</a> · <a href='/admin/va-pay'>VA pay</a> · "
             "<a href='/admin/secret-shopper.csv'>Secret-shopper CSV</a>" + extra_links() + "</p>")
    inner = (pages + "<h2>Switches</h2><p class='muted'>All start off. Turn one on by setting it to 1 in Render's "
             "Environment tab.</p>" + flags + "<h2>Forwarding setup</h2>" + onb
             + "<h2>Texting registration</h2>" + reg + extra_sections())
    return base.page("Automations", inner)


def extra_links() -> str:
    return "".join(getattr(m, "ADMIN_LINK", "") for m in _modules())


def extra_sections() -> str:
    out = ""
    for m in _modules():
        fn = getattr(m, "admin_section", None)
        if fn:
            try:
                out += fn()
            except Exception as exc:  # noqa: BLE001
                out += f"<p class='muted'>{base.esc(m.__name__)} section failed: {base.esc(str(exc)[:200])}</p>"
    return out
