"""
Measurements API
"""

import gzip
import json
import logging
import string
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlencode, urljoin
from urllib.request import urlopen

import ujson
import urllib3
from clickhouse_driver import Client as ClickhouseClient
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg2.extensions import QueryCanceledError
from pydantic import Field, field_serializer, field_validator
from sqlalchemy import sql
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.expression import and_, column, select, text
from starlette.concurrency import run_in_threadpool
from typing_extensions import Annotated

from ...common.anonymous_credentials import VerificationStatus
from ...common.clickhouse_utils import async_query_click, query_click_one_row
from ...common.config import Settings
from ...common.dependencies import get_clickhouse_session, get_settings
from ...common.routers import BaseModel
from ...common.utils import commasplit, setcacheresponse, setnocacheresponse
from ...utils.api import normalize_datetime

log = logging.getLogger(__name__)

router = APIRouter()

urllib_pool = urllib3.PoolManager()

MeasurementNotFound = HTTPException(status_code=500, detail="Measurement not found")
ReportInputNotFound = HTTPException(
    status_code=500, detail="Report and input not found"
)
MeasurementFileNotFound = HTTPException(
    status_code=404, detail="Measurement S3 file not found"
)
AbortMeasurementList = HTTPException(
    status_code=403, detail="Disallowed list_measurements"
)
Abort504 = HTTPException(status_code=504, detail="Error in list_measurements")


_VerificationStatusField = Field(
        default=None,
        title="Verification status",
        description="Anonymous credentials verification status. A measurement "
        "can be in the following status: verified, unverified, failed. "
        "If set to None, we don't have information about the verification "
        "status of this measurement"
    )

@router.get(
    "/v1/files",
    tags=["files"],
)
def list_files():
    """List files - unsupported"""
    response = JSONResponse(content=jsonable_encoder({"msg": "not implemented"}))
    setcacheresponse("1d", response)
    return response


def _fetch_jsonl_measurement_body_from_s3(
    s3path: str,
    linenum: int,
    s3_bucket_name: str,
) -> bytes:
    """
    Fetch jsonl from S3, decompress it, extract single msmt
    """
    baseurl = get_bucket_url(s3_bucket_name)
    url = urljoin(baseurl, s3path)

    log.info(f"Fetching {url}")
    r = urlopen(url)

    f = gzip.GzipFile(fileobj=r, mode="r")
    for n, line in enumerate(f):
        if n == linenum:
            return line
    raise MeasurementFileNotFound


@router.get(
    "/v1/measurement/{measurement_uid}",
    tags=["oonimeasurements"],
)
def get_measurement(
    measurement_uid: str,
    download: bool = False,
    db=Depends(get_clickhouse_session),
    settings=Depends(get_settings),
):
    """
    Get one measurement by measurement_id,
    Returns only the measurement without extra data from the database
    """
    assert measurement_uid
    s3path, linenum = measurement_uid_to_s3path_linenum(db, measurement_uid)

    log.debug(f"Fetching file {s3path} from S3")
    body = _fetch_jsonl_measurement_body_from_s3(
        s3path, linenum, settings.s3_bucket_name
    )

    response = Response(content=body)
    if download:
        response.headers["Content-Disposition"] = (
            f"attachment; filename=ooni_measurement-{measurement_uid}.json"
        )

    setcacheresponse("1h", response)
    response.media_type = "application/json"
    return response


def _unwrap_post(post: dict) -> dict:
    fmt = post.get("format", "")
    if fmt == "json":
        return post.get("content", {})
    raise Exception("Unexpected format")


def _fetch_measurement_body_from_hosts(
    other_collectors: List[str], measurement_uid: str
) -> Optional[bytes]:
    """
    Fetch raw POST from another API host, extract msmt
    Note: This is used only for msmts that have been processed by the fastpath
    but are not uploaded to S3 yet.
    """
    try:
        assert measurement_uid.startswith("20")
        tstamp, cc, testname, _ = measurement_uid.split("_")
        hour = tstamp[:10]
        int(hour)
        path = f"{hour}_{cc}_{testname}/{measurement_uid}.post"
    except Exception:
        log.info(f"Failed to process measurement {measurement_uid}", exc_info=True)
        return None

    for hostname in other_collectors:
        url = urljoin(f"{hostname}/measurement_spool/", path)
        log.debug(f"Attempt to load {url}")
        try:
            r = urllib_pool.request("GET", url)
            if r.status == 404:
                log.error(f"Measurement {measurement_uid} not found on host {hostname}")
                continue
            elif r.status != 200:
                log.error(
                    f"Unexpected status {r.status} for {measurement_uid} on host {hostname}"
                )
                continue

            post = ujson.loads(r.data)
            body = _unwrap_post(post)
            return ujson.dumps(body).encode()
        except Exception:
            log.info(
                f"Failed to load fetch {measurement_uid} from {hostname}", exc_info=True
            )
            pass

    return None


def measurement_uid_to_s3path_linenum(db: ClickhouseClient, measurement_uid: str):
    """
    Fetch measurement S3 location using measurement_uid
    """
    # Found in fastpath first, so that a measurement jsonl doesn't have yet
    # isn't searched for in all of fastpath.
    # {window} is filled by _query_one_in_windows
    query = """SELECT report_id, input FROM fastpath
        WHERE measurement_uid = :uid {window}
        LIMIT 1"""
    msmt = _query_one_in_windows(
        db, query, dict(uid=measurement_uid), _uid_lookup_windows(measurement_uid)
    )
    if msmt is None:
        raise MeasurementNotFound

    # jsonl's primary key starts with (report_id, input)
    query = """SELECT s3path, linenum FROM jsonl
        WHERE report_id = :report_id AND input = :input
        LIMIT 1"""
    lookup = query_click_one_row(db, sql.text(query), msmt, query_prio=3)
    if lookup is None:
        raise MeasurementNotFound

    s3path = lookup["s3path"]
    linenum = lookup["linenum"]
    return s3path, linenum


