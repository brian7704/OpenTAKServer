import importlib
import pkgutil

import pytest
from flask_security.models import fsqla_v3 as fsqla

import opentakserver.app  # noqa: F401
import opentakserver.models
from opentakserver.extensions import db
from opentakserver.models.Team import Team

# Register every model so SQLAlchemy can resolve relationships without a database
fsqla.FsModels.set_db_info(db)
for module in pkgutil.iter_modules(opentakserver.models.__path__):
    importlib.import_module(f"opentakserver.models.{module.name}")


@pytest.mark.parametrize(
    "name, color",
    [
        ("Maroon", "#800000"),
        ("MAROON", "#800000"),
        ("dark blue", "#00008B"),
        ("Not A Team", "#FFFFFF"),
    ],
)
def test_team_color(name, color):
    team = Team(name=name)
    assert team.get_team_color() == color
    assert team.to_json()["color"] == color
