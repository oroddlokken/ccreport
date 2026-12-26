"""The write side: one machine's batch in, one verdict per file out.

A batch has whole files and never part of one. That is what makes replacing
a file's rows wholesale correct, and it is why a crash can never leave the
delete committed without its re-insert — both are in the same transaction as
the records that arrived in the same request.

The response says what the server stored, per file, so the push client moves
its watermark on what happened rather than on what it hoped.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Self

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from ccreport import exchange, pricing, protocol, sources
from ccreport.server import db, pull, tokens

router = APIRouter(prefix="/v1", tags=["ingest"])

INGEST_PATH = "/v1/ingest"
"""Where a machine pushes and pulls. No browser sends to it: the token admits it."""

ACCEPTED = "accepted"
SKIPPED = "skipped"
REJECTED = "rejected"


class IngestRecord(BaseModel):
    """One assistant message, as the client's record cache has it.

    sid, project, cwd and repo are optional because a project a restricted
    machine has not opted in to pushes its token counts with exactly those
    stripped. cost is the log's own costUSD and nothing else — the server
    prices every record itself, and a client that has not pulled must not be
    able to write a stale price into the merged history.
    """

    mid: str | None = None
    model: str
    ts: float
    utc_offset: int | None = None
    """The machine's offset from UTC at *ts*, in seconds, which is what makes
    `day` the machine's own calendar day rather than the server's. Per record
    rather than per batch: a corpus spans months, and the offset moves with
    daylight saving. Absent from a client older than this field, and then the
    server's zone is the only answer available."""
    sid: str | None = None
    project: str | None = None
    cwd: str | None = None
    repo: str | None = None
    dk: str | None = None
    cost: float | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_create: int = Field(default=0, ge=0)
    cache_read: int = Field(default=0, ge=0)
    cache_create_1h: int = Field(default=0, ge=0)
    """How many of cache_create were 1-hour writes. Absent before protocol 6,
    which prices every write at the 5-minute rate."""
    fast: bool = False
    """Whether the call ran in fast mode. Absent before protocol 6."""
    source: sources.ToolName = "claude"
    provider: str | None = None
    reported_cost_usd: float | None = None
    thread_id: str | None = None
    reasoning_output_tokens: int = Field(default=0, ge=0)
    account_uuid: str
    account_label: str | None = None
    req_start: float | None = None
    req_end: float | None = None
    """The request's span, epoch seconds: the user line it answered to its last
    block, as the client's speed.RequestClock reads it off the log's line
    order — which is why the client derives it and the server cannot. Absent
    from a client before protocol 3, and stored NULL then."""


    @model_validator(mode="after")
    def valid_source_tokens(self) -> Self:
        """Reasoning is an output subset for Codex and Vibe; Codex has no cache writes."""
        if self.source in ("codex", "vibe"):
            if self.reasoning_output_tokens > self.output_tokens:
                raise ValueError("reasoning_output_tokens must not exceed output_tokens")
        if self.source == "codex" and self.cache_create:
            raise ValueError("Codex cache_create is unsupported")
        if self.cache_create_1h > self.cache_create:
            raise ValueError("cache_create_1h must not exceed cache_create")
        return self

class IngestTurn(BaseModel):
    """One `turn_duration` line: a whole turn, prompt to done.

    No session and no project, so there is nothing for a restricted machine to
    strip: the speed page reads the model and the duration, and a turn naming
    a session would return what the file's records were redacted of. The
    account is resolved on the client, as a record's is.
    """

    uuid: str | None = None
    ts: float
    model: str
    duration_ms: int
    account_uuid: str




class IngestFile(BaseModel):
    path: str
    mtime_ns: int
    size: int
    records: list[IngestRecord] = Field(default_factory=list)
    turns: list[IngestTurn] = Field(default_factory=list)
    """The file's turn durations, replaced with its records. Empty from a client
    before protocol 3, which clears the turns the file had — the same thing that
    client's re-push does to the request spans."""
    replace: bool = False
    """Store this file even though its fingerprint has not moved.

    The skip below is keyed on (mtime_ns, size), which answers "has the log
    changed" and not "has what the client would send changed". A restricted
    machine that drops a project from its allow list has to re-send closed
    logs under new names, and their fingerprints are the same as ever."""