def _fetch_jsonl_measurement_body_clickhouse(
    db: ClickhouseClient,
    measurement_uid: Optional[str],
    s3_bucket_name: str,
) -> Optional[bytes]:
    """
    Find measurement location in S3 and fetch the measurement
    """
    # TODO: switch to _fetch_measurement_body_by_uid
    if (measurement_uid is None) or (len(measurement_uid) == 0):
        log.error("Invalid measurement_uid provided")
        return None

    try:
        log.debug(f"Fetching s3path and linenum for measurement {measurement_uid}")
        s3path, linenum = measurement_uid_to_s3path_linenum(db, measurement_uid)

        log.debug(f"Fetching file {s3path} from S3")
        return _fetch_jsonl_measurement_body_from_s3(s3path, linenum, s3_bucket_name)
    except Exception as e:
        log.error(f"Failed to fetch {measurement_uid}: {e}", exc_info=True)
        return None


def _fetch_measurement_body(
    db: ClickhouseClient,
    settings: Settings,
    report_id: str,
    measurement_uid: Optional[str],
) -> str:
    """
    Fetch measurement body from either:
        - JSONL files on S3
        - remote measurement spool dir (another API/collector host)
    """
    log.debug(
        f"Fetching body for report_id: {report_id}, measurement_uid: {measurement_uid}"
    )

    u_count = report_id.count("_")
    # Current format e.g. 20210124T210009Z_webconnectivity_VE_22313_n1_Ojb<redacted>
    new_format = u_count == 5 and measurement_uid

    if not new_format:
        body = _fetch_jsonl_measurement_body_clickhouse(
            db, measurement_uid, settings.s3_bucket_name
        )
    else:
        assert measurement_uid
        ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y%m%d%H%M")
        fresh = measurement_uid > ts

        # Do the fetching in different orders based on the likelyhood of success
        if new_format and fresh:
            body = _fetch_measurement_body_from_hosts(
                settings.other_collectors, measurement_uid
            ) or _fetch_jsonl_measurement_body_clickhouse(
                db, measurement_uid, settings.s3_bucket_name
            )
        elif new_format and not fresh:
            body = _fetch_jsonl_measurement_body_clickhouse(
                db, measurement_uid, settings.s3_bucket_name
            ) or _fetch_measurement_body_from_hosts(
                settings.other_collectors, measurement_uid
            )
    if body:
        return body.decode("utf-8")

    raise MeasurementNotFound


class MsmtOutcome(str, Enum):
    """
    Verdict for the measurement, computed by the backend.

    - `ok`: no anomaly detected
    - `anomaly`: signs of blocking were detected
    - `confirmed`: blocking was confirmed (e.g. a known blockpage)
    - `failed`: the measurement failed
    - `down`: analysis indicates the target was down rather than blocked
    - `error`: analysis is inconclusive
    """

    OK = "ok"
    ANOMALY = "anomaly"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    DOWN = "down"
    ERROR = "error"


class AnalysisLayer(BaseModel):
    """
    Analysis details for a specific layer
    """
    blocked: float
    down: float
    ok: float
    top_failure: Optional[str] = None
    top_rule_id: Optional[str] = None


class FastpathAnalysis(BaseModel):
    """
    Preliminary analysis performed by the fastpath
    """
    anomaly: bool
    confirmed: bool
    failure: bool
    # several types of blocking can happen at the same time
    blocking_type: List[str] = []


class FinalAnalysis(BaseModel):
    """
    Final analysis performed by the analysis pipeline
    """
    # layer of blocking: dns, tcp, tls
    # several types of blocking can happen at the same time
    blocking_type: List[str] = []
    dns: AnalysisLayer
    tcp: AnalysisLayer
    tls: AnalysisLayer


# Tests analysed by the analysis pipeline, the ones producing web observations.
# Other tests have no delayed analysis, so their fastpath analysis is final.
# You can check the list of test_names processed by the pipeline with the
# following query:
# SELECT DISTINCT test_name FROM analysis_web_measurement
# TODO: if oonipipeline is ever imported in the backend, derive this from
# NETTEST_TRANSFORMERS so it can't drift from the pipeline
ANALYSED_TEST_NAMES = {
    "web_connectivity",
    "dnscheck",
    "telegram",
    "whatsapp",
    "signal",
    "facebook_messenger",
    "tor",
    "echcheck",
    "browser_web",
    "stunreachability",
    "urlgetter",
}


class MeasurementOutcome(BaseModel):
    outcome: MsmtOutcome = Field(
        description=(
            "Analysis outcome for this measurement. It can change over time "
            "after the measurement is analysed by the pipeline and more "
            "details are available. This is guaranteed to only change once."
        )
    )
    fastpath_analysis: FastpathAnalysis = Field(
        description=(
            "Preliminary analysis performed by the fastpath as soon as the "
            "measurement is received. Prefer `final_analysis` when available."
        ),
    )
    final_analysis: Optional[FinalAnalysis] = Field(
        default=None,
        description=(
            "Final analysis performed by the analysis pipeline, it takes up to "
            "1h after the measurement arrives to be available. "
        ),
    )
    analysis_ready: bool
    analysis_supported: bool


