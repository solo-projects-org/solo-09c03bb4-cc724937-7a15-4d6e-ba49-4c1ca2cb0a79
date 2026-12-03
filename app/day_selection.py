"""Quote-day selection for month-end closing.

The finance rule is strict: pick ONE reported day inside the closing month,
no later than the cutoff, such that *every group touched by the foreign
currencies to convert* has a chain to CNY and mutually compatible quotes
-- using exactly the same grouping / feasibility rules as ``run_trial``.
Contradictions in groups no requested currency touches never block.

Cache
-----
A selection scan adjudicates each candidate day's whole archive once and
caches the full per-group verdict under ``(quote_date, content_fingerprint)``.
A same-day re-report replaces the archive, so its fingerprint changes and only
that day is recomputed; verdicts already judged on other dates are reused
("其他日期已判过的组继续复用").  The cache never influences which quote rows
are returned: the API renders quotes from the single snapshot archive loaded
for the request, and the fingerprint only proves the cached verdict matches
that content.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal

from .models import CNY, Balance, Quote, decimal_str
from .solver import BlockReason, TrialBlocked, _components, _group_id, run_trial
from .day_repository import DayArchive


def day_fingerprint(quotes: list[Quote]) -> str:
    """Stable content hash of a day archive (order-independent ticket rows)."""
    rows = sorted(
        (
            q.ticket_no,
            q.base_ccy,
            q.quote_ccy,
            decimal_str(q.rate_min),
            decimal_str(q.rate_max),
        )
        for q in quotes
    )
    blob = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


@dataclass(frozen=True)
class GroupInfo:
    """A judged group involved in a selection request."""

    id: str
    currencies: list[str]
    tickets: list[str]


@dataclass
class DayFullVerdict:
    """Adjudication of every group present in one day's archive.

    ``groups`` holds the groups that solved (chain + compatible); ``reasons``
    holds every blocked group reason, exactly as ``run_trial`` reports them
    (including the day-level CNY/CNY anchor check with ``group == "CNY"``).
    """

    quote_date: str
    fingerprint: str
    groups: dict[str, GroupInfo]
    reasons: list[BlockReason]


class VerdictCache:
    """Process-local, content-keyed day verdict cache (single-process service)."""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], DayFullVerdict] = {}

    def get(self, quote_date: str, fingerprint: str) -> DayFullVerdict | None:
        return self._store.get((quote_date, fingerprint))

    def put(self, verdict: DayFullVerdict) -> None:
        self._store[(verdict.quote_date, verdict.fingerprint)] = verdict

    def clear(self) -> None:
        self._store.clear()


def adjudicate_full_day(archive: DayArchive, fingerprint: str | None = None) -> DayFullVerdict:
    """Judge ALL groups of a day via the unchanged trial engine.

    Unit balances on every quoted non-CNY currency make every quote component
    "involved", so the resulting verdict is independent of which currencies a
    later selection request asks for and can be reused across requests.
    Feasibility is a property of the quote constraints, not of amounts.
    """
    fp = fingerprint or day_fingerprint(archive.quotes)
    currencies = sorted(
        {
            c
            for q in archive.quotes
            for c in (q.base_ccy, q.quote_ccy)
            if c != CNY
        }
    )
    balances = [Balance(c, Decimal(1)) for c in currencies]
    try:
        result = run_trial(archive.month, archive.quotes, balances)
    except TrialBlocked as exc:
        groups = {
            g.group: GroupInfo(g.group, list(g.currencies), list(g.tickets))
            for g in exc.solved
        }
        return DayFullVerdict(
            quote_date=archive.quote_date,
            fingerprint=fp,
            groups=groups,
            reasons=list(exc.reasons),
        )
    groups = {
        g.group: GroupInfo(g.group, list(g.currencies), list(g.tickets))
        for g in result.groups
    }
    return DayFullVerdict(
        quote_date=archive.quote_date,
        fingerprint=fp,
        groups=groups,
        reasons=[],
    )


def _group_quotes_for_component(quotes: list[Quote], comp: list[str]) -> list[Quote]:
    return sorted(
        (
            q
            for q in quotes
            if (q.base_ccy in comp or q.base_ccy == CNY)
            and (q.quote_ccy in comp or q.quote_ccy == CNY)
            and not (q.base_ccy == CNY and q.quote_ccy == CNY)
        ),
        key=lambda q: q.ticket_no,
    )


@dataclass
class DayRequestEval:
    """One candidate day evaluated against one selection request."""

    archive: DayArchive
    usable: bool
    groups: list[GroupInfo] = field(default_factory=list)
    reasons: list[BlockReason] = field(default_factory=list)
    cached: bool = False


def evaluate_for_request(
    archive: DayArchive,
    verdict: DayFullVerdict,
    requested_currencies: list[str],
) -> DayRequestEval:
    """Filter a full-day verdict down to the groups the request touches.

    Grouping is recomputed with the request currencies added to the universe
    so a requested currency that appears in no quote becomes its own
    singleton component and reports ``missing_conversion_chain`` -- the same
    behaviour as submitting it to ``/trials``.
    """
    requested = set(requested_currencies)
    universe = {c for q in archive.quotes for c in (q.base_ccy, q.quote_ccy)} | requested
    components, anchored = _components(archive.quotes, universe)

    reasons: list[BlockReason] = [r for r in verdict.reasons if r.group == CNY]
    reason_by_group: dict[str, BlockReason] = {}
    for r in verdict.reasons:
        if r.group and r.group != CNY:
            reason_by_group.setdefault(r.group, r)

    involved: list[tuple[str, list[str], list[str], bool]] = []
    for comp in components:
        hit = [c for c in comp if c in requested]
        if hit:
            gid = _group_id(comp)
            involved.append((gid, comp, sorted(hit), any(c in anchored for c in comp)))

    groups: list[GroupInfo] = []
    for gid, comp, hit, is_anchored in involved:
        group_quotes = _group_quotes_for_component(archive.quotes, comp)
        if not is_anchored:
            # Missing chain takes precedence, exactly as in run_trial.
            reasons.append(
                BlockReason(
                    code="missing_conversion_chain",
                    message=(
                        "this currency group has no quote chain to CNY, so its "
                        "balances cannot be converted"
                    ),
                    group=gid,
                    currencies=hit,
                    tickets=[q.ticket_no for q in group_quotes],
                )
            )
            continue
        blocked = reason_by_group.get(gid)
        if blocked is not None:
            reasons.append(blocked)
            continue
        info = verdict.groups.get(gid)
        if info is None:  # defensive: anchored quote component was adjudicated
            reasons.append(
                BlockReason(
                    code="contradictory_quotes",
                    message="the quotes in this group admit no common rate set",
                    group=gid,
                    currencies=sorted(comp),
                    tickets=[q.ticket_no for q in group_quotes],
                )
            )
            continue
        groups.append(info)

    groups.sort(key=lambda g: g.id)
    return DayRequestEval(
        archive=archive,
        usable=not reasons,
        groups=groups,
        reasons=reasons,
    )


@dataclass
class SelectionOutcome:
    month: str
    cutoff_date: str
    currencies: list[str]
    evaluations: list[DayRequestEval]
    selected: DayArchive | None
    selected_eval: DayRequestEval | None
    computed_dates: list[str]
    reused_dates: list[str]


def select_quote_day(
    *,
    month: str,
    cutoff_date: str,
    currencies: list[str],
    archives: list[DayArchive],
    cache: VerdictCache,
) -> SelectionOutcome:
    """Scan candidate archives newest-first and pick the first usable day.

    Every candidate is evaluated (so the response can explain each rejected
    day) and every day's verdict is cached by content fingerprint.  The
    chosen day is the nearest usable one because ``archives`` is DESC.
    """
    evaluations: list[DayRequestEval] = []
    computed: list[str] = []
    reused: list[str] = []
    selected: DayArchive | None = None
    selected_eval: DayRequestEval | None = None

    for archive in archives:
        fp = day_fingerprint(archive.quotes)
        verdict = cache.get(archive.quote_date, fp)
        cached = verdict is not None
        if verdict is None:
            verdict = adjudicate_full_day(archive, fp)
            cache.put(verdict)
            computed.append(archive.quote_date)
        else:
            reused.append(archive.quote_date)

        evaluation = evaluate_for_request(archive, verdict, currencies)
        evaluation.cached = cached
        evaluations.append(evaluation)

        if selected is None and evaluation.usable:
            selected = archive
            selected_eval = evaluation

    return SelectionOutcome(
        month=month,
        cutoff_date=cutoff_date,
        currencies=list(currencies),
        evaluations=evaluations,
        selected=selected,
        selected_eval=selected_eval,
        computed_dates=computed,
        reused_dates=reused,
    )
