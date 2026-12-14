"""auto_curate is an opt-in switch: off by default, settable, reported (SPEC-056)."""

from app.api import routes
from app.api.config_models import ConfigUpdate
from app.models.app_config import AppConfig


def test_default_off():
    assert AppConfig().auto_curate is False


def test_update_accepts_it():
    assert ConfigUpdate(auto_curate=True).auto_curate is True


def test_response_reports_it():
    assert "auto_curate" in routes.ConfigResponse.model_fields