class MeasurementMeta(BaseModel):
    input: Optional[str] = None
    measurement_start_time: Optional[datetime] = None
    measurement_uid: Optional[str] = None
    report_id: Optional[str] = None
    test_name: Optional[str] = None
    test_start_time: Optional[datetime] = None
    probe_asn: Optional[str | int] = None
    probe_cc: Optional[str] = None
    scores: Optional[str] = None
    anomaly: Optional[bool] = None
    confirmed: Optional[bool] = None
    failure: Optional[bool] = None
    raw_measurement: Optional[str] = None
    category_code: Optional[str] = None
    verification_status: Optional[VerificationStatus] = _VerificationStatusField
    analysis: Optional[MeasurementOutcome] = None

    @field_serializer("measurement_start_time", "test_start_time")
    def format_ts(self, v: datetime) -> str:
        return v.strftime("%Y-%m-%dT%H:%M:%SZ")


def format_msmt_meta(
    msmt_meta: dict, outcome: Optional[MeasurementOutcome] = None
) -> MeasurementMeta:
    formatted_msmt_meta = MeasurementMeta(
        input=msmt_meta["input"],
        measurement_start_time=msmt_meta["measurement_start_time"],
        measurement_uid=msmt_meta["measurement_uid"],
        report_id=msmt_meta["report_id"],
        test_name=msmt_meta["test_name"],
        test_start_time=msmt_meta["test_start_time"],
        probe_asn=str(msmt_meta["probe_asn"]),
        probe_cc=msmt_meta["probe_cc"],
        scores=msmt_meta["scores"],
        anomaly=(msmt_meta["anomaly"] == "t"),
        confirmed=(msmt_meta["confirmed"] == "t"),
        failure=(msmt_meta["msm_failure"] == "t"),
        category_code=msmt_meta.get("category_code", None),
        verification_status=VerificationStatus.from_code(
            msmt_meta["is_verified"]
        ),
    )
    if outcome is not None:
        # only set when given, so it's excluded from the response otherwise
        formatted_msmt_meta.analysis = outcome
    return formatted_msmt_meta


# Lookups of a single measurement search widening windows of
# measurement_start_time, which the primary key prunes, and finally the whole
# table, so results do not depend on the windows. Queries mark where the
# window goes with {window}.
START_TIME_WINDOW_CLAUSE = (
    "AND fastpath.measurement_start_time BETWEEN :mst_lo AND :mst_hi"
)

# measurement_uid starts with its collection time. In production measurements
# are collected a median 3 s after they start (p99 216 s, p99.9 ~4 h), and 3%
# start slightly after it (fast probe clocks).
UID_LOOKUP_WINDOWS = (
    (timedelta(minutes=15), timedelta(minutes=15)),
    (timedelta(days=1), timedelta(hours=1)),
)

# report_id starts with the time its report was opened. In production 59% of
# measurements start before it, mostly by seconds (p1 -107 s, p0.01 -25 h),
# and the rest after it (p90 +7 min, p99 +1.7 h, p99.9 +14 h).
REPORT_LOOKUP_WINDOWS = (
    (timedelta(minutes=15), timedelta(hours=2)),
    (timedelta(days=2), timedelta(days=1)),
)


def _windows_around(timestamp: str, fmt: str, windows) -> List[Dict[str, datetime]]:
    try:
        t = datetime.strptime(timestamp, fmt)
    except ValueError:
        return []
    return [dict(mst_lo=t - before, mst_hi=t + after) for before, after in windows]


def _uid_lookup_windows(measurement_uid: str) -> List[Dict[str, datetime]]:
    return _windows_around(measurement_uid[:14], "%Y%m%d%H%M%S", UID_LOOKUP_WINDOWS)


def _report_lookup_windows(report_id: str) -> List[Dict[str, datetime]]:
    return _windows_around(report_id[:16], "%Y%m%dT%H%M%SZ", REPORT_LOOKUP_WINDOWS)


def _query_one_in_windows(
    db: ClickhouseClient, query: str, params: dict, windows: List[Dict[str, datetime]]
) -> Optional[dict]:
    """Run `query` with its {window} placeholder set to each window in turn,
    then removed, and return the first row found."""
    for window in windows:
        row = query_click_one_row(
            db,
            sql.text(query.format(window=START_TIME_WINDOW_CLAUSE)),
            dict(params, **window),
            query_prio=3,
        )
        if row:
            return row
    return query_click_one_row(
        db, sql.text(query.format(window="")), params, query_prio=3
    )


def _get_fastpath_analysis(msmt_meta: dict) -> FastpathAnalysis:
    return FastpathAnalysis(
        anomaly=msmt_meta["anomaly"] == "t",
        confirmed=msmt_meta["confirmed"] == "t",
        failure=msmt_meta["msm_failure"] == "t",
        # TODO: fastpath only reports one blocking type for now
        blocking_type=[msmt_meta["blocking_type"]] if msmt_meta.get("blocking_type") else [],
    )


# A layer is blocked when its blocked score is above this value
BLOCKED_THRESHOLD = 0.5


def _get_final_analysis(db: ClickhouseClient, measurement_uid: str) -> Optional[FinalAnalysis]:
    # replacing merge tree, it can be duplicated for a while, most likely
    # during a backfill.
    layer_names = ("dns", "tcp", "tls")
    cols = []
    for name in layer_names:
        for col in ("{}_blocked", "{}_down", "{}_ok", "top_{}_failure", "top_{}_rule_id"):
            cols.append(col.format(name))

    # Only pick the columns we need
    query = f"""SELECT {", ".join(cols)} FROM analysis_web_measurement
        WHERE measurement_uid = :uid
        ORDER BY greatest(dns_blocked, tcp_blocked, tls_blocked) DESC, domain
        LIMIT 1
    """
    analysis = query_click_one_row(db, sql.text(query), dict(uid=measurement_uid))
    if analysis is None:
        return None

    layers = {
        name: AnalysisLayer(
            blocked=analysis[f"{name}_blocked"],
            down=analysis[f"{name}_down"],
            ok=analysis[f"{name}_ok"],
            top_failure=analysis[f"top_{name}_failure"],
            top_rule_id=analysis[f"top_{name}_rule_id"] or None,
        )
        for name in layer_names
    }
    # Layers likely blocked, most blocked first
    blocking_type = [
        name
        for name, analysis in layers.items()
        if analysis.blocked > BLOCKED_THRESHOLD
    ]
    blocking_type = sorted(
        blocking_type,
        key=lambda name: layers[name].blocked,
        reverse=True
    )

    return FinalAnalysis(blocking_type=blocking_type, **layers)


