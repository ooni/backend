from datetime import date, datetime, timezone
from pydantic import BaseModel as PydandicBaseModel
from pydantic import field_serializer


ISO_FORMAT_DATETIME = "%Y-%m-%dT%H:%M:%S.%fZ"
ISO_FORMAT_DATE = "%Y-%m-%d"


class BaseModel(PydandicBaseModel):
    @field_serializer("*", when_used="json")
    def serialize_json(self, v):
        # A field serializer sees the whole field, so it formats the dates in
        # a list or dict field too, as json_encoders did. A field's own
        # @field_serializer in a subclass takes precedence over this one.
        return _format_dates(v)


def _format_dates(v):
    # datetime is a subclass of date, so check datetime first
    if isinstance(v, datetime):
        # naive datetimes are UTC
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        else:
            v = v.astimezone(timezone.utc)
        return v.strftime(ISO_FORMAT_DATETIME)
    if isinstance(v, date):
        return v.strftime(ISO_FORMAT_DATE)
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_format_dates(x) for x in v]
    if isinstance(v, dict):
        return {k: _format_dates(x) for k, x in v.items()}
    return v