class IngestSample(BaseModel):
    """One rate-limit reading, as the machine's snapshot table has it.

    Nothing here is redacted and nothing needs to be: a window name, a
    percentage, a reset time and a model are not a project and not a session,
    so a restricted machine sends the same rows an open one does.

    The account pair is resolved on the client, as a record's is — a sample
    names no account, and the change log that attributes it by timestamp is
    on the machine that took it.
    """

    ts: float
    window: str
    used_pct: float
    resets_at: float
    model: str | None = None
    source: str
    account_uuid: str
    account_label: str | None = None


class IngestExtra(BaseModel):
    """One Extra-usage reading: cumulative credits billed within a billing month.

    Real dollars, unlike everything else a window report shows, and the account
    pair is resolved on the client for the same reason a sample's is.
    """

    ts: float
    spent: float
    account_uuid: str
    account_label: str | None = None


class PullRequest(BaseModel):
    """Ask for the spend on *account_uuid* that this machine does not have.

    Returned in the ingest response rather than by a report endpoint of its
    own: /v1/report is inside the network allowlist, so a pull through it
    returns nothing when the laptop is away from home — which is exactly when the other machine's
    spend is most missing. Ingest is token-authed and outside that allowlist.
    """

    account_uuid: str


MODEL_DAYS_PROTOCOL = 7
"""The first protocol whose pulled day rows name a model."""


class RemainderMachine(BaseModel):
    """One contributing machine's spend, at the two grains the client needs."""

    machine_id: str
    label: str
    last_seen: float
    buckets: list[tuple[float, float]] = Field(default_factory=list)
    days: list[pull.DayRow] | list[pull.ModellessDayRow] = Field(default_factory=list)
    """Without the model for a client before MODEL_DAYS_PROTOCOL."""


class DeclaredTier(BaseModel):
    """One plan change this server has declared for the asking account.

    No account field: the response is scoped to the one account the pull asked
    about, and a machine signed in elsewhere has no use for another's
    plan history. No display name either — the client resolves identity off its
    own capture log, as `ccreport tiers` does.
    """

    ts: float
    seat_tier: str | None = None
    user_rate_limit_tier: str | None = None
    organization_rate_limit_tier: str | None = None


class PullResponse(BaseModel):
    """The remainder, per contributing machine. Never the asking machine's own."""

    account_uuid: str
    bucket_s: int
    machines: list[RemainderMachine] = Field(default_factory=list)
    tiers: list[DeclaredTier] = Field(default_factory=list)
    """This account's declared timeline, oldest first. The server is where a
    timeline has to be typed for the dashboard to price a month, and it reaches
    records no client can still re-push, so it is the copy the machines take
    theirs from. Empty where this server declares nothing, which a client reads
    as nothing to take rather than as a timeline of no entries."""


class IngestBatch(BaseModel):
    protocol: int = protocol.PRE_VERSIONING
    """What the client speaks. Absent from a build older than the constant, and
    the default is what says so — the comparison below then decides for it
    exactly as it does for a version that was sent."""
    label: str
    """The machine's hostname. Shown only until the machine is named in the web
    UI, which is where the label a person reads comes from."""
    client_version: str = ""
    files: list[IngestFile] = Field(default_factory=list)
    samples: list[IngestSample] = Field(default_factory=list)
    """Rate-limit utilization samples. Their own section rather than a field on
    a file: they come from a different table, are keyed on the window rather
    than on a log, and a machine whose logs have not changed still has new ones
    to send."""
    extra: list[IngestExtra] = Field(default_factory=list)
    """Extra-usage readings, on the same reasoning and behind a watermark of
    their own. The client prunes its copy at 31 days, so a machine that has not
    pushed in a month has already lost what it did not send."""
    pull: PullRequest | None = None
    """Set by `ccreport server pull` and `ccreport server sync`. A plain push
    leaves it out and the response has no remainder."""


class FileResult(BaseModel):
    path: str
    status: str
    records: int = 0
    detail: str | None = None