def _get_measurement_outcome(
    db: ClickhouseClient, msmt_meta: dict
) -> MeasurementOutcome:
    """
    Compute outcome, fastpath_analysis, final_analysis and analysis_ready for
    a fastpath row. The outcome is CONFIRMED whenever fastpath confirmed
    blocking. Otherwise it comes from the final analysis when available, and
    from the fastpath analysis otherwise.

    Fastpath has stronger support for fingerprinting, which is the strongest
    form of confirmation. When the fastpath shows a confirmation is
    because it detected a known blocking fingerprint.
    """
    fastpath = _get_fastpath_analysis(msmt_meta)
    final = _get_final_analysis(db, msmt_meta["measurement_uid"])
    analysis_supported = msmt_meta["test_name"] in ANALYSED_TEST_NAMES
    # tests without delayed analysis are ready with the fastpath analysis only
    analysis_ready = final is not None or not analysis_supported

    if fastpath.confirmed:
        fastpath_outcome = MsmtOutcome.CONFIRMED
    elif fastpath.failure:
        fastpath_outcome = MsmtOutcome.FAILED
    elif fastpath.anomaly:
        fastpath_outcome = MsmtOutcome.ANOMALY
    else:
        fastpath_outcome = MsmtOutcome.OK

    # Fastpath confirmation always wins, otherwise the final analysis is
    # assumed to be right when available
    outcome = fastpath_outcome
    if final is not None and not fastpath.confirmed:
        layers = [ly for ly in (final.dns, final.tcp, final.tls) if ly.blocked + ly.down + ly.ok > 0]
        down = max((layer.down for layer in layers), default=0)
        ok = max((layer.ok for layer in layers), default=0)
        if final.blocking_type:
            # any blocked layer makes it an anomaly, even if others are ok
            outcome = MsmtOutcome.ANOMALY
        elif down > ok:
            outcome = MsmtOutcome.DOWN
        elif ok > down:
            outcome = MsmtOutcome.OK
        else:
            # we don't know what to say here
            outcome = MsmtOutcome.ERROR

        if outcome != fastpath_outcome:
            log.info(
                f"Final analysis outcome '{outcome.value}' differs from fastpath "
                f"outcome '{fastpath_outcome.value}' for {msmt_meta['measurement_uid']}"
            )

    return MeasurementOutcome(
        outcome=outcome,
        fastpath_analysis=fastpath,
        final_analysis=final,
        analysis_ready=analysis_ready,
        analysis_supported=analysis_supported,
    )


def _get_fastpath_row(
    db: ClickhouseClient,
    measurement_uid: Optional[str] = None,
    report_id: Optional[str] = None,
    input_: Optional[str] = None,
) -> Optional[dict]:
    """
    Get the fastpath row by measurement_uid, or by report_id + input.
    None if missing or unwanted
    """
    if measurement_uid:
        query = """SELECT * FROM fastpath
            LEFT OUTER JOIN citizenlab ON citizenlab.url = fastpath.input
            WHERE measurement_uid = :uid {window}
        """
        windows = _uid_lookup_windows(measurement_uid)
    elif input_ is None:
        # fastpath uses input = '' for empty values
        query = "SELECT * FROM fastpath WHERE report_id = :report_id AND input = '' {window} "
        windows = _report_lookup_windows(report_id)
    else:
        # Join citizenlab to return category_code (useful only for web conn)
        query = """SELECT * FROM fastpath
            LEFT OUTER JOIN citizenlab ON citizenlab.url = fastpath.input
            WHERE fastpath.input = :input
            AND fastpath.report_id = :report_id {window}
        """
        windows = _report_lookup_windows(report_id)
    query += "LIMIT 1"
    query_params = dict(uid=measurement_uid, report_id=report_id, input=input_)
    # {window} is filled by _query_one_in_windows
    row = _query_one_in_windows(db, query, query_params, windows)
    if not row:
        return None  # measurement not found
    if row["probe_asn"] == 0:
        # https://ooni.org/post/2020-ooni-probe-asn-incident-report/
        # https://github.com/ooni/explorer/issues/495
        return None  # unwanted
    return row


@router.get("/v1/raw_measurement")
async def get_raw_measurement(
    response: Response,
    report_id: Annotated[
        Optional[str],
        Query(description="The report_id to search measurements for", min_length=3),
    ] = None,
    input: Annotated[
        Optional[str],
        Query(
            description="The input (for example a URL or IP address) to search measurements for",
            min_length=3,
        ),
    ] = None,
    measurement_uid: Annotated[
        Optional[str],
        Query(
            description="The measurement_uid to search measurements for", min_length=3
        ),
    ] = None,
    db=Depends(get_clickhouse_session),
    settings=Depends(get_settings),
) -> Response:
    """
    Get raw measurement body.

    You should always provide at the least one of: `report_id`, `measurement_uid`
    """
    # This is used by Explorer to let users download msmts
    if not measurement_uid and not report_id:
        raise HTTPException(
            status_code=400,
            detail="Either report_id or measurement_uid must be provided",
        )

    row = await run_in_threadpool(
        _get_fastpath_row, db, measurement_uid, report_id, input
    )

    if row is not None:
        body = await run_in_threadpool(
            _fetch_measurement_body,
            db,
            settings,
            row["report_id"],
            row["measurement_uid"],
        )
    else:
        body = "{}"

    response = Response(content=body, media_type="application/json")
    setcacheresponse("1d", response)
    return response


