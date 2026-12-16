"""Test setup: a fresh SQLite file per test, no scheduler, no real Twilio or
Anthropic calls. Every outbound text goes into `sent` instead."""

import datetime
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SCHEDULER_ENABLED", "0")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "import.db"))
os.environ.setdefault("TWILIO_NUMBER", "+15550000001")
os.environ.setdefault("FORWARD_TO", "+15550000099")
os.environ.setdefault("PUBLIC_BASE_URL", "https://coldfront.example")
os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-pass")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as core  # noqa: E402
import automations  # noqa: E402

FLAG_NAMES = list(automations.base.FLAGS) + ["VA_USERNAME", "VA_PASSWORD", "DEMO_LINE_NUMBER", "INSTANTLY_API_KEY",
              "INSTANTLY_WEBHOOK_TOKEN", "INSTANTLY_CAMPAIGN_ID", "CALENDLY_URL", "LAUNCH_OFFER_URL", "OUTREACH_METROS",
              "OUTREACH_TRADES", "OUTREACH_TRADE_QUERY", "INSTANTLY_CAMPAIGN_ID_PLUMBING", "INSTANTLY_CAMPAIGN_ID_HVAC"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "test.db"))
    for name in FLAG_NAMES:
        monkeypatch.delenv(name, raising=False)
    core.init_db()
    core.ensure_bootstrap_admin()
    core.init_growth_db()
    core.init_portal_db()
    core.init_content_db()
    automations.init(core)
    sent = []
    monkeypatch.setattr(core, "send_sms", lambda to, body, from_number: sent.append(SimpleNamespace(to=to, body=body, frm=from_number)))
    tw = MagicMock()
    monkeypatch.setattr(core, "twilio_client", tw)
    core._failed_logins.clear()
    return SimpleNamespace(core=core, sent=sent, tw=tw, monkeypatch=monkeypatch, client=core.app.test_client())


def utc(*args):
    return datetime.datetime(*args, tzinfo=datetime.timezone.utc)
