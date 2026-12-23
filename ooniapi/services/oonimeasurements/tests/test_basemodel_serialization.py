"""
common.routers.BaseModel formats dates in JSON the way its json_encoders did,
wherever they are in a field, and leaves a subclass's own serializers alone.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from pydantic import field_serializer

from oonimeasurements.common.routers import BaseModel

DT = datetime(2026, 11, 4, 12, 30, 15, 123456)
DT_JSON = "2026-11-04T12:30:15.123456Z"


class Inner(BaseModel):
    t: datetime


class Model(BaseModel):
    t: datetime
    d: date
    opt: Optional[datetime] = None
    ts: List[datetime] = []
    by_name: Dict[str, datetime] = {}
    inner: Optional[Inner] = None
    n: int = 1
    s: str = "x"


def test_dates_in_any_field_are_formatted():
    m = Model(t=DT, d=date(2026, 11, 4), opt=DT, ts=[DT, DT], by_name={"a": DT}, inner=Inner(t=DT))
    assert m.model_dump(mode="json") == {
        "t": DT_JSON,
        "d": "2026-11-04",
        "opt": DT_JSON,
        "ts": [DT_JSON, DT_JSON],
        "by_name": {"a": DT_JSON},
        "inner": {"t": DT_JSON},
        "n": 1,
        "s": "x",
    }


def test_aware_datetimes_are_converted_to_utc():
    plus2 = timezone(timedelta(hours=2))
    assert Model(t=DT.replace(tzinfo=plus2), d=date(2026, 11, 4)).model_dump(mode="json")["t"] == "2026-11-04T10:30:15.123456Z"


def test_python_mode_is_unchanged():
    assert Model(t=DT, d=date(2026, 11, 4)).model_dump()["t"] == DT


def test_a_subclass_serializer_takes_precedence():
    class Child(Model):
        @field_serializer("t")
        def own(self, v):
            return "own"

    j = Child(t=DT, d=date(2026, 11, 4), ts=[DT]).model_dump(mode="json")
    assert j["t"] == "own"
    assert j["ts"] == [DT_JSON]