class MeasurementBase(BaseModel):
    anomaly: Optional[bool] = Field(
        default=None, title="check if the measurement is an anomaly"
    )
    confirmed: Optional[bool] = Field(
        default=None, title="check if the measurement is a confirmed block"
    )
    failure: Optional[bool] = Field(
        default=None, title="failure check if measurement is marked as failed"
    )
    input_: Optional[str] = Field(default=None, alias="input")
    probe_asn: Optional[str] = Field(default=None, title="ASN of the measurement probe")
    probe_cc: Optional[str] = Field(default=None, title="country code of the probe ASN")
    report_id: Optional[str] = Field(default=None, title="report id of the measurement")
    scores: Optional[Dict[str, object]] = Field(
        default=None, title="blocking scores of the measurement"
    )
    test_name: Optional[str] = Field(default=None, title="test name of the measurement")


class GetMeasurementMetaRequest(BaseModel):
    measurement_uid: Optional[str] = Field(
        None,
        description="The measurement ID, mutually exclusive with report_id + input",
        min_length=3,
    )
    report_id: Optional[str] = Field(
        None,
        description=(
            "The report_id to search measurements for example: "
            "20210208T162755Z_ndt_DZ_36947_n1_8swgXi7xNuRUyO9a"
        ),
        min_length=3,
    )
    input: Optional[str] = Field(
        None,
        description="The input (for example a URL or IP address) to search measurements for",
        min_length=3,
    )
    full: bool = Field(
        False,
        description="Include JSON measurement data",
    )

    @field_validator("report_id")
    def report_id_validator(cls, report_id: str) -> str:
        if report_id:
            return validate_report_id(report_id)

        return report_id


def validate_report_id(report_id: str) -> str:
    if len(report_id) < 15 or len(report_id) > 100:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid report_id field",
        )

    is_in_charset(
        report_id, string.ascii_letters + string.digits + "_", "Invalid report_id field"
    )

    return report_id


@router.get("/v1/measurement_meta", response_model_exclude_unset=True)
async def get_measurement_meta(
    response: Response,
    request: GetMeasurementMetaRequest = Depends(),
    settings=Depends(get_settings),
    db=Depends(get_clickhouse_session),
) -> MeasurementMeta | Dict[str, Any]:
    """
    Get metadata on one measurement by measurement_uid or report_id + input
    """

    if not request.measurement_uid and not request.report_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing measurement_uid or report_id. You should provide at the least one",
        )

    row = await run_in_threadpool(
        _get_fastpath_row,
        db,
        request.measurement_uid,
        request.report_id,
        request.input,
    )

    if row is None:
        msmt_meta = MeasurementMeta()  # measurement not found
    else:
        outcome = await run_in_threadpool(_get_measurement_outcome, db, row)
        msmt_meta = format_msmt_meta(row, outcome)

    if msmt_meta.probe_asn is not None and isinstance(msmt_meta.probe_asn, str):
        # Emulates old monolith behaviour of returning int as probe_asn
        msmt_meta.probe_asn = asn_to_int(msmt_meta.probe_asn)

    setcacheresponse("1m", response)

    if not request.full:
        return msmt_meta

    if msmt_meta == MeasurementMeta():  # measurement not found
        return {"raw_measurement": ""}

    try:
        # TODO: uid_cleanup
        assert msmt_meta.report_id is not None
        msmt_meta.raw_measurement = await run_in_threadpool(
            _fetch_measurement_body,
            db,
            settings,
            msmt_meta.report_id,
            msmt_meta.measurement_uid,
        )
    except Exception as e:
        log.error(e, exc_info=True)
        msmt_meta.raw_measurement = ""

    return msmt_meta


class Measurement(MeasurementBase):
    measurement_url: str = Field(title="url of the measurement")
    measurement_start_time: Optional[datetime] = Field(
        default=None, title="start time of the measurement"
    )
    measurement_uid: Optional[str] = Field(default=None, title="uid of the measurement")
    verification_status: Optional[VerificationStatus] = _VerificationStatusField

class ResultsMetadata(BaseModel):
    count: int = Field(title="")
    current_page: int = Field(title="")
    limit: int = Field(title="")
    next_url: Optional[str] = Field(title="")
    offset: int = Field(
        title="Offset",
        deprecated=True,
        description="Offset based pagination is deprecated. Prefer cursor-based"
        " pagination implemented by the continuation `cont` token. This token"
        " will be provided in the `next_url` field when no offset-based"
        " pagination is used."
    )
    pages: int = Field(title="")
    query_time: float = Field(title="")


class MeasurementList(BaseModel):
    metadata: ResultsMetadata = Field(title="metadata for query results")
    results: List[Measurement] = Field(title="measurement results")


def genurl(base_url: str, path: str, **kw) -> str:
    """Generate absolute URL for the API"""
    return urljoin(base_url, path) + "?" + urlencode(kw)