class IngestResponse(BaseModel):
    protocol: int = protocol.PROTOCOL_VERSION
    """What this server speaks. On every response, not only on /health: a client
    ahead of a server too old to refuse it has to learn that from the reply to
    the push it just sent."""
    machine_id: str
    files: list[FileResult]
    samples: int = 0
    """Rate-limit samples stored. The client moves its own watermark off having
    sent them rather than off this count, which is what it reports."""
    extra: int = 0
    """Extra-usage readings stored, reported on the same terms."""
    pull: PullResponse | None = None
    """The remainder, when the batch asked for one. Computed after the files in
    the same request are stored, so a sync reads its own push."""


class HealthResponse(BaseModel):
    protocol: int = protocol.PROTOCOL_VERSION
    version: str
    machine_id: str
    label: str
    records: int


def server_version() -> str:
    """The running build's version, or "unknown" if the package is not installed.

    The published image is that case: the Dockerfile copies ``src`` raw over a
    venv built with ``--no-install-project``, so the version is in the
    image's ``org.opencontainers.image.version`` label and not here. Installing
    the project would cost the venv layer its cache on every source edit.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("ccreport")
    except PackageNotFoundError:
        return "unknown"


class Authenticated:
    """A push that presented a live token: which machine, under which hash."""

    def __init__(self, machine_id: str, token_hash: str) -> None:
        self.machine_id = machine_id
        self.token_hash = token_hash


def authenticate(
    request: Request, authorization: str | None = Header(default=None),
) -> Authenticated:
    """Resolve the bearer token to its machine, or refuse.

    401 with no detail for every failure. Saying which of unknown, malformed
    and revoked applies tells a caller with a wrong token that it once was
    a right one.

    Not behind the web UI's network allowlist on purpose: a machine pushes from
    a hotel, and its token is the whole of what admits it.
    """
    token = tokens.bearer_token(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="")
    conn = request.app.state.db.connect()
    digest = tokens.token_hash(token)
    machine_id = db.machine_for_token(conn, digest)
    if machine_id is None:
        raise HTTPException(status_code=401, detail="")
    db.touch_token(conn, digest, time.time())
    return Authenticated(machine_id, digest)


def enforce_body_limit(request: Request) -> None:
    """Refuse a batch bigger than the configured limit, naming the limit.

    Checked against Content-Length, which every HTTP client sending a JSON body
    provides. A chunked request has no length to check and is left to the
    server in front; the limit exists so one oversized log is reported to its
    owner rather than retried forever, not as a defence against a crafted body.
    """
    limit = request.app.state.config.max_body_bytes
    raw = request.headers.get("content-length")
    if raw and raw.isdigit() and int(raw) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"Batch is larger than the {limit} byte limit; split it or raise the limit.",
        )


def _priced(rec: IngestRecord) -> float:
    """What the record cost, computed here rather than taken from the client.

    Raises:
        LookupError: the model has no price at that timestamp. The file fails
            loudly instead: a model priced at zero is a week of money that
            looks like an idle week.
    """
    when = datetime.fromtimestamp(rec.ts, tz=UTC)
    # A pseudo-model — "<synthetic>" — is a record Claude Code wrote for its own
    # bookkeeping. It has no price because it had no call, which is a known
    # zero rather than an unknown one.
    if not pricing.has_pricing(rec.model, when, source=rec.source):
        raise LookupError(rec.model)
    return pricing.calc_cost(
        rec.input_tokens, rec.output_tokens, rec.cache_create, rec.cache_read,
        rec.model, when, cache_create_1h=rec.cache_create_1h, fast=rec.fast,
    )


def _day(rec: IngestRecord, when: datetime) -> str:
    """The calendar day this record is bucketed under.

    The machine's own, from the offset it sent — a laptop working past midnight
    in another zone belongs to its day, not to the server's. A record without
    one falls back to the server's zone, which is wrong by up to a day and is
    still better than refusing to store it.
    """
    if rec.utc_offset is None:
        return when.astimezone().strftime("%Y-%m-%d")
    return (when + timedelta(seconds=rec.utc_offset)).strftime("%Y-%m-%d")


def _row(machine_id: str, path: str, rec: IngestRecord) -> tuple:
    """One record as a server_records insert row."""
    when = datetime.fromtimestamp(rec.ts, tz=UTC)
    return db.record_to_row({
        "machine_id": machine_id,
        "file_path": path,
        "account_uuid": rec.account_uuid,
        "account_label": rec.account_label,
        "source": rec.source,
        "provider": rec.provider,
        "reported_cost_usd": rec.reported_cost_usd,
        "thread_id": rec.thread_id,
        "reasoning_output_tokens": rec.reasoning_output_tokens,
        "mid": rec.mid,
        "model": rec.model,
        "ts": rec.ts,
        "day": _day(rec, when),
        "oslo_date": exchange.to_oslo_date(when).isoformat(),
        "sid": rec.sid,
        "project": rec.project,
        "cwd": rec.cwd,
        "repo": rec.repo,
        "dk": rec.dk,
        "cost": _priced(rec),
        "log_cost": rec.cost,
        "t": [rec.input_tokens, rec.output_tokens, rec.cache_create, rec.cache_read],
        "req_start": rec.req_start,
        "req_end": rec.req_end,
        "cache_create_1h": rec.cache_create_1h,
        "fast": int(rec.fast),
    })


def _turn_row(machine_id: str, path: str, turn: IngestTurn) -> tuple:
    """One turn as a server_turns insert row."""
    return (machine_id, path, turn.account_uuid, turn.uuid, turn.ts, turn.model, turn.duration_ms)


def _ingest_file(
    conn, machine_id: str, item: IngestFile, now: float,
    enabled: frozenset[str] = sources.ALL_SOURCES,
) -> FileResult:
    """Store one file, or say why it was skipped or refused.

    A file with any record of a tool CCREPORT_SERVER_SOURCES switched off is
    skipped before anything is stored, and whatever an earlier push stored for
    it is left as it stands for the reports to leave out. The whole file is
    skipped, not just the disabled rows: replacement deletes every row for the
    (machine, path) pair, so storing the enabled subset could erase the rest.
    Skipped rather than refused, because the client moves its watermark on a
    policy skip and would resend a refusal forever.
    """
    disabled = next((rec for rec in item.records if rec.source not in enabled), None)
    if disabled is not None:
        return FileResult(
            path=item.path, status=SKIPPED,
            detail=f"Source {disabled.source!r} is not ingested by this server.",
        )
    if not item.replace and db.file_fingerprint(
        conn, machine_id, item.path,
    ) == (item.mtime_ns, item.size):
        return FileResult(path=item.path, status=SKIPPED, records=len(item.records))
    try:
        rows = [_row(machine_id, item.path, rec) for rec in item.records]
    except LookupError as exc:
        return FileResult(
            path=item.path, status=REJECTED,
            detail=f"No pricing for model {exc.args[0]!r}; the file was not stored.",
        )
    db.replace_file_records(
        conn, machine_id, item.path, item.mtime_ns, item.size, rows, now,
        turns=[_turn_row(machine_id, item.path, turn) for turn in item.turns],
    )
    return FileResult(path=item.path, status=ACCEPTED, records=len(rows))


def _warm_rates(conn, files: list[IngestFile]) -> None:
    """Fetch the NOK rates this batch's dates need, best effort.

    The schema stores no converted amount — a rate is revised, and a stored
    conversion would outlive the revision — so the read side converts. Doing
    the fetch here means it happens once per push rather than once per report,
    and an unreachable Norges Bank costs this batch nothing: exchange.py
    degrades to whatever is cached and the read side does the same.
    """
    dates = {
        exchange.to_oslo_date(datetime.fromtimestamp(rec.ts, tz=UTC))
        for item in files for rec in item.records
    }
    if not dates:
        return
    try:
        exchange.load_rates(dates)
    except Exception:  # noqa: BLE001 - a rate fetch may never fail a push
        pass
    conn.commit()


def _check_protocol(theirs: int) -> None:
    """Refuse a client this server is too old to read, and store nothing for it.

    Before the machine row, before the files: a batch this server cannot parse
    whole must leave no trace, or a stale server collects half-payloads once per
    interval and reports success for each.

    A client *behind* this server is fine and is not checked here. It sends a
    subset of what this build understands, so nothing it sends is lost; that
    direction is a line in `ccreport server status`, not a refusal.

    Raises:
        HTTPException: 409, naming both numbers. The client treats it as
            terminal the way it treats a 401 — neither fixes itself on the next
            interval.
    """
    if theirs <= protocol.PROTOCOL_VERSION:
        return
    raise HTTPException(
        status_code=409,
        detail=(
            f"this server speaks protocol {protocol.PROTOCOL_VERSION} and the "
            f"client speaks {theirs}; update the server, or the sections it "
            "cannot read would be dropped without being stored"
        ),
    )


@router.post("/ingest", response_model=IngestResponse,
             dependencies=[Depends(enforce_body_limit)])
def ingest(
    request: Request, batch: IngestBatch, auth: Authenticated = Depends(authenticate),
) -> IngestResponse:
    """Store one machine's batch, one transaction per file.

    A file that fails does not take the rest of the batch with it: each is
    reported on its own, and the client resends only what it has to.
    """
    _check_protocol(batch.protocol)
    conn = request.app.state.db.connect()
    now = time.time()
    db.upsert_machine(conn, auth.machine_id, batch.label, now)
    _warm_rates(conn, batch.files)
    enabled = request.app.state.config.sources
    results = [_ingest_file(conn, auth.machine_id, item, now, enabled) for item in batch.files]
    # After the files, so a batch with both leaves the more expensive half
    # committed before this one opens a write transaction of its own.
    stored = db.store_rate_limit_samples(
        conn, auth.machine_id, [sample.model_dump() for sample in batch.samples],
    )
    extra = db.store_extra_samples(
        conn, auth.machine_id, [reading.model_dump() for reading in batch.extra],
    )
    # The one moment a truncation can succeed: this thread has just committed
    # everything it has, and a push is rare enough that asking costs a stat.
    db.truncate_wal(conn, request.app.state.db.path)
    return IngestResponse(
        machine_id=auth.machine_id, files=results, samples=stored, extra=extra,
        pull=_remainder(conn, auth.machine_id, batch.pull, batch.protocol),
    )


def _remainder(
    conn, machine_id: str, request: PullRequest | None, theirs: int,
) -> PullResponse | None:
    """The remainder for *request*, or None where the batch asked for none.

    *theirs* is the client's protocol, which decides the shape of the day rows.

    Last in the handler, after the files in this same request are stored,
    so `ccreport server sync` reads a server that already has what it just
    sent — and the memo the fold is cached in is keyed on a content stamp that
    has already moved.
    """
    if request is None:
        return None
    return PullResponse(
        account_uuid=request.account_uuid,
        bucket_s=pull.BUCKET_S,
        tiers=[
            DeclaredTier(
                ts=entry.ts, seat_tier=entry.seat_tier,
                user_rate_limit_tier=entry.user_rate_limit_tier,
                organization_rate_limit_tier=entry.organization_rate_limit_tier,
            )
            for entry in db.account_tiers(conn, request.account_uuid)
        ],
        machines=[
            RemainderMachine(
                machine_id=item.machine_id, label=item.label,
                last_seen=item.last_seen, buckets=item.buckets,
                days=(item.days if theirs >= MODEL_DAYS_PROTOCOL
                      else pull.without_model(item.days)),
            )
            for item in pull.cached_remainder(
                conn, request.account_uuid, machine_id, time.time(),
            )
        ],
    )


@router.get("/health", response_model=HealthResponse)
def health(request: Request, auth: Authenticated = Depends(authenticate)) -> HealthResponse:
    """Validate a token and describe what it belongs to.

    `ccreport server connect` calls this, so a token typed wrong fails at setup
    rather than at the first push half an hour later, which prints nothing.
    """
    conn = request.app.state.db.connect()
    return HealthResponse(
        version=server_version(),
        machine_id=auth.machine_id,
        label=db.machine_label(conn, auth.machine_id) or "",
        records=db.record_count(conn, auth.machine_id),
    )
