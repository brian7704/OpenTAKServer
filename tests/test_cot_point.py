from unittest.mock import MagicMock

import pytest
from bs4 import BeautifulSoup
from sqlalchemy.dialects import postgresql

FIELDS = ["ce", "hae", "le", "course", "speed", "azimuth", "fov", "battery"]

COT = """<event version="2.0" uid="uid" type="a-f-G" how="m-g" time="2026-05-07T00:00:00.000Z">
<point lat="{lat}" lon="{lon}" ce="{ce}" hae="{hae}" le="{le}"/>
<detail><track course="{course}" speed="{speed}"/><sensor azimuth="{azimuth}" fov="{fov}"/>
<status battery="{battery}"/></detail></event>"""


@pytest.fixture
def parse_point(app):
    """Returns the values parse_point() inserts into the points table, None without an insert"""
    # Models can only be imported after create_app() has set up Flask-Security
    from opentakserver.cot_parser.cot_parser import CoTController

    def parse(**attrs):
        attrs = {"lat": "1.5", "lon": "2.5", **dict.fromkeys(FIELDS, "3.5"), **attrs}
        event = BeautifulSoup(COT.format(**attrs), "xml").find("event")
        database = MagicMock()
        context = MagicMock()
        context.app.config = {"OTS_ENABLE_MESHTASTIC": False}
        CoTController(context, MagicMock(), database, MagicMock()).parse_point(event, "uid", 1)
        if not database.session.execute.called:
            return None
        statement = database.session.execute.call_args_list[0].args[0]
        return statement.compile(dialect=postgresql.dialect()).params

    return parse


def test_numbers_are_stored(parse_point):
    values = parse_point()
    assert [float(values[field]) for field in FIELDS] == [3.5] * len(FIELDS)
    assert (values["latitude"], values["longitude"]) == (1.5, 2.5)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "unknown", ""])
def test_not_a_number_is_stored_as_null(parse_point, value):
    values = parse_point(**dict.fromkeys(FIELDS, value))
    assert {field: values[field] for field in FIELDS} == dict.fromkeys(FIELDS)


@pytest.mark.parametrize("field", ["lat", "lon"])
@pytest.mark.parametrize("value", ["NaN", "Infinity"])
def test_no_point_without_a_position(parse_point, field, value):
    assert parse_point(**{field: value}) is None