@router.get("/v1/measurements")
async def list_measurements(
    request: Request,
    response: Response,
    report_id: Optional[str] = Query(
        None,
        description="Report_id to search measurements for",
        min_length=3,
    ),
    input: Optional[str] = Query(
        None,
        description="Input (for example a URL or IP address) to search measurements for",
        min_length=3,
    ),
    domain: Optional[str] = Query(
        None,
        description="Domain to search measurements for",
        min_length=3,
    ),
    probe_cc: Annotated[
        Optional[str], Query(description="Two letter country code")
    ] = None,
    probe_asn: Annotated[
        Union[str, int, None],
        Query(description='Autonomous system number in the format "ASXXX"'),
    ] = None,
    test_name: Annotated[
        Optional[str],
        Query(description="Name of the test"),
    ] = None,
    category_code: Annotated[
        Optional[str],
        Query(description="Category code from the citizenlab list"),
    ] = None,
    since: Annotated[
        Optional[datetime],
        Query(
            description="Start date of when measurements were run (ex. '2016-10-20T10:30:00'). Note that "
            + "the interval between `since` and `until` can't be greater than 180 days (~6 months)"
        ),
    ] = None,
    until: Annotated[
        Optional[datetime],
        Query(
            description="End date of when measurement were run (ex. '2016-10-20T10:30:00'). Note that "
            + "the interval between `since` and `until` can't be greater than 180 days (~6 months)"
        ),
    ] = None,
    confirmed: Annotated[
        Optional[bool],
        Query(
            description=(
                'Set "true" for confirmed network anomalies (we found a blockpage, a middlebox, etc.). '
                "Default: no filtering (show both true and false)"
            )
        ),
    ] = None,
    anomaly: Annotated[
        Optional[bool],
        Query(
            description=(
                'Set "true" for measurements that require special attention (likely to be a case of blocking).'
                "Default: no filtering (show both true and false)"
            )
        ),
    ] = None,
    failure: Annotated[
        Optional[bool],
        Query(
            description=(
                'Set "true" for failed measurements (the control request failed, there was a bug, etc.). '
                "Default: no filtering (show both true and false)"
            )
        ),
    ] = None,
    software_version: Annotated[
        Optional[str],
        Query(description="Filter measurements by software version. Comma-separated."),
    ] = None,
    test_version: Annotated[
        Optional[str],
        Query(description="Filter measurements by test version. Comma-separated."),
    ] = None,
    engine_version: Annotated[
        Optional[str],
        Query(description="Filter measurements by engine version. Comma-separated."),
    ] = None,
    ooni_run_link_id: Annotated[
        Optional[str], Query(description="Filter measurements by OONIRun ID.")
    ] = None,
    order_by: Annotated[
        # TODO Remove this in the near future
        Optional[str],
        Query(
            description="Deprecated, kept for compatibility. Results are always"
            " ordered by `measurement_start_time` regardless of this field",
            deprecated=True,
        ),
    ] = None,
    order: Annotated[
        str,
        Query(
            description="If the order should be ascending or descending (one of: `asc` or `desc`)",
            enum=["asc", "desc", "ASC", "DESC"],
        ),
    ] = "desc",
    offset: Annotated[
        int, Query(description="Offset into the result set (default: 0). "
            "Offset-based pagination is now deprecated, use the continuation token `cont` instead",
            deprecated=True,
        )
    ] = 0,
    limit: Annotated[
        int,
        Query(
            description="Number of records to return (default: 100)", gt=0, le=1_000_000,
        ),
    ] = 100,
    cont: Annotated [
        str | None,
        Query(
            description="Continuation token: used to to determine the next page"
            " of measurements to retrieve. Usually comes from the `next_url` "
            "field in `metadata`."
        )
    ] = None,
    user_agent: Annotated[str | None, Header()] = None,
    db=Depends(get_clickhouse_session),
    settings=Depends(get_settings),
) -> MeasurementList:
    """
    Search for measurements using only the database. Provide pagination.
    """
    # x-code-samples:
    # - lang: 'curl'
    #    source: |
    #    curl "https://api.ooni.io/api/v1/measurements?probe_cc=IT&confirmed=true&since=2017-09-01"
    software_versions = None
    if software_version:
        software_versions = commasplit(software_version)
    test_versions = None
    if test_version:
        test_versions = commasplit(test_version)
    engine_versions = None
    if engine_version:
        engine_versions = commasplit(engine_version)

    # Workaround for https://github.com/ooni/probe/issues/1034
    if user_agent and user_agent.startswith("okhttp"):
        # Cannot be cached due to user_agent
        return MeasurementList(
            metadata=ResultsMetadata(
                count=1,
                current_page=1,
                limit=100,
                next_url=None,
                offset=0,
                pages=1,
                query_time=0.001,
            ),
            results=[Measurement(measurement_url="")],
        )

    ### Prepare query parameters
    if until is None and report_id is None:
        t = datetime.now(timezone.utc) + timedelta(days=1)
        until = datetime(t.year, t.month, t.day, tzinfo=timezone.utc)

    if since is None and report_id is None and until is not None:
        since = until - timedelta(days=30)

    # Normalize datetimes to UTC for consistent comparison
    if since:
        since = normalize_datetime(since)
    if until:
        until = normalize_datetime(until)

    # 'since' before than 6 months ago?
    if until and since:
        days_diff = (until - since).days
        MAX_DAYS = 30 * 6
        if days_diff > MAX_DAYS:
            raise HTTPException(
                status_code=400,
                detail=f"Time range must not exceed 6 months. Requested: {days_diff} days (limit: {MAX_DAYS} days).",
            )

    if order.lower() not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail="Invalid order parameter")

    ### Perform query

    INULL = ""  # Special value for input = NULL to merge rows with FULL OUTER JOIN

    fpwhere = []

    query_params: Dict[str, Any] = {}

    # Populate WHERE clauses and query_params dict

    if since is not None:
        query_params["since"] = since
        fpwhere.append(sql.text("measurement_start_time > :since"))

    if until is not None:
        query_params["until"] = until
        fpwhere.append(sql.text("measurement_start_time <= :until"))

    if report_id:
        query_params["report_id"] = report_id
        fpwhere.append(sql.text("report_id = :report_id"))

    if probe_cc:
        probe_cc_list = probe_cc.split(",")
        query_params["probe_cc"] = probe_cc_list
        fpwhere.append(sql.text("probe_cc IN :probe_cc"))
    else:
        fpwhere.append(sql.text("probe_cc != 'ZZ'"))

    if probe_asn is not None:
        if isinstance(probe_asn, str):
            probe_asn_list = probe_asn.split(",")
            probe_asn_integer_list = []
            for probe_asn_value in probe_asn_list:
                if probe_asn_value.startswith("AS"):
                    probe_asn_value = probe_asn_value[2:]
                probe_asn_integer_list.append(int(probe_asn_value))
        query_params["probe_asn"] = probe_asn_integer_list
        fpwhere.append(sql.text("probe_asn IN :probe_asn"))

    else:
        # https://ooni.org/post/2020-ooni-probe-asn-incident-report/
        # https://github.com/ooni/explorer/issues/495
        fpwhere.append(sql.text("probe_asn != 0"))

    if test_name is not None:
        test_name_list = test_name.split(",")
        query_params["test_name"] = test_name_list
        fpwhere.append(sql.text("test_name IN :test_name"))

    if software_versions is not None:
        query_params["software_versions"] = software_versions
        fpwhere.append(sql.text("software_version IN :software_versions"))

    if test_versions is not None:
        query_params["test_versions"] = test_versions
        fpwhere.append(sql.text("test_version IN :test_versions"))

    if engine_versions is not None:
        query_params["engine_versions"] = engine_versions
        fpwhere.append(sql.text("engine_version IN :engine_versions"))

    if ooni_run_link_id is not None:
        query_params["ooni_run_link_id"] = ooni_run_link_id
        fpwhere.append(sql.text("ooni_run_link_id = :ooni_run_link_id"))

    # Filter on anomaly, confirmed and failure:
    # The database stores anomaly and confirmed as boolean + NULL and stores
    # failures in different columns. This leads to many possible combinations
    # but only a subset is used.
    # On anomaly and confirmed: any value != TRUE is treated as FALSE
    # See test_list_measurements_filter_flags_fastpath

    if anomaly is True:
        fpwhere.append(sql.text("fastpath.anomaly = 't'"))

    elif anomaly is False:
        fpwhere.append(sql.text("fastpath.anomaly = 'f'"))

    if confirmed is True:
        fpwhere.append(sql.text("fastpath.confirmed = 't'"))

    elif confirmed is False:
        fpwhere.append(sql.text("fastpath.confirmed = 'f'"))

    if failure is True:
        fpwhere.append(sql.text("fastpath.msm_failure = 't'"))

    elif failure is False:
        fpwhere.append(sql.text("fastpath.msm_failure = 'f'"))

    # Cursor-based pagination. If cont is provided, it takes precedence over
    # offset
    if cont is not None:
        offset = 0
        # Direction of the comparator operators depends on the sorting order:
        # order desc -> <, <=
        # order asc -> >, >=
        cont_x, cont_xe = ('<', '<=') if order.lower() == 'desc' else ('>', '>=')
        fpwhere.append(
            sql.text(
                # Tuple comparison breaks indexing, so we have to specify the
                # lexicographical comparision manually to leverage the table
                # index
                f"""
                measurement_start_time {cont_xe} :cont_start_time AND
                (measurement_start_time {cont_x} :cont_start_time OR measurement_uid {cont_x} :cont_msmt_uid)
                """
            )
        )
        try:
            cont_start_time, cont_msmt_uid = _parse_cont(cont)
        except ValueError as e:
            raise HTTPException(status_code = status.HTTP_400_BAD_REQUEST, detail={"msg": str(e)})

        query_params['cont_start_time'] = cont_start_time
        query_params['cont_msmt_uid'] = cont_msmt_uid

    fpq_table = sql.table("fastpath")

    if input:
        # input_ overrides domain and category_code
        query_params["input"] = input
        fpwhere.append(sql.text("input = :input"))

    elif domain or category_code:
        # both domain and category_code can be set at the same time
        if domain:
            domain_list = [s.strip() for s in domain.split(",")]
            query_params["domain"] = domain_list
            fpwhere.append(sql.text("domain IN :domain"))

        if category_code:
            query_params["category_code"] = category_code
            fpq_table = fpq_table.join(
                sql.table("citizenlab"),
                sql.text("citizenlab.url = fastpath.input"),
            )
            fpwhere.append(sql.text("citizenlab.category_code = :category_code"))

    fp_query = select("*").where(and_(*fpwhere)).select_from(fpq_table)

    # Sorting by measurement_uid helps to make the sorting deterministic
    fp_query = fp_query.order_by(
        text(f"measurement_start_time {order}, measurement_uid {order}")
    )

    # Assemble the "external" query. Run a final order by followed by limit and
    # offset
    query = fp_query.offset(offset).limit(limit)
    log.debug(f"list measurements: {query}")
    query_params["param_1"] = limit
    query_params["param_2"] = offset

    # Run the query, generate the results list
    iter_start_time = time.time()

    try:
        rows = await async_query_click(db, query, query_params)
        results = []
        for row in rows:
            msmt_uid = row["measurement_uid"]
            url = genurl(
                settings.base_url, "/api/v1/raw_measurement", measurement_uid=msmt_uid
            )
            results.append(
                Measurement(
                    measurement_uid=msmt_uid,
                    measurement_url=url,
                    report_id=row["report_id"],
                    probe_cc=row["probe_cc"],
                    probe_asn="AS{}".format(row["probe_asn"]),
                    test_name=row["test_name"],
                    measurement_start_time=row["measurement_start_time"],
                    input=row["input"],
                    anomaly=row["anomaly"] == "t",  # TODO: This is wrong
                    confirmed=row["confirmed"] == "t",
                    failure=row["msm_failure"] == "t",
                    scores=json.loads(row["scores"]),
                    verification_status=VerificationStatus.from_code(row['is_verified'])
                )
            )

    except OperationalError as exc:
        log.error(exc)
        if isinstance(exc.orig, QueryCanceledError):
            # FIXME: this is a postgresql exception!
            # Timeout due to a slow query. Generate metric and do not feed it
            # to Sentry.
            raise Abort504

        raise exc

    # Replace the special value INULL for "input" with None
    for i, r in enumerate(results):
        if r.input_ == INULL:
            results[i].input_ = None

    # Pages and count are unrealistic for how expensive they can get
    pages = -1
    count = -1
    current_page = -1

    # We got less results than what we expected, we know the count and that
    # we are done
    if len(results) < limit:
        next_url = None
    else:
        next_args = dict(request.query_params)
        if offset != 0: # Legacy path
            next_args["offset"] = str(offset + limit)
            next_args.pop('cont', None)
        else:
            last_uid = results[-1].measurement_uid
            if last_uid is None:
                log.error("measurement_uid is null when it shouldn't")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail = {"error":"invalid measurements found"}
                )
            next_args["cont"] = _make_cont(results[-1])
            next_args["order"] = order
            next_args.pop("offset", None)
        next_args["limit"] = str(limit)
        # Pin the time window so that default since/until computed at request
        # time don't shift between pages
        if since is not None:
            next_args["since"] = since.isoformat()
        if until is not None:
            next_args["until"] = until.isoformat()
        next_url = genurl(settings.base_url, "/api/v1/measurements", **next_args)

    query_time = time.time() - iter_start_time
    metadata = ResultsMetadata(
        offset=offset,
        limit=limit,
        count=count,
        pages=pages,
        current_page=current_page,
        next_url=next_url,
        query_time=query_time,
    )
    setcacheresponse("1m", response)
    return MeasurementList(metadata=metadata, results=results[:limit])

_CONT_TOKEN_DATETIME_FMT = "%Y%m%d%H%M%S"
def _make_cont(msm: Measurement) -> str:
    """
    Constructs a continuation token from a measurement
    """
    assert msm.measurement_start_time, "Invalid measurement: measurement_start_time is None"
    start_time = datetime.strftime(msm.measurement_start_time, _CONT_TOKEN_DATETIME_FMT)
    # measurement_uid doesn't have a -, we need a separator that won't be present
    # in measurement_uid
    return f"{start_time}-{msm.measurement_uid}"

def _parse_cont(cont: str) -> tuple[datetime, str]:

    try:
        start_time_str, msm_uid = cont.split("-")
        start_time = datetime.strptime(start_time_str, _CONT_TOKEN_DATETIME_FMT)
        return start_time, msm_uid

    except Exception as e:
        raise ValueError(f"Invalid continuation token: {e}")

class ErrorResponse(BaseModel):
    v: int
    msg: str


@router.get("/v1/torsf_stats")
async def get_torsf_stats(
    response: Response,
    probe_cc: Annotated[
        Optional[str], Query(description="Two letter country code")
    ] = None,
    since: Annotated[
        Optional[datetime],
        Query(
            description='Start date of when measurements were run (ex. "2016-10-20T10:30:00")'
        ),
    ] = None,
    until: Annotated[
        Optional[datetime],
        Query(
            description='End date of when measurement were run (ex. "2016-10-20T10:30:00")'
        ),
    ] = None,
    db=Depends(get_clickhouse_session),
):
    """
    Tor Pluggable Transports statistics
    Average / percentiles / total_count grouped by day
    Either group-by or filter by probe_cc
    Returns a format similar to get_aggregated
    """
    cacheable = False

    cols = [
        sql.text("toDate(measurement_start_time) AS measurement_start_day"),
        column("probe_cc"),
        sql.text("countIf(anomaly = 't') AS anomaly_count"),
        sql.text("countIf(confirmed = 't') AS confirmed_count"),
        sql.text("countIf(msm_failure = 't') AS failure_count"),
        sql.text("count() AS measurement_count"),
    ]
    table = sql.table("fastpath")
    where = [sql.text("test_name = 'torsf'")]
    query_params: Dict[str, Any] = {}

    if probe_cc:
        where.append(sql.text("probe_cc = :probe_cc"))
        query_params["probe_cc"] = probe_cc

    if since:
        where.append(sql.text("measurement_start_time > :since"))
        query_params["since"] = since

    if until:
        where.append(sql.text("measurement_start_time <= :until"))
        query_params["until"] = until
        cacheable = until < datetime.now() - timedelta(hours=72)

    # Assemble query
    where_expr = and_(*where)
    query = select(*cols).where(where_expr).select_from(table)

    query = query.group_by(column("measurement_start_day"), column("probe_cc"))
    query = query.order_by(column("measurement_start_day"), column("probe_cc"))

    try:
        q = await async_query_click(db, query, query_params)
        result = []
        for row in q:
            row = dict(row)
            row["anomaly_rate"] = row["anomaly_count"] / row["measurement_count"]
            result.append(row)
        if cacheable:
            setcacheresponse("1d", response)
        return {"v": 0, "result": result}

    except Exception as e:
        setnocacheresponse(response)
        return ErrorResponse(msg=str(e), v=0)


def get_bucket_url(bucket_name: str) -> str:
    return f"https://{bucket_name}.s3.amazonaws.com/"


def asn_to_int(asn_str: str) -> int:
    return int(asn_str.strip("AS"))


def is_in_charset(s: str, charset: str, error_msg: str):
    """Ensure `s` contains only valid characters listed in `charset`"""
    for c in s:
        if c not in charset:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=error_msg
            )
